#!/usr/bin/env python3
"""health-monitor: is a drive at risk, and is an error counter rising?

Every 15 minutes (a systemd timer, with a cron line as backup) it reads:

  - the watched SMART counters (WATCH_ATTRIBUTES), overall result, error log
    and self-tests of every drive in a bay, with `smartctl -n standby`, so a
    drive that's asleep is skipped, not woken
  - the kernel log's failed reads and writes, and UniFi's own verdicts
  - the btrfs device error counters of each btrfs volume
  - each md array: whether a parity check that just finished found
    mismatches

and alerts through the shared webhook: one verdict per drive (Watch, At risk
or Pre-fail, risk.py), and the other counters when they rise (monitor.py).
state.json holds the last values and the open alerts; history/<serial>.jsonl
is each drive's timeline. It only reads: it never starts a test or a check.

Usage:
  health_monitor.py run      one check: read, alert, self-heal the timer
  health_monitor.py status   the last check and open alerts
  health_monitor.py drive <n>   a drive's verdict and timeline (bay number or serial)
  health_monitor.py clear <n>   clear a drive's verdict by hand
  health_monitor.py check    self-check only; non-zero exit on problems
  health_monitor.py heal     restore the timer and cron line from the copies here
  health_monitor.py install  what install.sh runs: config, manifest, triggers, first check
  health_monitor.py uninstall [--purge]
                             what uninstall.sh runs: remove the triggers (--purge: the folder too)

Options:
  --dry-run   change nothing: no healing, no alerts, no state writes
  --source    who started this run (timer, cron, manual); set by the triggers

Standard library only, plus better-unas's core library (core/lib); nothing is
installed on the NAS.
"""

import argparse
import datetime as dt
import json
import os
import re
import shutil
import sys
import syslog
import urllib.error
import urllib.request

BASE = os.path.dirname(os.path.realpath(__file__))
sys.path.insert(0, BASE)
sys.path.insert(1, os.path.dirname(BASE))   # the suite home, for core.lib
import monitor  # noqa: E402  (lives next to this file)
import risk  # noqa: E402
from core.lib import alerts as lib_alerts  # noqa: E402
from core.lib import util  # noqa: E402
from core.lib.tool import Tool  # noqa: E402

NAME = "health-monitor"
API = "http://127.0.0.1:16080/api/v2"
TOOL = Tool(NAME, __file__, required=("smartctl", "lsblk", "systemctl"))
CONFIG_FILE = TOOL.config_file
HISTORY_KEEP = 500            # timeline entries per drive

now = util.now
parse_time = util.parse_time
read_file = util.read_file
load_state = TOOL.load_state
trigger_problems = TOOL.trigger_problems


def log(msg, level=syslog.LOG_INFO):
    TOOL.log(msg, level)


def sh(*cmd, timeout=60):
    return TOOL.sh(*cmd, timeout=timeout)


def Config(path, core_path=None):
    return TOOL.config(path, core_path)


# --------------------------------------------------------------------------- reading the NAS

def bay_drives(unifi=None):
    """{serial: {"device": "/dev/sdX", "drive": bay number or None}} for the
    drives in bays. The bay numbers come from UniFi Drive's local API (read
    only, no account needed); without it, every SATA disk lsblk lists counts
    and has no number. `unifi` is what storage_drives() returned."""
    rc, out = sh("lsblk", "-dno", "NAME,SERIAL,TRAN,TYPE")
    devices = {}
    for line in out.splitlines() if rc == 0 else []:
        parts = line.split()
        if len(parts) == 4 and parts[3] == "disk":
            devices[parts[1]] = {"device": "/dev/" + parts[0], "tran": parts[2]}
    unifi = storage_drives() if unifi is None else unifi
    if unifi is not None:
        slots = {s: d["slot"] for s, d in unifi.items()}
        return {s: {"device": devices[s]["device"], "drive": slot}
                for s, slot in slots.items() if s in devices}
    return {s: {"device": d["device"], "drive": None} for s, d in devices.items() if d["tran"] == "sata"}


def unifi_reasons(disk):
    """Why UniFi flags a drive, from its entry in GET /storage: its risk
    reasons, or else its state, as "state <name>" unless that is "atRisk".
    Drives are "initializing" while a new pool is built: nothing is wrong."""
    reasons, state = [str(x) for x in disk.get("riskReasons") or []], disk.get("state")
    if reasons or state in (None, "optimal", "initializing"):
        return reasons
    return ["at risk" if state == "atRisk" else f"state {state}"]


