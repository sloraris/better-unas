"""health-monitor's readers, run, heartbeat, settings and Home card. Run from
the health-monitor folder:

    python3 -m unittest discover -s tests

Nothing touches a NAS: smartctl, btrfs and sysfs come from fixtures, and the
run's reads, triggers and pings are faked.
"""

import argparse
import datetime as dt
import importlib.util
import json
import os
import shutil
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
TOOL = os.path.dirname(HERE)
ROOT = os.path.dirname(TOOL)
FIX = os.path.join(HERE, "fixtures")


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def fixture(name):
    with open(os.path.join(FIX, name)) as f:
        return f.read()


hm = load("hm_tool", os.path.join(TOOL, "health_monitor.py"))
P = load("core_plugins_for_hm", os.path.join(ROOT, "core", "plugins.py"))   # tests only


class Readers(unittest.TestCase):
    def test_smartctl_awake(self):
        r = hm.parse_smartctl(fixture("smartctl_awake.json"))
        self.assertFalse(r["asleep"])
        self.assertIsNone(r["error"])
        self.assertEqual(r["attrs"][197], {"raw": 3, "value": 100, "thresh": 0})
        self.assertEqual(r["attrs"][1]["thresh"], 6)

    def test_smartctl_standby_is_skipped_not_an_error(self):
        self.assertEqual(hm.parse_smartctl(fixture("smartctl_standby.json")),
                         {"asleep": True, "error": None, "attrs": {}})

    def test_smartctl_logs_from_a_real_drive(self):
        r = hm.parse_smartctl(fixture("smartctl_logs.json"))
        self.assertEqual((r["passed"], r["errors"], r["temp"]), (True, 8, 32))
        self.assertIn("UNC", r["error_kinds"][0])
        self.assertEqual(r["progress"], {"left": 80, "minutes": 571})
        self.assertEqual(r["long_minutes"], 571)
        self.assertEqual([(x["long"], x["result"]) for x in r["tests"]],
                         [(True, "stopped"), (True, "stopped"), (True, "passed"), (False, "passed")])

    def test_self_test_results(self):
        def entry(value, kind=2):
            return hm.parse_self_test({"type": {"value": kind}, "status": {"value": value}, "lifetime_hours": 5, "lba": 9})
        self.assertEqual(entry(0x79), {"long": True, "result": "failed", "hours": 5, "lba": 9})
        self.assertEqual(entry(0x29)["result"], "stopped")
        self.assertTrue(entry(0, 0x82)["long"])              # a captive long test
        self.assertFalse(entry(0, 1)["long"])

    def kernel_line(self, at, msg):
        return json.dumps({"__REALTIME_TIMESTAMP": str(at), "MESSAGE": msg})

    def test_kernel_log(self):
        line = "blk_update_request: I/O error, dev sdb, sector 2387385 op 0x0:(READ) flags 0x0 phys_seg 5 prio class 0"
        text = "\n".join([self.kernel_line(10, line), self.kernel_line(20, "md: md0: data-check done."),
                          self.kernel_line(30, line.replace("sdb", "sdz")), "not json",
                          json.dumps({"__REALTIME_TIMESTAMP": "40", "MESSAGE": [1, 2]})])
        old, newest = hm.parse_kernel(text, {"sdb": "SER2"})
        self.assertEqual((old, newest), ([{"serial": "SER2", "sector": 2387385, "op": "READ", "old": True}], 40))
        self.assertEqual(hm.parse_kernel(text, {"sdb": "SER2"}, after=10), ([], 40))
        self.assertEqual(hm.parse_kernel(text, {"sdb": "SER2"}, after=9)[0],
                         [{"serial": "SER2", "sector": 2387385, "op": "READ"}])
        self.assertEqual(hm.parse_kernel("", {}), ([], None))

    def test_read_kernel_remembers_where_it_got_to(self):
        calls, state = [], {}

        def sh(*cmd, timeout=60):
            calls.append(cmd)
            return 0, self.kernel_line(5000000, "x") if len(calls) == 1 else ""
        with mock.patch.object(hm, "sh", sh):
            hm.read_kernel({}, state)
            hm.read_kernel({}, state)
        self.assertEqual(state["kernel_at"], 5000000)
        self.assertNotIn("--since=@5", calls[0])
        self.assertEqual(calls[1][-1], "--since=@5")

    def test_layout_io_and_members(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d)
        self.make_md(d, "md0", array_state="clean", degraded=0, sync_action="idle", mismatch_cnt=0, level="raid1",
                     raid_disks=7)
        part = os.path.join(d, "sdb", "sdb2")
        os.makedirs(os.path.join(part, "holders", "md0"))
        os.makedirs(os.path.join(d, "md0", "md", "dev-sdb2"))
        for path, text in ((os.path.join(part, "start"), "2097152"), (os.path.join(part, "size"), "4194304"),
                           (os.path.join(d, "sdb", "stat"), "1 0 100 5 2 0 50 7 0 0 0"),
                           (os.path.join(d, "md0", "md", "dev-sdb2", "state"), "in_sync")):
            with open(path, "w") as f:
                f.write(text + "\n")
        drives = {"SER2": {"device": "/dev/sdb", "drive": 2}}
        self.assertEqual(hm.read_layout(drives, d), {"SER2": [{"start": 2097152, "size": 4194304, "array": "md0"}]})
        self.assertEqual(hm.read_io(drives, d), {"SER2": 150})
        md = hm.read_md(d, os.path.join(FIX, "swaps.txt"), os.path.join(FIX, "mounts.txt"), drives)["md0"]
        self.assertEqual((md["members"], md["disks"], md["swap"]), ({"SER2": "in_sync"}, 7, True))

    def test_smartctl_garbage(self):
        self.assertEqual(hm.parse_smartctl("")["error"], "smartctl gave no JSON")
        self.assertEqual(hm.parse_smartctl('{"smartctl": {"exit_status": 1}}')["error"], "no SMART attributes")

    def test_btrfs_stats_and_mounts(self):
        self.assertEqual(hm.parse_btrfs_stats(fixture("btrfs_stats.txt")),
                         {"/dev/mapper/vgdata-lvdata": {"write_io_errs": 0, "read_io_errs": 0, "flush_io_errs": 0,
                                                        "corruption_errs": 0, "generation_errs": 0}})
        # Two subvolumes of one filesystem: read once, at the first mount.
        self.assertEqual(hm.btrfs_mounts(fixture("mounts.txt")),
                         {"/dev/mapper/vgdata-lvdata": "/volume/VOLUME-ID"})

    def test_read_btrfs(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d)
        mounts = os.path.join(d, "mounts")
        shutil.copy(os.path.join(FIX, "mounts.txt"), mounts)
        calls = []

        def sh(*cmd, timeout=60):
            calls.append(cmd)
            return 0, fixture("btrfs_stats.txt")
        with mock.patch.object(hm, "sh", sh), mock.patch.object(hm.shutil, "which", lambda x: "/usr/bin/" + x):
            out = hm.read_btrfs(mounts)
        self.assertEqual(calls, [("btrfs", "device", "stats", "/volume/VOLUME-ID")])
        self.assertEqual(out["/dev/mapper/vgdata-lvdata"]["mount"], "/volume/VOLUME-ID")
        with mock.patch.object(hm, "sh", lambda *c, timeout=60: (1, "ERROR: not a btrfs")), \
                mock.patch.object(hm.shutil, "which", lambda x: "/usr/bin/" + x):
            self.assertIsNone(hm.read_btrfs(mounts))

    def make_md(self, root, name, holders=(), **files):
        os.makedirs(os.path.join(root, name, "md"))
        os.makedirs(os.path.join(root, name, "holders"))
        for h in holders:
            open(os.path.join(root, name, "holders", h), "w").close()
        for k, v in files.items():
            with open(os.path.join(root, name, "md", k), "w") as f:
                f.write(f"{v}\n")

    def test_read_md_tells_data_arrays_from_swap(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d)
        self.make_md(d, "md0", array_state="clean", degraded=3, sync_action="idle", mismatch_cnt=0, level="raid1")
        self.make_md(d, "md3", holders=("dm-0",), array_state="clean", degraded=0, sync_action="check",
                     mismatch_cnt=0, level="raid5")
        os.makedirs(os.path.join(d, "sda"))
        out = hm.read_md(d, os.path.join(FIX, "swaps.txt"), os.path.join(FIX, "mounts.txt"))
        self.assertEqual(sorted(out), ["md0", "md3"])
        self.assertFalse(out["md0"]["data"])
        self.assertEqual(out["md0"]["degraded"], 3)
        self.assertTrue(out["md3"]["data"])
        self.assertEqual(out["md3"]["sync_action"], "check")

    def test_bay_drives_prefers_the_api_numbers(self):
        lsblk = "sda SER1 sata disk\nsdb SER2 sata disk\nsde SER5 sata disk\nmmcblk0 EMMC1 mmc disk\n"
        with mock.patch.object(hm, "sh", lambda *c, timeout=60: (0, lsblk)), \
                mock.patch.object(hm, "storage_drives", lambda: {
                    s: {"slot": n, "reasons": []} for s, n in (("SER1", 1), ("SER2", 2), ("SER5", 5), ("GONE", 7))}):
            self.assertEqual(hm.bay_drives(), {"SER1": {"device": "/dev/sda", "drive": 1},
                                               "SER2": {"device": "/dev/sdb", "drive": 2},
                                               "SER5": {"device": "/dev/sde", "drive": 5}})
        with mock.patch.object(hm, "sh", lambda *c, timeout=60: (0, lsblk)), \
                mock.patch.object(hm, "storage_drives", lambda: None):
            self.assertEqual(sorted(hm.bay_drives()), ["SER1", "SER2", "SER5"])   # SATA only, no numbers

    def test_what_counts_as_unifi_flagging_a_drive(self):
        for state, risks, want in (("optimal", [], []), (None, None, []),
                                   ("initializing", [], []),             # a new pool being built
                                   ("initializing", ["badSectors"], ["badSectors"]),
                                   ("atRisk", [], ["at risk"]), ("atRisk", ["badSectors"], ["badSectors"]),
                                   ("degraded", [], ["state degraded"])):
            self.assertEqual(hm.unifi_reasons({"state": state, "riskReasons": risks}), want, (state, risks))


