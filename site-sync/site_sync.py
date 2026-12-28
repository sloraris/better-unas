#!/usr/bin/env python3
"""site-sync: keep folders on two UNAS systems the same, in the same layout.

One UNAS (the one with OTHER_HOST and the folders in its settings) starts
every sync, over SSH. The other has site-sync installed too, and only answers.
Every 15 minutes (a systemd timer, with a cron line as backup) the first one:

  1. picks the folders that are due: two-way ones every TWO_WAY_EVERY hours,
     the ones with a home side once a night in HOME_WINDOW
  2. previews each: Unison lists what it would change and changes nothing
  3. stops there if MODE=preview, or if more than MAX_CHANGES files would be
     deleted or replaced, and waits for you to approve it
  4. otherwise syncs the folder

Files are compared and copied by Unison, the one program this tool ships
(bin/README.md). Nothing is installed on the NAS.

Usage:
  site_sync.py run             one check (what the timer runs)
  site_sync.py status          every folder's last sync, and open alerts
  site_sync.py check           self-check, the other UNAS included
  site_sync.py connect         set up or test the connection to the other UNAS
  site_sync.py sync [FOLDER]   sync now, due or not (every folder without a name)
  site_sync.py show FOLDER     the paths in the last list of changes
  site_sync.py approve FOLDER  let a sync that was held back go ahead once
  site_sync.py heal            restore the timer, the cron line and the other UNAS's key line
  site_sync.py install         what install.sh runs
  site_sync.py uninstall [--purge]
  site_sync.py serve           answer the other UNAS (its SSH key runs this)

Options:
  --dry-run   change nothing: previews only, no healing, no alerts, no state writes
  --source    who started this run (timer, cron, manual); set by the triggers

Standard library only, plus better-unas's core library (core/lib).
"""

import argparse
import datetime as dt
import json
import os
import re
import subprocess
import sys
import syslog

BASE = os.path.dirname(os.path.realpath(__file__))
sys.path.insert(0, BASE)
sys.path.insert(1, os.path.dirname(BASE))   # the suite home, for core.lib
import access  # noqa: E402  (lives next to this file)
import folders  # noqa: E402
import program  # noqa: E402
import serve  # noqa: E402
from core.lib import alerts as lib_alerts  # noqa: E402
from core.lib import busy, util  # noqa: E402
from core.lib.tool import Tool  # noqa: E402

NAME = "site-sync"


class SiteSync(Tool):
    """A tool that also keeps the other UNAS's key line (access.py) the way
    it keeps its triggers: put back when missing or changed, taken out when the
    key leaves the settings, the tool is turned off or it's uninstalled."""

    keys_file = access.FILE

    def key(self):
        """The key the settings let in, or ""."""
        cfg = self.config()
        return access.key_part(cfg["SERVE_KEY"]) if cfg["ENABLED"] else ""

    def heal_key(self, key, dry):
        """What was done about the line: [] when it was right, or can't be
        changed (trigger_problems then says so)."""
        try:
            have = access.read(self.keys_file)
            want = access.fixed(have, self.base, key)
            if want == have:
                return []
            if not dry:
                access.write(self.keys_file, want)
        except OSError:
            return []
        what = "removed" if not key else "rewrote" if access.ours(have, self.base) else "restored"
        return [f"{what} the other UNAS's key line in {self.keys_file}"]

    def key_problems(self):
        key = self.key()
        try:
            text = access.read(self.keys_file)
        except OSError as e:
            return [f"{self.keys_file} can't be read ({e.strerror})"] if key else []
        out = []
        if access.fixed(text, self.base, key) != text:
            out.append(f"the other UNAS's key line in {self.keys_file} is " + ("missing or changed" if key else "still there"))
        if key and access.loose(text, self.base, key):
            out.append(f"{self.keys_file} has the other UNAS's key on another line too, without site-sync's limits; "
                       "delete that line")
        return out

    def heal(self, dry):
        return super().heal(dry) + self.heal_key(self.key(), dry)

    def trigger_problems(self):
        return super().trigger_problems() + self.key_problems()

    def remove_triggers(self, dry):
        return super().remove_triggers(dry) + ([self.keys_file + " (its line)"] if self.heal_key("", dry) else [])