def storage_drives():
    """{serial: {"slot": bay number, "reasons": unifi_reasons()}} from GET
    /storage, or None if it can't be read."""
    try:
        with urllib.request.urlopen(API + "/storage", timeout=15) as r:
            data = json.loads(r.read())
    except (urllib.error.URLError, OSError, ValueError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("disks"), list):
        return None
    out = {}
    for d in data["disks"]:
        if isinstance(d, dict) and d.get("serial"):
            out[d["serial"]] = {"slot": d.get("slotId"), "reasons": unifi_reasons(d)}
    return out


def parse_smartctl(text):
    """read_smart's smartctl output -> {"asleep", "error", "attrs"}, plus for a
    drive that answered what risk.py lists."""
    try:
        d = json.loads(text)
    except ValueError:
        return {"asleep": False, "error": "smartctl gave no JSON", "attrs": {}}
    msgs = " ".join(m.get("string", "") for m in (d.get("smartctl") or {}).get("messages") or [])
    if re.search(r"STANDBY|SLEEP", msgs):
        return {"asleep": True, "error": None, "attrs": {}}
    table = (d.get("ata_smart_attributes") or {}).get("table")
    if not isinstance(table, list):
        return {"asleep": False, "error": msgs.strip() or "no SMART attributes", "attrs": {}}
    attrs = {}
    for a in table:
        if isinstance(a.get("id"), int):
            attrs[a["id"]] = {"raw": (a.get("raw") or {}).get("value", 0) or 0,
                              "value": a.get("value"), "thresh": a.get("thresh") or 0}
    return dict({"asleep": False, "error": None, "attrs": attrs}, **parse_drive_logs(d))


def parse_drive_logs(d):
    """The drive's overall result, error log and self-tests. A part the drive
    doesn't have is None or missing."""
    def either(log, *names):
        log = d.get(log) or {}
        return next((log[n] for n in names if isinstance(log.get(n), dict)), None)
    out = {"passed": (d.get("smart_status") or {}).get("passed"),
           "hours": (d.get("power_on_time") or {}).get("hours"),
           "temp": (d.get("temperature") or {}).get("current")}
    errors = either("ata_smart_error_log", "extended", "summary")
    if errors is not None:
        out["errors"] = errors.get("count") or 0
        out["error_kinds"] = [e.get("error_description", "") for e in errors.get("table") or []]
    tests = either("ata_smart_self_test_log", "extended", "standard")
    if tests is not None:
        out["tests"] = [parse_self_test(x) for x in tests.get("table") or []]
    data = (d.get("ata_smart_data") or {}).get("self_test") or {}
    out["long_minutes"] = (data.get("polling_minutes") or {}).get("extended")
    if isinstance(data.get("status"), dict):
        s = data["status"]
        running = (s.get("value") or 0) >> 4 == 15
        out["progress"] = {"left": s.get("remaining_percent", 0),
                           "minutes": (data.get("polling_minutes") or {}).get("extended")} if running else None
    return out


def parse_self_test(x):
    """One self-test log entry. The status byte's high half is the result:
    0 passed, 1 and 2 stopped, 3 to 8 an error, 15 still running."""
    code = ((x.get("status") or {}).get("value") or 0) >> 4
    return {"long": ((x.get("type") or {}).get("value") or 0) & 0x7F == 2,
            "result": "passed" if code == 0 else "failed" if 3 <= code <= 8 else "stopped",
            "hours": x.get("lifetime_hours") or 0, "lba": x.get("lba")}


def read_smart(drives):
    out = {}
    for serial, d in drives.items():
        rc, text = sh("smartctl", "-j", "-n", "standby", "-H", "-A", "-c", "-l", "xerror,error",
                      "-l", "xselftest,selftest", d["device"], timeout=30)
        out[serial] = dict(parse_smartctl(text), drive=d["drive"])
    return out


def btrfs_mounts(mounts_text):
    """{source device: first mount point} for btrfs in /proc/mounts."""
    out = {}
    for line in mounts_text.splitlines():
        parts = line.split()
        if len(parts) >= 3 and parts[2] == "btrfs":
            out.setdefault(parts[0], parts[1].replace("\\040", " "))
    return out