class Run(unittest.TestCase):
    """cmd_run with the NAS reads, triggers and pings faked."""

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir)
        cfg_path = os.path.join(self.dir, "config")
        with open(cfg_path, "w") as f:
            f.write("HEARTBEAT_URL=https://hc/hm\nHEARTBEAT_FAIL_URL=https://hc/hm/fail\n"
                    "SEND_ALERTS=prefail,risk,data\n")
        self.cfg = hm.Config(cfg_path, core_path=os.path.join(self.dir, "better-unas.conf"))
        self.pings = []
        self.readings = {"smart": {"SER1": {"drive": 1, "asleep": False, "error": None,
                                            "attrs": {197: {"raw": 0, "value": 100, "thresh": 0}}},
                                   "SER2": {"drive": 2, "asleep": True, "error": None, "attrs": {}}},
                         "btrfs": {"/dev/mapper/vg-lv": {"mount": "/volume/x", "counters": {"corruption_errs": 0}}},
                         "md": {"md3": {"state": "clean", "degraded": 0, "sync_action": "idle", "mismatch_cnt": 0,
                                        "level": "raid5", "data": True}}}
        for name, value in (("state_file", os.path.join(self.dir, "state.json")), ("base", self.dir),
                            ("verify_manifest", lambda: []), ("heal", lambda dry: []),
                            ("trigger_problems", lambda: []), ("ping", self.pings.append),
                            ("which", lambda x: "/usr/bin/" + x)):
            p = mock.patch.object(hm.TOOL, name, value)
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.object(hm, "read_all", lambda state, t: self.readings)
        p.start()
        self.addCleanup(p.stop)

    def test_alert_kinds_follow_the_verdict(self):
        state = {"drives": {"A": {"incident": {"verdict": hm.risk.WATCH}}, "B": {"incident": {"verdict": hm.risk.AT_RISK}},
                            "C": {"incident": {"verdict": hm.risk.PREFAIL}}, "D": {"incident": None}}}
        self.assertEqual([hm.alert_kind(state, k) for k in (
            "drive:A", "drive:B", "drive:C", "drive:D", "stall:A", "prefail:A", "btrfs:x:corruption_errs",
            "md:md3:mismatch")], ["watch", "risk", "prefail", "watch", "watch", "risk", "data", "data"])

    def test_array_alerts_from_earlier_versions_go_quietly(self):
        at = "2026-11-22T14:00:00-07:00"
        with open(os.path.join(self.dir, "state.json"), "w") as f:
            json.dump({"alerts": {"md:md3:state": {"msg": "degraded", "level": "error", "sent": at, "since": at}}}, f)
        self.run_once()
        with open(os.path.join(self.dir, "state.json")) as f:
            state = json.load(f)
        self.assertEqual((state["alerts"], state["outbox"]), ({}, []))

    def run_once(self):
        with mock.patch("builtins.print"):
            return hm.cmd_run(self.cfg, argparse.Namespace(dry_run=False, source="timer"))

    def test_baseline_then_a_corruption_error(self):
        self.assertEqual(self.run_once(), 0)
        self.assertEqual(self.pings, ["https://hc/hm"])
        state = hm.load_state()
        self.assertEqual(state["last"]["drives"], 2)
        self.assertEqual(state["last"]["asleep"], 1)
        self.assertEqual(state["last"]["volumes"], 1)
        self.readings["btrfs"]["/dev/mapper/vg-lv"]["counters"]["corruption_errs"] = 1
        self.assertEqual(self.run_once(), 1)
        self.assertEqual(self.pings[-1], "https://hc/hm/fail")
        state = hm.load_state()
        self.assertEqual(state["alerts"]["btrfs:/dev/mapper/vg-lv:corruption_errs"]["msg"],
                         "btrfs corruption errors on /volume/x: 0->1")

    def command(self, fn, target, dry=False):
        with mock.patch("builtins.print") as p:
            code = fn(self.cfg, argparse.Namespace(dry_run=dry, target=target))
        return code, "\n".join(str(c.args[0]) for c in p.call_args_list if c.args)

    def test_verdict_timeline_and_clearing_by_hand(self):
        self.run_once()
        self.readings["smart"]["SER1"]["attrs"][197]["raw"] = 30
        self.assertEqual(self.run_once(), 1)
        self.assertTrue(hm.load_state()["alerts"]["drive:SER1"]["msg"].startswith("Drive 1: At risk\n"))
        self.assertEqual([e["text"] for e in hm.load_history("SER1")][0], "S197 rose 0->30")
        code, text = self.command(hm.cmd_drive, "1")
        self.assertEqual(code, 0)
        self.assertIn("Drive 1: At risk", text)
        self.assertIn("S197 rose 0->30", text)
        self.assertEqual(self.command(hm.cmd_drive, "9")[0], 2)
        self.command(hm.cmd_clear, "1", dry=True)
        self.assertIn("drive:SER1", hm.load_state()["alerts"])
        self.assertEqual(self.command(hm.cmd_clear, "1")[0], 0)
        state = hm.load_state()
        self.assertNotIn("drive:SER1", state["alerts"])
        self.assertIsNone(state["drives"]["SER1"]["incident"])
        self.assertEqual(hm.load_history("SER1")[-1]["text"], "Drive 1: At risk cleared by hand")
        self.assertIn("no verdict to clear", self.command(hm.cmd_clear, "1")[1])
        self.assertEqual(self.run_once(), 0)

    def test_timelines_keep_the_newest_and_a_dry_run_writes_none(self):
        e = {"at": "2026-12-12T14:00:00-07:00", "kind": "sign"}
        hm.add_history({"SER1": [dict(e, text=str(i)) for i in range(hm.HISTORY_KEEP + 5)]})
        got = hm.load_history("SER1")
        self.assertEqual((len(got), got[0]["text"]), (hm.HISTORY_KEEP, "5"))
        with mock.patch("builtins.print"):
            hm.add_history({"SER2": [dict(e, text="x")]}, dry=True)
        self.assertEqual(hm.load_history("SER2"), [])
        self.assertEqual(os.path.dirname(hm.history_file("../../etc/x")), os.path.join(self.dir, "history"))

    def test_turned_off_removes_the_triggers(self):
        removed = []
        self.cfg.typed["ENABLED"] = False
        with mock.patch.object(hm.TOOL, "remove_triggers", lambda dry: removed.append(1) or ["/etc/cron.d/health-monitor"]):
            self.assertEqual(self.run_once(), 0)
            self.run_once()
        self.assertEqual(removed, [1])                      # once, not every 15 minutes
        self.assertEqual(self.pings, [])