TOOL = SiteSync(NAME, __file__, required=("ssh", "ssh-keygen", "unshare", "mount", "systemctl"))
CONFIG_FILE = TOOL.config_file

LIMIT = dt.timedelta(hours=12)       # the longest one folder's sync may take
LATE = dt.timedelta(days=3)          # no finished sync for this long is an error
QUIET = dt.timedelta(hours=3)        # a failure shorter than this isn't worth an alert
SOON = dt.timedelta(minutes=15)      # a job that starts this soon counts as now

now = util.now
parse_time = util.parse_time
load_state = TOOL.load_state
trigger_problems = TOOL.trigger_problems


class NotReady(Exception):
    """The other UNAS, or a folder, isn't ready. The message is for the user."""


def log(msg, level=syslog.LOG_INFO):
    TOOL.log(msg, level)


def Config(path, core_path=None):
    return TOOL.config(path, core_path)


# --------------------------------------------------------------------------- files of its own

def data_dir(*parts):
    """A folder for the key, Unison's records and the lists of changes. Only
    root can read it, since the lists hold file names."""
    path = os.path.join(TOOL.base, "data", *parts)
    os.makedirs(path, mode=0o700, exist_ok=True)
    return path


def list_file(pair):
    return os.path.join(data_dir("lists"), folders.safe_name(folders.key(pair)) + ".txt")


def program_problem():
    """Why the shipped program can't be used, or None."""
    if not os.path.isfile(program.PROGRAM):
        return "bin/unison-arm64 is missing"
    want = (util.read_file(program.SUMS) or "").split()
    if not want or util.sha256(program.PROGRAM) != want[0]:
        return "bin/unison-arm64 isn't the file that was released"
    if not os.access(program.PROGRAM, os.X_OK):
        return "bin/unison-arm64 isn't marked as a program"
    return None if program_version() else "bin/unison-arm64 doesn't start on this UNAS"


def program_version():
    """"2.53.8", or None if the program doesn't start."""
    rc, out = TOOL.sh(program.PROGRAM, "-version", timeout=30)
    words = out.split()
    return words[2] if rc == 0 and words[:2] == ["unison", "version"] and len(words) > 2 else None


# --------------------------------------------------------------------------- the other UNAS

def ssh_options(cfg, trust_new=False):
    return program.ssh_options(data_dir("ssh"), cfg["OTHER_HOST"], cfg["OTHER_PORT"], cfg["SPEED_LIMIT"], trust_new)