STAT_RE = re.compile(r"^\[(.+)\]\.(\w+)\s+(\d+)\s*$")


def parse_btrfs_stats(text):
    """`btrfs device stats` output -> {device: {counter: n}}."""
    out = {}
    for line in text.splitlines():
        m = STAT_RE.match(line.strip())
        if m:
            out.setdefault(m.group(1), {})[m.group(2)] = int(m.group(3))
    return out


def read_btrfs(mounts_path="/proc/mounts"):
    """{device: {"mount", "counters"}}, {} with no btrfs, or None if a volume
    couldn't be read."""
    mounts = btrfs_mounts(read_file(mounts_path) or "")
    if not mounts:
        return {}
    if not shutil.which("btrfs"):
        return None
    out = {}
    for mount in dict.fromkeys(mounts.values()):
        rc, text = sh("btrfs", "device", "stats", mount, timeout=30)
        stats = parse_btrfs_stats(text)
        if not stats:
            return None
        for dev, counters in stats.items():
            out[dev] = {"mount": mount, "counters": counters}
    return out


KERNEL_RE = re.compile(r"error, dev (sd[a-z]+), sector (\d+)(?: op \w+:\((\w+)\))?")


def parse_kernel(text, serials, after=None):
    """`journalctl -k -o json` lines -> ([{"serial", "sector", "op", "old"}],
    the newest line's time in microseconds). Lines up to `after` are skipped;
    without it (the first sample) every line counts as old."""
    out, newest = [], after
    for line in text.splitlines():
        try:
            d = json.loads(line)
            at, msg = int(d["__REALTIME_TIMESTAMP"]), d["MESSAGE"]
        except (ValueError, KeyError, TypeError):
            continue
        if after is not None and at <= after:
            continue
        newest = max(newest or 0, at)
        m = KERNEL_RE.search(msg) if isinstance(msg, str) else None
        if m and m.group(1) in serials:
            e = {"serial": serials[m.group(1)], "sector": int(m.group(2)), "op": m.group(3) or "REQUEST"}
            out.append(dict(e, old=True) if after is None else e)
    return out, newest


def read_kernel(drives, state):
    """New failed requests in this boot's kernel log. Device names can change
    at a restart, so older boots are never read."""
    after = state.get("kernel_at")
    cmd = ["journalctl", "-k", "-b", "-o", "json", "--no-pager"]
    if after is not None:
        cmd.append(f"--since=@{after // 1000000}")
    rc, text = sh(*cmd, timeout=60)
    if rc != 0:
        return []
    out, newest = parse_kernel(text, {os.path.basename(d["device"]): s for s, d in drives.items()}, after)
    state["kernel_at"] = newest if newest is not None else 0
    return out


def read_layout(drives, sys_block="/sys/block"):
    """{serial: [{"start", "size", "array"}]}: each partition, in 512-byte
    sectors, and the md array it is in."""
    out = {}
    for serial, d in drives.items():
        dev = os.path.basename(d["device"])
        parts = out[serial] = []
        try:
            names = sorted(n for n in os.listdir(os.path.join(sys_block, dev)) if re.fullmatch(dev + r"\d+", n))
        except OSError:
            continue
        for n in names:
            p = os.path.join(sys_block, dev, n)
            start, size = read_file(os.path.join(p, "start")), read_file(os.path.join(p, "size"))
            try:
                arrays = [h for h in os.listdir(os.path.join(p, "holders")) if re.fullmatch(r"md\d+", h)]
            except OSError:
                arrays = []
            if start and size:
                parts.append({"start": int(start), "size": int(size), "array": arrays[0] if arrays else None})
    return out


def read_io(drives, sys_block="/sys/block"):
    """{serial: sectors read and written since boot}."""
    out = {}
    for serial, d in drives.items():
        f = (read_file(os.path.join(sys_block, os.path.basename(d["device"]), "stat")) or "").split()
        if len(f) >= 7:
            out[serial] = int(f[2]) + int(f[6])
    return out