class Settings(unittest.TestCase):
    def test_schema_and_example(self):
        schema = P.load_schema(os.path.join(TOOL, "settings.json"))
        self.assertEqual(P.check_example(schema, os.path.join(TOOL, "config.example")), [])
        self.assertFalse(set(P.field_map(schema)) & set(P.SHARED_KEYS))     # shared keys live in the core

    def test_defaults(self):
        cfg = hm.Config(os.path.join(tempfile.gettempdir(), "no-such-hm-config"),
                        core_path=os.path.join(tempfile.gettempdir(), "no-such-core-config"))
        self.assertEqual(cfg["WATCH_ATTRIBUTES"], [5, 187, 197, 198])
        self.assertEqual(cfg["QUIET_DAYS"], 7)
        self.assertEqual(cfg.errors, [])


class FakeCtx:
    def __init__(self, **cfg):
        self.values = {"ENABLED": True}
        self.values.update(cfg)

    def config(self):
        return dict(self.values)

    def config_errors(self):
        return {}


class Card(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir)
        self.plugin = load("hm_plugin", os.path.join(TOOL, "plugin.py"))
        self.state_file = os.path.join(self.dir, "state.json")
        p = mock.patch.object(self.plugin.hm.TOOL, "state_file", self.state_file)
        p.start()
        self.addCleanup(p.stop)

    def write(self, state):
        with open(self.state_file, "w") as f:
            json.dump(state, f)

    LAST = {"at": "2026-11-22T14:15:00-07:00", "drives": 7, "asleep": 3, "unread": [], "volumes": 1,
            "arrays": {"md0": {"state": "clean", "degraded": 3, "sync_action": "idle", "level": "raid1", "data": False},
                       "md3": {"state": "clean", "degraded": 0, "sync_action": "idle", "level": "raid5", "data": True}}}

    def test_no_check_yet(self):
        self.assertEqual(self.plugin.summary(FakeCtx())["state"], "unknown")

    def test_quiet_card(self):
        self.write({"last": self.LAST})
        s = self.plugin.summary(FakeCtx())
        self.assertEqual((s["state"], s["headline"]), ("ok", "Watching 7 drives"))
        self.assertEqual([(i["label"], i["value"]) for i in s["items"]], [
            ("Drives", "7 drives OK, 3 asleep"),
            ("btrfs", "no errors, 1 volume(s)"),
            ("Parity", "no mismatches found"),
            ("Last check", "Sun 22 Nov 14:15")])

    def test_alerts_show_on_their_line(self):
        self.write({"last": self.LAST, "alerts": {
            "drive:SER3": {"msg": "Drive 3: Watch\nNo replacement needed at this point.\n\nFound: 3", "level": "warning", "sent": self.LAST["at"],
                               "since": self.LAST["at"]},
            "md:md3:mismatch": {"msg": "Parity check on md3 found 8 mismatched sectors", "level": "warning",
                                "sent": self.LAST["at"], "since": self.LAST["at"]}}})
        with mock.patch.object(self.plugin, "_scheduler_installed", lambda: True):
            s = self.plugin.summary(FakeCtx())
        self.assertEqual((s["state"], s["headline"]), ("warn", "2 open alerts"))
        smart = s["items"][0]
        self.assertEqual((smart["value"], smart["status"], smart["target"]),
                         ("Drive 3: Watch. No replacement needed at this point. Found: 3", "warning", "Drives:SER3"))
        self.assertEqual(s["items"][2]["value"], "Parity check on md3 found 8 mismatched sectors")

    def test_a_cleared_alert_leaves_the_count_and_stays_on_its_line(self):
        t = self.LAST["at"]
        self.write({"last": self.LAST, "alerts": {
            "drive:SER3": {"msg": "Drive 3: Watch\nNo hurry.", "level": "warning", "sent": t, "since": t}}})
        ctx = mock.Mock(wraps=FakeCtx(), now=lambda: hm.parse_time(t))
        self.assertEqual(self.plugin.clear_alerts(ctx, ["drive:SER3"]), 1)
        s = self.plugin.summary(FakeCtx())
        self.assertEqual((s["state"], s["headline"]), ("ok", "Watching 7 drives"))
        self.assertEqual((s["items"][0]["value"], s["items"][0]["tone"]), ("Drive 3: Watch. No hurry", "dim"))

    def test_alerts_list_active_and_resolved(self):
        t = self.LAST["at"]
        self.write({"alerts": {"btrfs:d:corruption_errs": {"msg": "m", "level": "error", "sent": t, "since": t}},
                    "resolved": [{"key": "smart:S:5", "msg": "old", "level": "warning", "since": t, "sent": t,
                                  "resolved": t},
                                 {"key": "btrfs:d:corruption_errs", "msg": "again", "level": "error", "since": t,
                                  "sent": t, "resolved": t}]})
        out = self.plugin.alerts(FakeCtx())
        self.assertEqual([(a["id"], a["level"], a["active"]) for a in out],
                         [("btrfs:d:corruption_errs", "error", True), ("smart:S:5", "warn", False)])


if __name__ == "__main__":
    unittest.main()