def ssh(cfg, word, ask=None, trust_new=False, timeout=60):
    """One request to the other UNAS (serve.py). Returns its answer."""
    cmd = ["ssh"] + ssh_options(cfg, trust_new) + [f"root@{cfg['OTHER_HOST']}", word]
    try:
        p = subprocess.run(cmd, input=json.dumps(ask or {}).encode(), capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise NotReady("the other UNAS didn't answer in time") from None
    except OSError as e:
        raise NotReady(f"ssh didn't start: {e}") from None
    if p.returncode:
        raise NotReady(program.reason(p.stderr.decode("utf-8", "replace")).replace(
            "Unison stopped with an error", "the other UNAS didn't answer as site-sync"))
    try:
        answer = json.loads(p.stdout)
    except ValueError:
        answer = None
    if not isinstance(answer, dict):
        raise NotReady("the other UNAS didn't answer as site-sync")
    return answer


def probe(cfg, pairs, trust_new=False):
    """Ask the other UNAS what it has. Raises NotReady when nothing could sync."""
    answer = ssh(cfg, serve.PROBE, {"folders": [p.there for p in pairs]}, trust_new)
    mine, theirs = program_version(), answer.get("program")
    if mine != theirs:
        raise NotReady(f"Unison differs: {mine} here, {theirs} there; update better-unas on both")
    if answer.get("starts"):
        raise NotReady("both UNAS systems have folders to sync set up; clear them on one, so only one starts syncs")
    return answer


def pair_problem(cfg, pair, answer, state):
    """Why this pair can't sync right now, or None."""
    if not os.path.isdir(pair.here):
        return f"{pair.here} isn't there on this UNAS"
    found = (answer.get("folders") or {}).get(pair.there)
    if found == "ok":
        mine, theirs = serve.owner(pair.here), (answer.get("owners") or {}).get(pair.there)
        if not re.fullmatch(r"\d+:\d+", theirs or ""):
            return "the other UNAS didn't say who the folder belongs to"
        if cfg["COPY_OWNERS"] and folders.key(pair) in state.get("without_owners", []):
            # Unison would take every difference in owner for a change on both
            # sides, and could give the originals to root.
            return ("COPY_OWNERS was turned on after this folder was synced without it, which could change who owns the "
                    "original files; set it back to no")
        if cfg["COPY_OWNERS"] and mine != theirs:
            return f"the folder belongs to {mine} here and {theirs} there, so COPY_OWNERS would give files to the wrong user"
        return None
    if found == "missing":
        return f"{pair.there} isn't there on the other UNAS"
    return f"the other UNAS doesn't allow {pair.there}; add it to its SERVE_FOLDERS"


# --------------------------------------------------------------------------- one folder

def ignored(cfg):
    return [x.strip() for x in cfg["IGNORE"].split(",") if x.strip()]


def unison(cfg, alerts, pair, group, preview, limit, dry=False):
    """`group` is the folder's group over there. On each side new files get the
    group its own folder has."""
    args = program.arguments(pair, cfg["OTHER_HOST"], ssh_options(cfg), ignored(cfg), cfg["COPY_OWNERS"], preview, group)
    # A long copy holds up the next checks, so the outside monitor hears from here.
    return program.run(args, program.environment(data_dir("archive"), "starter"), limit.total_seconds(),
                       tick=lambda: TOOL.heartbeat(cfg, alerts, dry), group=os.stat(pair.here).st_gid)


def preview(cfg, alerts, pair, group, limit, dry=False):
    """(items, Plan) of what a sync would do now. Changes nothing in the folders."""
    code, text, stopped = unison(cfg, alerts, pair, group, True, limit, dry)
    if stopped:
        raise program.ProgramError("comparing the folders took too long; it carries on at the next try")
    found = program.read_preview(code, text)

    def count(side, paths):
        if side == "here":
            return program.count_files(pair.here, paths)
        answer = ssh(cfg, serve.COUNT, {"folder": pair.there, "paths": paths}, timeout=600)
        files = answer.get("files")
        if not isinstance(files, list) or len(files) != len(paths):
            raise NotReady("the other UNAS couldn't count the files a sync would delete")
        return files
    return found, program.plan(pair.rule, found, count)


def write_list(pair, found, dry):
    """Keep the names behind the counts, for `show`. They never go into an
    alert or the log."""
    if dry:
        return
    text = "".join(f"{'error' if i.error else i.here or '-':<9}{i.there or '-':<9} {i.path!r}\n" for i in found)
    util.write_atomic(list_file(pair), text.encode("utf-8", "backslashreplace").decode(), 0o600, NAME)


def sync_pair(cfg, alerts, pair, group, state, rec, t, limit, dry=False):
    """Preview one pair and, if nothing holds it back, sync it. Updates rec."""
    found, plan = preview(cfg, alerts, pair, group, limit, dry)
    write_list(pair, found, dry)
    rec.update(checked=t.isoformat(), mode=cfg["MODE"], plan=plan._asdict())
    rec.pop("held", None)
    lost = plan.replaced + plan.deleted
    if dry or cfg["MODE"] == "preview":
        for k in ("copied", "failed", "partial"):
            rec.pop(k, None)
        return
    if lost > cfg["MAX_CHANGES"] and lost > rec.get("approved", 0):
        rec["held"] = lost
        rec.pop("approved", None)
        return
    rec.pop("approved", None)
    if not found:
        rec.update(ok=t.isoformat(), copied=0, failed=0)
        return
    # Kept when the folder leaves the settings, as Unison's own records are.
    without = state.setdefault("without_owners", [])
    if not cfg["COPY_OWNERS"] and folders.key(pair) not in without:
        without.append(folders.key(pair))
        TOOL.save_state(state, dry)         # before anything is copied, in case this run is cut off
    code, text, stopped = unison(cfg, alerts, pair, group, False, limit)
    if stopped:
        # Not a failure: what was copied stays, and the next check carries on.
        rec.pop("checked")
        rec["partial"] = t.isoformat()
        return
    total = program.totals(text)
    if program.EMPTIED in text or code >= program.FATAL or code < 0 or (total is None and code):
        raise program.ProgramError(program.reason(text))
    copied, _, failed = total or (0, 0, 0)
    rec.pop("partial", None)
    rec.update(copied=copied, failed=failed)
    if not failed:
        rec["ok"] = now().isoformat()


def note_failure(rec, why, t):
    rec.setdefault("failing", t.isoformat())
    rec.update(why=why, retry=(t + folders.RETRY).isoformat())


def pair_alerts(alerts, pair, rec, t):
    """Open, reword or clear this pair's alerts. Counts and the folder only,
    never a file name."""
    k, name = folders.key(pair), folders.label(pair.here)
    if rec.get("failing"):
        since = parse_time(rec["failing"])
        if t - since >= QUIET:
            last = parse_time(rec.get("ok"))
            old = t - (last or since) >= LATE
            alerts.raise_(f"fail:{k}", f"{name} isn't syncing: {rec['why']}.", "error" if old else "warning")
    elif rec.get("failed") or (rec.get("plan") or {}).get("errors"):
        alerts.raise_(f"fail:{k}", f"{name}: some files couldn't be read or copied. They're tried again at the next sync.",
                      "warning")
    else:
        alerts.clear(f"fail:{k}", f"{name} is syncing again.")
    if rec.get("held"):
        key, text = f"held:{k}", (f"{name} is on hold: a sync would delete or replace {rec['held']} files. Nothing was "
                                  f"changed.\nLook: better-unas site-sync show {name}\n"
                                  f"Allow it once: better-unas site-sync approve {name}")
        if key in alerts.active and not alerts.active[key].get("cleared"):
            alerts.reword(key, text)
        alerts.raise_(key, text, "error")
    else:
        alerts.clear(f"held:{k}", f"{name} is no longer on hold.")
    kept = (rec.get("plan") or {}).get("kept", 0)
    if kept:
        where = "the other UNAS" if pair.rule == "home-here" else "this UNAS"
        key, text = f"kept:{k}", (f"{name}: files were changed or deleted on {where}, which may only add files here. "
                                  "Those changes stay there and aren't copied.")
        alerts.raise_(key, text, "warning", "data")
    else:
        alerts.clear(f"kept:{k}")


# --------------------------------------------------------------------------- a check

def hold(cfg, t):
    """The busy window of a scheduled or more important job that syncs wait
    for, or None. Routine ones (a SMART test that is simply due) don't count:
    one lasts most of a day, and both can use the drives at once."""
    for w in busy.blocking(TOOL.others_busy(t), "scheduled"):
        if w.start <= t + SOON and w.end > t:
            return w
    return None


def sync_all(cfg, state, alerts, t, wanted, dry=False):
    """Sync the wanted pairs, one after the other."""
    recs = state.setdefault("pairs", {})
    try:
        answer = probe(cfg, wanted)
        state["other"] = {k: answer.get(k) for k in ("program", "suite")}
    except NotReady as e:
        for p in wanted:
            note_failure(recs.setdefault(folders.key(p), {}), str(e), t)
        log(f"not syncing: {e}", syslog.LOG_WARNING)
        return
    for p in wanted:
        name, rec, began = folders.label(p.here), recs.setdefault(folders.key(p), {}), now()
        limit = LIMIT
        night = folders.window(cfg["HOME_WINDOW"], began)
        if p.rule != "two-way" and night:
            limit = max(dt.timedelta(minutes=10), night[1] - began)
        why = pair_problem(cfg, p, answer, state)
        try:
            if why:
                raise NotReady(why)
            if not dry:
                TOOL.publish_busy([(began, began + limit, f"site-sync copying {name}", "running", "routine")], began)
            group = int(answer["owners"][p.there].split(":")[1])
            sync_pair(cfg, alerts, p, group, state, rec, began, limit, dry)
            rec.pop("failing", None), rec.pop("why", None), rec.pop("retry", None)
            log(f"{name}: {outcome(rec)}")
        except (NotReady, program.ProgramError) as e:
            note_failure(rec, str(e), began)
            log(f"{name}: not synced: {e}", syslog.LOG_WARNING)
        finally:
            TOOL.publish_busy((), now(), dry)
        TOOL.save_state(state, dry)


def all_alerts(cfg, state, alerts, pairs, t):
    recs = state.setdefault("pairs", {})
    keys = {folders.key(p) for p in pairs}
    for gone in [k for k in recs if k not in keys]:
        del recs[gone]
    for a in [a for a in alerts.active if a.split(":")[0] in ("fail", "held", "kept") and a.split(":", 1)[1] not in keys]:
        alerts.clear(a, "No longer synced: " + folders.label(a.split(":", 1)[1].split("=")[0]) + ".")
    for p in pairs:
        pair_alerts(alerts, p, recs.get(folders.key(p)) or {}, t)


def setup_problems(cfg, pairs):
    """What in the settings stops every sync."""
    out = folders.problems(pairs) + folders.serve_problems(served(cfg))
    if pairs and not cfg["OTHER_HOST"]:
        out.append("folders are set but OTHER_HOST is empty")
    why = program_problem() if pairs or served(cfg) else None
    return out + ([why] if why else [])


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
    trusted = TOOL.self_check(cfg, alerts, dry)
    pairs = folders.pairs(cfg)
    wrong = setup_problems(cfg, pairs) + ([] if trusted else ["its own files changed since install"])
    if wrong:
        alerts.raise_("setup", "site-sync isn't syncing: " + "; ".join(wrong) + ".")
    else:
        alerts.clear("setup")
        recs = state.setdefault("pairs", {})
        due = [p for p in pairs if folders.due(p, recs.get(folders.key(p)) or {}, cfg, t, parse_time)]
        w = hold(cfg, t) if due else None
        state["waiting"] = w.label if w else None
        if due and not w:
            sync_all(cfg, state, alerts, t, due, dry)
        all_alerts(cfg, state, alerts, pairs, now())
    state["last_tick"] = now().isoformat()
    alerts.flush()
    TOOL.heartbeat(cfg, alerts, dry)
    TOOL.save_state(state, dry)
    return 1 if alerts.has_errors() else 0


# --------------------------------------------------------------------------- commands by hand

def pick(pairs, name):
    """The pairs a folder's name, or its path on either side, means."""
    name = name.rstrip("/")
    return [p for p in pairs if name in (folders.label(p.here), folders.label(p.there), p.here, p.there)]


def one_pair(cfg, args):
    hits = pick(folders.pairs(cfg), args.folder or "")
    if len(hits) == 1:
        return hits[0]
    names = ", ".join(folders.label(p.here) for p in folders.pairs(cfg)) or "none set up"
    print(f"Name one folder ({names}).")
    return None


def cmd_sync(cfg, args):
    pairs = folders.pairs(cfg)
    wanted = pick(pairs, args.folder) if args.folder else pairs
    if not wanted:
        print("No such folder." if args.folder else "No folders to sync are set up on this UNAS.")
        return 2
    wrong = setup_problems(cfg, pairs) + TOOL.verify_manifest()
    if wrong:
        print("Not syncing: " + "; ".join(wrong) + ".")
        return 1
    state = load_state()
    alerts = TOOL.alerts(cfg, state, args.dry_run)
    sync_all(cfg, state, alerts, now(), wanted, args.dry_run)
    all_alerts(cfg, state, alerts, pairs, now())
    alerts.flush()
    TOOL.save_state(state, args.dry_run)
    recs = [state["pairs"].get(folders.key(p)) or {} for p in wanted]
    return 1 if any(r.get("failing") or r.get("held") or r.get("failed") for r in recs) else 0


def cmd_approve(cfg, args):
    pair = one_pair(cfg, args)
    if pair is None:
        return 2
    state = load_state()
    rec = (state.get("pairs") or {}).get(folders.key(pair)) or {}
    if not rec.get("held"):
        print(f"{folders.label(pair.here)} isn't on hold.")
        return 1
    if args.dry_run:
        print(f"(dry-run) would allow {rec['held']} files to be deleted or replaced, once.")
        return 0
    rec["approved"] = rec["held"]
    rec["mode"] = "approved"            # differs from MODE, so the next check takes it at once
    TOOL.save_state(state, False)
    print(f"Allowed once: up to {rec['held']} files deleted or replaced in {folders.label(pair.here)}. The next check "
          "syncs it" + ("." if pair.rule == "two-way" else f", inside {cfg.values['HOME_WINDOW']}.")
          + f"\nNow: better-unas site-sync sync {folders.label(pair.here)}")
    return 0


def cmd_show(cfg, args):
    pair = one_pair(cfg, args)
    if pair is None:
        return 2
    text = util.read_file(list_file(pair))
    if text is None:
        print("Not compared yet.")
    else:
        print(f"{'here':<9}{'there':<9} path\n{text}" if text else "The last comparison found nothing to change.")
    return 0


def outcome(rec):
    """One line on how a pair stands."""
    if rec.get("failing"):
        return f"failing: {rec['why']}"
    p = rec.get("plan")
    if not p:
        return "not compared yet"
    if rec.get("held"):
        return f"on hold: {rec['held']} files would be deleted or replaced"
    parts = [f"{p[k]} {what}" for k, what in (("new_here", "new for this side"), ("new_there", "new for the other side"),
                                              ("replaced", "replaced"), ("deleted", "deleted"),
                                              ("clashes", "changed on both sides"), ("kept", "left alone"),
                                              ("errors", "unreadable")) if p.get(k)]
    if rec.get("mode") == "preview" or not (rec.get("ok") or rec.get("partial") or rec.get("failed")):
        return "preview only: " + (", ".join(parts) or "both sides match")
    if rec.get("partial"):
        return "still copying; the next check carries on"
    if rec.get("failed"):
        return f"{rec['failed']} not copied, {rec['copied']} copied"
    return ", ".join(parts) or "both sides match"


RULE_WORDS = {"two-way": "two-way", "home-here": "home is this UNAS", "home-there": "home is the other UNAS"}


def cmd_status(cfg, args):
    state = load_state()
    print("site-sync\n")
    if not cfg["ENABLED"]:
        print("Turned off (ENABLED=no).\n")
    last = parse_time(state.get("last_tick"))
    print(f"Last check   {last:%a %d %b %H:%M}" if last else "No check yet. The timer runs one every 15 minutes.")
    pairs = folders.pairs(cfg)
    if not pairs:
        print("Folders      none to sync from this UNAS")
    else:
        print(f"Mode         {cfg['MODE']}" + (" (nothing is copied)" if cfg["MODE"] == "preview" else ""))
        print(f"Other UNAS   {cfg['OTHER_HOST'] or 'not set'}"
              + (f", at most {cfg['SPEED_LIMIT']} Mbps each way" if cfg["SPEED_LIMIT"] else ""))
    if served(cfg):
        print(f"Allows       {', '.join(folders.label(f) for f in served(cfg))}"
              + ("" if cfg["SERVE_KEY"] else " (no key for the other UNAS yet)"))
    if state.get("waiting"):
        print(f"Waiting for  {state['waiting']}")
    for p in pairs:
        rec = (state.get("pairs") or {}).get(folders.key(p)) or {}
        ok = parse_time(rec.get("ok"))
        print(f"\n{folders.label(p.here)} ({RULE_WORDS[p.rule]})\n  {outcome(rec)}")
        print(f"  Last synced {ok:%a %d %b %H:%M}" if ok else "  Never synced")
    active = lib_alerts.open_alerts(state)
    print(f"\nOpen alerts: {len(active) or 'none'}")
    for _, a in sorted(active.items()):
        print(f"  [{a['level']}] " + a["msg"].replace("\n", "\n      "))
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
    line(not trig, "timer, cron and key line", "; ".join(trig))
    missing = TOOL.missing_tools()
    line(not missing, "required tools", "missing " + ", ".join(missing) if missing else "")
    why = program_problem()
    line(why is None, "Unison", why or program_version())
    pairs = folders.pairs(cfg)
    for p in folders.problems(pairs) + folders.serve_problems(served(cfg)):
        line(False, "folders", p)
    for f in served(cfg):
        line(os.path.isdir(f), f"allowed folder {f}", "" if os.path.isdir(f) else "not there")
    if served(cfg) and not cfg["SERVE_KEY"]:
        print("        no key for the other UNAS yet: `better-unas site-sync connect` over there prints it")
    if not pairs:
        print("        no folders to sync from this UNAS" + ("" if served(cfg) else "; nothing happens until you set some"))
        return 0 if ok else 1
    if not cfg["OTHER_HOST"]:
        line(False, "other UNAS", "OTHER_HOST is empty")
        return 1
    try:
        answer = probe(cfg, pairs)
        line(True, "other UNAS", f"answers, with Unison {answer.get('program')}")
        for p in pairs:
            why = pair_problem(cfg, p, answer, load_state())
            line(why is None, f"folder {folders.label(p.here)}", why or RULE_WORDS[p.rule])
    except NotReady as e:
        line(False, "other UNAS", str(e))
    return 0 if ok else 1


def cmd_connect(cfg, args):
    """Make the key, print it for the other UNAS's settings, and test it."""
    if not cfg["OTHER_HOST"]:
        print("Set OTHER_HOST to the other UNAS's address first.")
        return 2
    if args.dry_run:
        print("(dry-run) would make a key if there is none, and test the connection.")
        return 0
    d = data_dir("ssh")
    key = os.path.join(d, "id_ed25519")
    if not os.path.isfile(key):
        rc, out = TOOL.sh("ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", NAME, "-f", key)
        if rc:
            print(f"Couldn't make a key: {out}")
            return 1
        print("Made a key for the other UNAS.")
    known = os.path.join(d, "known_hosts")
    first = not util.read_file(known)
    try:
        answer = probe(cfg, folders.pairs(cfg), trust_new=first)
    except NotReady as e:
        print(f"Not connected: {e}.\n\nOn the other UNAS, install site-sync, set SERVE_FOLDERS, and set SERVE_KEY\n"
              "(Settings > site-sync, \"The other UNAS's key\") to this:\n\n"
              f"{access.key_part(util.read_file(key + '.pub') or '')}\n\n"
              "Saving it there lets this key do site-sync's own requests and nothing else. After a hand edit,\n"
              "run there: better-unas site-sync heal\n\nThen run this again.")
        answer = None
    if first and util.read_file(known):
        _, out = TOOL.sh("ssh-keygen", "-l", "-f", known)
        print(f"\nThe other UNAS's host key, trusted from now on:\n  {out}\n"
              "Compare it with this, run on the other UNAS:\n"
              "  for f in /etc/ssh/ssh_host_*_key.pub; do ssh-keygen -l -f $f; done")
    if answer is None:
        return 1
    print(f"\nConnected. The other UNAS answers with Unison {answer.get('program')}.")
    bad = [why for why in (pair_problem(cfg, p, answer, load_state()) for p in folders.pairs(cfg)) if why]
    print("\n".join(bad) if bad else "Next: better-unas site-sync sync --dry-run")
    return 1 if bad else 0


def served(cfg):
    return [a for a, _ in folders.split(cfg["SERVE_FOLDERS"])]


def cmd_serve(cfg, args):
    """Answer the other UNAS. Only its answer goes to stdout; a refusal goes
    to stderr, where the caller looks for it."""
    command = os.environ.get("SSH_ORIGINAL_COMMAND", "")
    try:
        if not cfg["ENABLED"]:
            raise serve.Refused("site-sync is turned off here")
        allowed = served(cfg)
        wrong = folders.serve_problems(allowed) + ([program_problem()] if program_problem() else [])
        if wrong:
            raise serve.Refused("; ".join(wrong))
        info = {"program": program_version(), "suite": util.read_file(os.path.join(TOOL.home, "VERSION")),
                "starts": bool(folders.pairs(cfg))}
        data_dir("archive")
        return serve.request(command, allowed, info, data_dir(), sys.stdin, sys.stdout)
    except (serve.Refused, ValueError, OSError) as e:
        print(f"site-sync: {e}", file=sys.stderr)
        return 1


def cmd_heal(cfg, args):
    return TOOL.cmd_heal(args.dry_run)


def cmd_install(args):
    if os.path.isfile(program.PROGRAM) and os.geteuid() == 0:
        os.chmod(program.PROGRAM, 0o755)
    return TOOL.install(
        lambda: cmd_check(Config(CONFIG_FILE), args),
        after=(lambda: cmd_status(Config(CONFIG_FILE), args),),
        done=("Installed. It syncs nothing until you set folders and turn MODE to sync.",
              "Set it up:   README.md, \"Setting it up\"",
              "Status:      better-unas site-sync status",
              "Logs:        journalctl -t site-sync"))


def cmd_uninstall(args):
    try:
        had = access.ours(access.read(TOOL.keys_file), TOOL.base)
    except OSError:
        had = []
    code = TOOL.uninstall(args.purge)
    if had and code == 0:
        left = access.ours(access.read(TOOL.keys_file), TOOL.base)
        print(f"Delete the site-sync line in {TOOL.keys_file} yourself: it couldn't be changed." if left
              else f"Removed the other UNAS's key line from {TOOL.keys_file}.")
    return code


COMMANDS = {"run": cmd_run, "status": cmd_status, "check": cmd_check, "connect": cmd_connect, "sync": cmd_sync,
            "show": cmd_show, "approve": cmd_approve, "heal": cmd_heal, "serve": cmd_serve}
LOCKED = ("run", "connect", "sync", "approve", "heal")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", choices=tuple(COMMANDS) + ("install", "uninstall"))
    ap.add_argument("folder", nargs="?", help="sync, show and approve: a folder's name or path")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--purge", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--source", default="manual", choices=("timer", "cron", "manual"))
    args = ap.parse_args()
    if args.command == "install":
        return cmd_install(args)
    if args.command == "uninstall":
        return cmd_uninstall(args)
    if os.geteuid() != 0:
        print("Run as root.", file=sys.stderr)
        return 2
    cfg = Config(CONFIG_FILE)
    lock, held = TOOL.lock_for(args.command, args.source, LOCKED, 60)
    if held:
        print("Another run is in progress; skipping this one." if args.source != "manual"
              else "A sync is still going; try again when it's done (better-unas site-sync status).")
        return 0 if args.source != "manual" else 1
    try:
        return COMMANDS[args.command](cfg, args)
    finally:
        if lock:
            lock.close()


if __name__ == "__main__":
    sys.exit(main())