def read_md(sys_block="/sys/block", swaps_path="/proc/swaps", mounts_path="/proc/mounts", drives=None):
    """{name: {...}} for each md array. A data array holds something (LVM, a
    filesystem) and isn't swap; UNAS keeps swap on its own md mirror. With
    `drives`, also which of them are in it."""
    serials = {os.path.basename(d["device"]): s for s, d in (drives or {}).items()}
    try:
        names = sorted(n for n in os.listdir(sys_block) if re.fullmatch(r"md\d+", n))
    except OSError:
        return None
    swaps = read_file(swaps_path) or ""
    mounts = read_file(mounts_path) or ""
    out = {}
    for name in names:
        md = os.path.join(sys_block, name, "md")
        if not os.path.isdir(md):
            continue

        def num(f):
            v = read_file(os.path.join(md, f))
            return int(v) if v and v.isdigit() else 0
        try:
            holders = os.listdir(os.path.join(sys_block, name, "holders"))
        except OSError:
            holders = []
        dev = f"/dev/{name}"
        used = bool(holders) or re.search(rf"^{dev}\s", mounts, re.M) is not None
        swap = re.search(rf"^{dev}\s", swaps, re.M) is not None
        members = {}
        for entry in os.listdir(md):
            m = re.fullmatch(r"dev-(sd[a-z]+)\d*", entry)
            if m and m.group(1) in serials:
                members[serials[m.group(1)]] = read_file(os.path.join(md, entry, "state")) or "unknown"
        out[name] = {"state": read_file(os.path.join(md, "array_state")) or "unknown",
                     "degraded": num("degraded"), "sync_action": read_file(os.path.join(md, "sync_action")),
                     "mismatch_cnt": num("mismatch_cnt"), "level": read_file(os.path.join(md, "level")) or "md",
                     "data": used and not swap, "swap": swap, "members": members, "disks": num("raid_disks")}
    return out


def scheduler_on():
    """Is smart-scheduler installed and turned on? It starts a long test by
    itself when a counter rises."""
    folder = os.path.join(TOOL.home, "smart-scheduler")
    return (os.path.isfile(os.path.join(folder, "tool.conf"))
            and not re.search(r"^ENABLED=\W*(no|false|0|off)\b", read_file(os.path.join(folder, "config")) or "",
                              re.M | re.I))


def read_all(state, t):
    """Everything one sample needs. Updates only state["kernel_at"] and ["boot"]."""
    unifi = storage_drives()
    drives = bay_drives(unifi)
    boot = read_file("/proc/sys/kernel/random/boot_id")
    restarted = bool(boot and state.get("boot") and state["boot"] != boot)
    state["boot"] = boot
    return {"smart": read_smart(drives) if shutil.which("smartctl") else {},
            "btrfs": read_btrfs(), "md": read_md(drives=drives),
            "unifi": None if unifi is None else {s: d["reasons"] for s, d in unifi.items()},
            "kernel": read_kernel(drives, state), "layout": read_layout(drives), "io": read_io(drives),
            "boot": boot, "restarted": restarted, "scheduler": scheduler_on(),
            "jobs": [{"label": w.label, "kind": w.kind, "start": w.start, "end": w.end} for w in TOOL.others_busy(t)]}


# --------------------------------------------------------------------------- timelines

def history_file(serial):
    return os.path.join(TOOL.base, "history", re.sub(r"[^A-Za-z0-9._-]", "_", serial).lstrip(".") + ".jsonl")


def load_history(serial):
    """A drive's timeline, oldest first. A line that can't be read is skipped."""
    out = []
    for line in (read_file(history_file(serial)) or "").splitlines():
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if isinstance(e, dict) and e.get("at") and e.get("text"):
            out.append(e)
    return out


def add_history(entries, dry=False):
    """Add {serial: [entries]} to the timelines, keeping the newest ones."""
    for serial, new in entries.items():
        if dry:
            for e in new:
                print(f"(dry-run) timeline {serial}: {e['text']}")
            continue
        path = history_file(serial)
        os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
        keep = (load_history(serial) + new)[-HISTORY_KEEP:]
        util.write_atomic(path, "".join(json.dumps(e) + "\n" for e in keep), 0o600, NAME)


def last_summary(readings, t):
    """What the Home card and `status` show about this check."""
    smart = readings["smart"]
    return {"at": t.isoformat(),
            "drives": len(smart),
            "asleep": sum(1 for r in smart.values() if r.get("asleep")),
            "unread": sorted(s for s, r in smart.items() if r.get("error")),
            "volumes": None if readings["btrfs"] is None else len({r["mount"] for r in readings["btrfs"].values()}),
            "arrays": None if readings["md"] is None else {
                n: {k: r[k] for k in ("state", "degraded", "sync_action", "level", "data")}
                for n, r in readings["md"].items()}}


# --------------------------------------------------------------------------- commands

def alert_kind(state, key):
    """Which of SEND_ALERTS's kinds an alert is (core/lib/alerts.py)."""
    what, name = key.split(":")[:2]
    if what == "drive":
        inc = (state.get("drives", {}).get(name) or {}).get("incident") or {}
        return {risk.PREFAIL: "prefail", risk.AT_RISK: "risk"}.get(inc.get("verdict"), "watch")
    return {"prefail": "risk", "stall": "watch"}.get(what, "data")


def cmd_run(cfg, args):
    dry = args.dry_run
    state = load_state()
    alerts = TOOL.alerts(cfg, state, dry)
    t = now()
    if TOOL.turned_off(cfg, state, alerts, dry):
        alerts.flush()
        TOOL.save_state(state, dry)
        return 0
    if args.source == "cron":
        if TOOL.cron_can_skip(state, t, dt.timedelta(minutes=30)):
            return 0
        log("cron backup running a full check (timer missing or late)")

    TOOL.self_check(cfg, alerts, dry)
    readings = read_all(state, t)
    for r in readings["smart"].values():
        if r.get("error"):
            log(f"couldn't read SMART on {monitor.drive_name('?', r)}: {r['error']}", syslog.LOG_WARNING)
    if readings["btrfs"] is None:
        log("couldn't read btrfs device stats this time", syslog.LOG_WARNING)
    for key in [k for k in alerts.active if k.startswith("md:") and k.endswith(":state")]:
        del alerts.active[key]           # v0.3.0's array alerts; UniFi reports those
    timelines = {}
    for action in monitor.sample(cfg.typed, state, readings, t):
        if action[0] == "raise":
            alerts.raise_(*action[1:], kind=alert_kind(state, action[1]))
        elif action[0] == "reword":
            alerts.reword(action[1], action[2])
        elif action[0] == "clear":
            alerts.clear(action[1], action[2])
        elif action[0] == "info":
            alerts.info(action[1], alert_kind(state, f"drive:{action[2]}"))
        else:
            timelines.setdefault(action[1], []).append(action[2])
    add_history(timelines, dry)
    state["last"] = last_summary(readings, t)
    state["last_tick"] = t.isoformat()
    alerts.flush()
    TOOL.heartbeat(cfg, alerts, dry)
    TOOL.save_state(state, dry)
    return 1 if alerts.has_errors() else 0


def cmd_status(cfg, args):
    state = load_state()
    last = state.get("last")
    print("health-monitor\n")
    if not cfg["ENABLED"]:
        print("Turned off (ENABLED=no).\n")
    if not last:
        print("No check yet. The timer runs one every 15 minutes.")
    else:
        t = parse_time(last["at"])
        print(f"Last check   {t:%a %d %b %H:%M}")
        asleep = f", {last['asleep']} asleep" if last.get("asleep") else ""
        print(f"Drives       {last['drives']} in bays{asleep}")
        if last.get("unread"):
            print(f"             couldn't read: {', '.join(last['unread'])}")
        vols = last.get("volumes")
        print("btrfs        " + ("couldn't read" if vols is None else f"{vols} volume(s)"))
        arrays = last.get("arrays")
        if arrays is None:
            print("Arrays       couldn't read")
        for name, a in sorted((arrays or {}).items()):
            kind = "data" if a.get("data") else "system"
            print(f"Array {name:<6} {a.get('level')} {kind}, {a.get('state')}, "
                  f"degraded {a.get('degraded')}, {a.get('sync_action')}")
    active = lib_alerts.open_alerts(state)
    print(f"\nOpen alerts: {len(active) or 'none'}")
    for key, a in sorted(active.items()):
        print(f"  [{a['level']}] " + a["msg"].replace("\n", "\n      "))
    return 0


def find_drive(state, target):
    """The serial for a bay number or serial, or None."""
    drives = state.get("drives") or {}
    if target in drives:
        return target
    hits = [s for s, d in drives.items() if str(d.get("drive")) == str(target) and not d.get("gone")]
    return hits[0] if len(hits) == 1 else None


def cmd_drive(cfg, args):
    state = load_state()
    serial = find_drive(state, args.target)
    if serial is None:
        print(f"No drive {args.target or ''} found. Give its bay number or serial.".replace("  ", " "))
        return 2
    ds = state["drives"][serial]
    name = risk.name_of(serial, ds.get("drive"))
    print(ds["incident"]["msg"] if ds.get("incident") else f"{name}: OK")
    print("\nTimeline")
    entries = load_history(serial)
    for e in entries[-40:]:
        print(f"  {parse_time(e['at']):%d %b %H:%M}  {e['text']}")
        if e.get("context"):
            print(f"                {e['context']}")
    if not entries:
        print("  Nothing yet.")
    return 0


def cmd_clear(cfg, args):
    state = load_state()
    serial = find_drive(state, args.target)
    if serial is None:
        print(f"No drive {args.target or ''} found. Give its bay number or serial.".replace("  ", " "))
        return 2
    cleared = risk.clear(state, serial, now())
    if cleared is None:
        print(f"{risk.name_of(serial, state['drives'][serial].get('drive'))} has no verdict to clear.")
        return 0
    alerts = TOOL.alerts(cfg, state, args.dry_run)
    alerts.clear(f"drive:{serial}", cleared[0])
    alerts.flush()
    add_history({serial: [cleared[1]]}, args.dry_run)
    TOOL.save_state(state, args.dry_run)
    return 0


def cmd_check(cfg, args):
    ok = True

    def line(good, what, detail=""):
        nonlocal ok
        ok = ok and good
        print(f"  {'OK  ' if good else 'FAIL'}  {what}" + (f": {detail}" if detail else ""))

    print("Self-check\n")
    for e in cfg.errors:
        line(False, "config", e)
    own = TOOL.verify_manifest()
    line(not own, "own files", "; ".join(own))
    trig = trigger_problems()
    line(not trig, "timer and cron triggers", "; ".join(trig))
    missing = TOOL.missing_tools()
    line(not missing, "required tools", "missing " + ", ".join(missing) if missing else "")
    drives = bay_drives()
    line(bool(drives), "drives in bays", f"{len(drives)} found" if drives else "none found")
    b = read_btrfs()
    line(b is not None, "btrfs device stats", "unreadable" if b is None else f"{len(b)} device(s)")
    md = read_md()
    line(md is not None, "md arrays", "unreadable" if md is None else
         ", ".join(f"{n} ({'data' if a['data'] else 'system'})" for n, a in md.items()) or "none")
    return 0 if ok else 1


def cmd_heal(cfg, args):
    return TOOL.cmd_heal(args.dry_run)


def cmd_install(args):
    def first_run():
        # The first check records every counter as it stands and warns only
        # about drives already close to failing.
        TOOL.sh(sys.executable, os.path.join(BASE, TOOL.script), "run", "--source", "manual", timeout=600)
    return TOOL.install(
        lambda: cmd_check(Config(CONFIG_FILE), args),
        after=(first_run, lambda: cmd_status(Config(CONFIG_FILE), args)),
        done=("Installed. It checks every 15 minutes.",
              "See the last check any time:  better-unas health-monitor status",
              "Logs:                         journalctl -t health-monitor"))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", choices=("run", "status", "drive", "clear", "check", "heal", "install", "uninstall"))
    ap.add_argument("target", nargs="?", help="drive and clear: a bay number or serial")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--purge", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--source", default="manual", choices=("timer", "cron", "manual"))
    args = ap.parse_args()
    if args.command == "install":
        return cmd_install(args)
    if args.command == "uninstall":
        return TOOL.uninstall(args.purge)
    if os.geteuid() != 0:
        print("Run as root.", file=sys.stderr)
        return 2
    cfg = Config(CONFIG_FILE)
    lock, busy = TOOL.lock_for(args.command, args.source, ("run", "heal", "clear"), 60)
    if busy:
        print("Another run is in progress; skipping this one.")
        return 0
    try:
        return {"run": cmd_run, "status": cmd_status, "drive": cmd_drive, "clear": cmd_clear,
                "check": cmd_check, "heal": cmd_heal}[args.command](cfg, args)
    finally:
        if lock:
            lock.close()


if __name__ == "__main__":
    sys.exit(main())
