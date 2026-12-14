"""Drive verdicts (risk.py), through monitor.sample as the run calls it. Run
from the health-monitor folder:

    python3 -m unittest discover -s tests

Nothing touches a NAS: readings are built by hand.
"""

import datetime as dt
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import monitor as M  # noqa: E402
import risk as R  # noqa: E402

TZ = dt.timezone(dt.timedelta(hours=-7))
T0 = dt.datetime(2026, 12, 12, 13, 45, tzinfo=TZ)
H, D = dt.timedelta(hours=1), dt.timedelta(days=1)
CFG = {"WATCH_ATTRIBUTES": [5, 187, 197, 198], "RISE_ERROR_JUMP": 10, "QUIET_DAYS": 7,
       "EXCLUDE_SERIALS": [], "PREFAIL_MARGIN": 10, "PREFAIL_S5": 100, "PREFAIL_S187": 10,
       "PREFAIL_S197": 10, "PREFAIL_S198": 100, "MD_STATE_ALERTS": False}
SERIALS = [f"SER{n}" for n in range(1, 8)]
LAYOUT = [{"start": 2048, "size": 1048576, "array": None},
          {"start": 2097152, "size": 4194304, "array": "md0"},
          {"start": 16777216, "size": 7797259919, "array": "md3"}]


def passed(hours):
    return {"long": True, "result": "passed", "hours": hours, "lba": None}


class Nas:
    """Seven healthy drives in a RAID6 with a swap mirror, and the tool's state."""

    def __init__(self, **cfg):
        self.cfg, self.state, self.t = dict(CFG, **cfg), {}, T0
        self.drives = {s: {"drive": n, "asleep": False, "error": None, "passed": True, "errors": 0,
                           "error_kinds": [], "tests": [passed(100)], "progress": None, "hours": 1000, "temp": 32,
                           "attrs": {i: {"raw": 0, "value": 100, "thresh": 0} for i in (5, 197, 198, 199)}}
                       for n, s in enumerate(SERIALS, 1)}
        self.unifi = {s: [] for s in SERIALS}
        self.members = {s: "in_sync" for s in SERIALS}
        self.md = {"md0": self.array("raid1", data=False, swap=True), "md3": self.array("raid6", data=True, swap=False)}
        self.moved = 0
        self.extra = {}
        self.sample()

    def array(self, level, **kw):
        return dict({"state": "clean", "degraded": 0, "sync_action": "idle", "mismatch_cnt": 0, "level": level,
                     "members": self.members, "disks": 7}, **kw)

    def set(self, serial="SER7", **raw):
        for k, v in raw.items():
            self.drives[serial]["attrs"][int(k[1:])]["raw"] = v

    def sample(self, after=dt.timedelta(minutes=15), **once):
        """One check, `after` the last. Returns its messages: [(level, text)]."""
        self.t += after
        readings = {"smart": self.drives, "btrfs": None, "md": self.md, "unifi": self.unifi, "boot": "b",
                    "io": {s: self.moved for s in SERIALS}, "layout": {s: LAYOUT for s in SERIALS},
                    "jobs": [], "scheduler": True}
        readings.update(self.extra)
        readings.update(once)
        self.out = M.sample(self.cfg, self.state, readings, self.t)
        msgs, last = [], self.state.setdefault("test_alerts", {})
        for a in self.out:
            if a[0] == "raise" and last.get(a[1]) != a[2]:       # Alerts sends a message once
                last[a[1]] = a[2]
                msgs.append((a[3], a[2]))
            elif a[0] == "clear" and last.pop(a[1], None):
                msgs.append(("resolved", a[2]))
            elif a[0] == "info":
                msgs.append(("info", a[1]))
        return msgs

    def logged(self):
        return [e["text"] for a in self.out if a[0] == "log" for e in [a[2]]]

    def verdict(self, serial="SER7"):
        inc = self.state["drives"][serial]["incident"]
        return inc["verdict"] if inc else "OK"

    def finish_test(self, result="passed", serial="SER7", **kw):
        d = self.drives[serial]
        d["hours"] += 1
        d["tests"] = [{"long": True, "result": result, "hours": d["hours"], "lba": None}] + d["tests"]
        return self.sample(**kw)


def fail(sector, serial="SER7"):
    return {"serial": serial, "sector": sector, "op": "READ"}


class Drive7(unittest.TestCase):
    """The case the rules come from, sign by sign."""

    def setUp(self):
        self.nas = nas = Nas()
        nas.moved += int(140e6 * 900 / 512)
        nas.set(S197=8, S198=5)
        self.first = nas.sample()

    def test_the_first_message(self):
        self.assertEqual(self.first, [("warning", """Drive 7: Watch
No replacement needed at this point.

Problem: 8 new unreadable sectors
Drive health: SMART passed, no sectors replaced
Array: healthy, 2 more drives can fail safely
Activity: no jobs running, drive busy at 140 MB/s, 32 C
Next step: long test, as soon as possible""")])

    def replay(self):
        nas = self.nas
        nas.md["md3"]["sync_action"] = "repair"
        self.assertEqual(nas.sample(5 * H), [])
        nas.md["md3"]["sync_action"] = "idle"
        self.assertEqual(nas.sample(10 * H), [])
        self.assertIn("Array check on md3 finished, 0 mismatches", nas.logged())
        # A long test stands still and is stopped.
        nas.drives["SER7"]["progress"] = {"left": 90, "minutes": 571}
        self.assertEqual(nas.sample(), [])
        self.assertEqual(nas.sample(2 * H), [])
        (level, msg), = nas.sample(H)
        self.assertEqual((level, msg.split("\n")[:2]),
                         ("warning", ["Drive 7: long test not progressing", "Stuck at 90% left for 3 hours."]))
        self.assertEqual(nas.sample(H), [])
        nas.drives["SER7"]["progress"] = None
        self.assertEqual(nas.finish_test("stopped"), [("resolved", "Drive 7: the stuck long test has ended")])
        # Reading the bad sectors by hand, then the swap check that repairs them.
        nas.drives["SER7"].update(errors=3, error_kinds=["Error: UNC at LBA = 0x00000000 = 0"] * 3)
        self.assertEqual(nas.sample(5 * H, kernel=[fail(2387385), fail(2390064), fail(2409103)]), [])
        self.assertIn("Failed read of sector 2387385 (swap)", nas.logged())
        nas.drives["SER7"].update(errors=8)
        nas.set(S197=2)
        self.assertEqual(nas.sample(H, kernel=[fail(s) for s in (2387385, 2390064, 2387713, 2387964, 2409103)]), [])
        self.assertIn("S197 fell 8->2", nas.logged())
        nas.unifi["SER7"] = ["hardware errors"]
        self.assertEqual(nas.sample(), [("info", "Drive 7: still Watch\nUniFi reports it as at risk. "
                                                 "No new damage.")])
        self.assertEqual(nas.verdict(), "Watch")

    def test_the_test_passes(self):
        self.replay()
        day = R.day(self.nas.t - dt.timedelta(minutes=15) + 7 * D)     # seven days after the last new sector
        self.assertEqual(self.nas.finish_test(), [
            ("info", f"Drive 7: still Watch\nLong test passed. Clears {day} if nothing new appears.")])
        self.assertEqual(self.nas.sample(6 * D), [])
        self.assertEqual(self.nas.sample(D), [
            ("resolved", "Drive 7: Clear\nLong test passed. No new errors for 7 days.")])
        self.assertEqual(self.nas.verdict(), "OK")
        self.assertEqual(self.nas.sample(), [])              # UniFi's flag is still up: not a new sign

    def test_the_test_fails_twice(self):
        self.replay()
        (level, msg), = self.nas.finish_test("failed")
        self.assertEqual((level, self.nas.verdict()), ("info", "Watch"))
        (level, msg), = self.nas.finish_test("failed", after=D)
        self.assertEqual((level, self.nas.verdict()), ("error", "At risk"))
        self.assertIn("Problem: 2 long tests in a row found errors", msg)

    def test_more_damage_after_a_passed_test(self):
        self.replay()
        self.nas.finish_test()
        self.nas.set(S197=6, S5=4)
        (level, msg), = self.nas.sample(D)
        self.assertEqual((level, msg), ("error", """Drive 7: At risk
Order a replacement.

Problem: 4 more unreadable sectors after a finished long test
Drive health: SMART passed, 4 sectors replaced
Array: healthy, 2 more drives can fail safely
Activity: no jobs running, drive mostly idle, 32 C
UniFi: also reports this drive as at risk"""))


class Verdicts(unittest.TestCase):
    def setUp(self):
        self.nas = Nas()

    def test_install_is_quiet_about_old_damage(self):
        nas = Nas()
        nas.state.clear()
        nas.set(S198=14)
        nas.drives["SER7"].update(errors=2)
        nas.unifi["SER7"] = ["old"]
        self.assertEqual(nas.sample(kernel=[dict(fail(5000000), old=True)]), [])
        self.assertEqual(nas.verdict(), "OK")
        self.assertEqual(nas.sample(), [])

    def test_smart_failing_is_prefail_even_at_install(self):
        nas = Nas()
        nas.state.clear()
        nas.drives["SER7"]["passed"] = False
        (level, msg), = nas.sample()
        self.assertEqual(level, "error")
        self.assertTrue(msg.startswith("Drive 7: Pre-fail\nReplace this drive now.\n\nProblem: SMART reports the drive"))
        self.assertIn("Drive health: SMART failed", msg)

    def test_ten_sectors_at_once(self):
        self.nas.set(S5=10)
        (level, msg), = self.nas.sample()
        self.assertEqual((level, self.nas.verdict()), ("error", "At risk"))
        self.assertIn("Problem: 10 new bad sectors", msg)

    def test_more_before_the_first_test_is_the_same_incident(self):
        self.nas.set(S197=3)
        self.nas.sample()
        self.nas.set(S197=6)
        self.assertEqual(self.nas.sample(2 * D), [])
        self.nas.set(S197=7)
        (level, msg), = self.nas.sample(6 * D)               # no test within 7 days: now it counts
        self.assertEqual(level, "error")
        self.assertIn("1 more unreadable sector since 12 Dec", msg)

    def test_replacing_known_bad_sectors_is_not_new_damage(self):
        self.nas.set(S197=4)
        self.nas.sample()
        self.nas.finish_test()
        self.nas.set(S197=0, S5=4)
        self.assertEqual(self.nas.sample(), [])
        self.assertEqual(self.nas.verdict(), "Watch")

    def test_again_within_90_days(self):
        for wait, want in ((30 * D, "At risk"), (91 * D, "Watch")):
            nas = Nas()
            nas.set(S197=1)
            nas.sample()
            nas.finish_test()
            nas.sample(7 * D)
            self.assertEqual(nas.verdict(), "OK")
            nas.set(S197=2)
            nas.sample(wait)
            self.assertEqual(nas.verdict(), want)

    def test_kernel_errors_alone_open_an_incident_once(self):
        (level, msg), = self.nas.sample(kernel=[fail(20000000)])
        self.assertEqual(level, "warning")
        self.assertIn("Problem: 1 new unreadable sector in data\n", msg)
        self.assertIn("Next step: run a long test on this drive", msg)
        self.nas.finish_test()
        self.nas.sample(7 * D)
        self.nas.drives["SER7"].update(errors=1, error_kinds=["Error: UNC at LBA"])
        self.assertEqual(self.nas.sample(kernel=[fail(20000001)]), [])     # the same 4 KiB, read again
        self.assertEqual(self.nas.verdict(), "OK")

    def test_the_drives_error_log(self):
        self.nas.drives["SER7"].update(errors=2, error_kinds=["Error: ABRT at LBA = 0"] * 2)
        self.assertEqual(self.nas.sample(), [])              # refused commands are not damage
        self.assertEqual(self.nas.logged(), ["The drive logged 2 refused commands"])
        self.nas.drives["SER7"].update(errors=3, error_kinds=["Error: UNC at LBA = 0"])
        (_, msg), = self.nas.sample()
        self.assertIn("Problem: 1 new error in the drive's own log", msg)

    def test_connection_errors_need_no_long_test(self):
        nas = Nas(WATCH_ATTRIBUTES=[5, 197, 198, 199])
        nas.set(S199=5)
        (level, msg), = nas.sample()
        self.assertEqual(level, "warning")
        self.assertIn("Problem: 5 new connection errors", msg)
        self.assertIn("Possible connection fault", msg)
        nas.set(S199=90)
        self.assertEqual(nas.sample(8 * D), [])
        self.assertEqual(nas.verdict(), "Watch")
        self.assertEqual(nas.sample(7 * D), [("resolved", "Drive 7: Clear\nNo new errors for 7 days.")])

    def test_several_drives_at_once(self):
        for s in ("SER2", "SER3", "SER7"):
            self.nas.set(s, S197=1)
        msgs = self.nas.sample()
        self.assertEqual(len(msgs), 3)
        self.assertIn("Possible shared cause: Drive 2 and Drive 3 also have new errors", msgs[2][1])

    def test_watch_waits_for_a_test_started_by_anyone(self):
        self.nas.set(S197=1)
        self.nas.sample()
        self.assertEqual(self.nas.sample(20 * D), [])
        self.assertEqual(self.nas.finish_test()[0][0], "resolved")

    def test_unifi_alone(self):
        self.nas.unifi["SER7"] = ["x"]
        (level, msg), = self.nas.sample()
        self.assertEqual(level, "warning")
        self.assertIn("Problem: UniFi reports this drive as at risk", msg)
        self.nas.unifi["SER7"] = []
        self.assertEqual(self.nas.sample()[0][1],
                         "Drive 7: still Watch\nUniFi no longer reports it as at risk.")

    def test_context(self):
        job = {"label": "UniFi backup Photos", "kind": "backup", "start": T0, "end": T0 + 9 * H}
        note = {"label": "maintenance 12 Dec (copying media)", "kind": "snoozed", "start": T0, "end": T0 + 9 * H}
        planned = {"label": "smart-scheduler test on Drive 7", "kind": "planned",
                   "start": T0.replace(hour=22, minute=0), "end": T0 + 20 * H}
        self.nas.md["md3"]["sync_action"] = "check"
        self.nas.set(S197=1)
        (_, msg), = self.nas.sample(jobs=[job, note, planned], restarted=True)
        self.assertIn("Activity: array check running, UniFi backup Photos due, drive mostly idle, 32 C, "
                      "restarted since the last check, maintenance 12 Dec (copying media)\n", msg)
        self.assertTrue(msg.endswith("Next step: long test, today at 22:00"), msg)

    def test_by_hand(self):
        self.nas.set(S5=20)
        self.nas.sample()
        self.assertEqual(self.nas.sample(60 * D), [])        # At risk stays
        self.assertEqual(R.clear(self.nas.state, "SER7", self.nas.t)[0], "Drive 7: At risk cleared by hand")
        self.assertIsNone(R.clear(self.nas.state, "SER7", self.nas.t))

    def test_no_message_talks_to_the_reader(self):
        with open(os.path.join(os.path.dirname(HERE), "risk.py")) as f:
            messages = f.read().split("# ------------------------------------------------------------------ messages")[1]
        self.assertNotRegex(messages, r"\b([Yy]ou|[Yy]our|I|I'll|we)\b")


class Dropped(unittest.TestCase):
    def setUp(self):
        self.nas = Nas()

    def drop(self):
        self.nas.members.pop("SER7", None)
        self.nas.md["md3"]["degraded"] = 1

    def test_reseat_then_replace(self):
        nas = self.nas
        self.drop()
        (level, msg), = nas.sample()
        self.assertEqual((level, msg.split("\n\n")[0]), ("error", "Drive 7: Pre-fail\nThe array has stopped using this "
                                                         "drive. Reseat it; if it drops out again, replace it."))
        self.assertIn("Array: degraded, 6 of 7 drives working, 1 more drive can fail safely", msg)
        self.assertEqual(nas.sample(), [])
        nas.members["SER7"] = "spare"
        self.assertEqual(nas.sample(), [])
        nas.members["SER7"], nas.md["md3"]["degraded"] = "in_sync", 0
        self.assertEqual(nas.sample(), [])
        self.assertEqual(nas.verdict(), "Pre-fail")
        self.drop()
        self.assertIn("again. Replace it now.", nas.sample()[0][1])

    def test_a_dead_drive_that_vanished(self):
        self.drop()
        del self.nas.drives["SER7"], self.nas.unifi["SER7"]
        (_, msg), = self.nas.sample()
        self.assertTrue(msg.startswith("Drive 7: Pre-fail"))
        self.assertIn("SMART can't be read", msg)
        self.assertEqual(self.nas.sample(3 * D), [])         # stays while the array misses it
        self.nas.members["SER8"], self.nas.md["md3"]["degraded"] = "in_sync", 0
        self.nas.sample()
        self.assertEqual(self.nas.sample(H), [("resolved", "Drive 7: removed\nThe drive is no longer in its bay.")])

    def test_faulty_in_the_swap_mirror_is_not_a_data_drop(self):
        self.nas.md["md0"].update(members={"SER1": "in_sync"}, degraded=6)
        self.assertEqual(self.nas.sample(), [])

    def test_an_unreadable_bay_list_closes_nothing(self):
        self.nas.set(S5=20)
        self.nas.sample()
        gone = self.nas.drives.pop("SER7")
        self.assertEqual(self.nas.sample(2 * H, unifi=None), [])
        self.nas.drives["SER7"] = gone
        self.nas.sample()
        self.assertEqual(self.nas.verdict(), "At risk")


class Upgrade(unittest.TestCase):
    def test_open_counter_alerts_become_one_verdict(self):
        nas = Nas()
        nas.set(S197=2, S198=5)
        nas.drives["SER7"]["tests"] = [passed(990)]          # ten hours ago, after the rise
        nas.state = {"baselined": T0.isoformat(), "smart": {"SER7": {"5": 0, "197": 2, "198": 5}}, "rises": {}}
        nas.state["alerts"] = {}
        at = (nas.t - 2 * D).isoformat()
        for k, n in (("197", 8), ("198", 5)):
            key = f"smart:SER7:{k}"
            nas.state["rises"][key] = {"msg": f"Drive 7 - S{k} 0->{n} (SER7)", "level": "warning", "opened": at, "last": at}
            nas.state["alerts"][key] = {"msg": "x"}
        msgs = nas.sample()
        self.assertEqual(nas.state["alerts"], {})
        self.assertIn("Problem: 8 new unreadable sectors", msgs[0][1])
        self.assertTrue(nas.state["drives"]["SER7"]["incident"]["clean"])
        self.assertNotIn("Activity", msgs[0][1])


class ShortPass(unittest.TestCase):
    """A pass logged far sooner than the drive can be read proves nothing."""

    def setUp(self):
        self.nas = Nas()
        self.d = self.nas.drives["SER7"]
        self.d["long_minutes"] = 571
        self.nas.set(S197=3)
        self.nas.sample()

    def run_test(self, length):
        self.d["progress"] = {"left": 90, "minutes": 571}
        self.nas.sample()
        self.d["progress"] = None
        self.d["hours"] += int(length / H)
        return self.nas.finish_test(after=length)

    def test_it_does_not_clear_the_verdict(self):
        self.assertEqual(self.run_test(2 * H), [
            ("info", "Drive 7: still Watch\nLong test ended too soon to have read the whole drive, "
                     "so its pass doesn't count.")])
        self.assertEqual(self.nas.sample(8 * D), [])
        self.assertEqual(self.nas.verdict(), "Watch")
        self.assertEqual(self.run_test(9 * H)[0][0], "resolved")

    def test_damage_after_it_is_not_damage_after_a_finished_test(self):
        self.run_test(2 * H)
        self.nas.set(S197=4)
        self.assertEqual(self.nas.sample(), [])
        self.assertEqual(self.nas.verdict(), "Watch")

    def test_the_log_alone_shows_it(self):
        # Nothing seen for days: the test before it ended three hours earlier.
        self.d["tests"] = [passed(1003), dict(passed(1000), result="stopped")] + self.d["tests"]
        self.assertIn("doesn't count", self.nas.sample(3 * D)[0][1])

    def test_a_failure_may_come_early(self):
        self.assertIn("Long test found errors", self.nas.finish_test("failed")[0][1])


class Stall(unittest.TestCase):
    def test_a_large_drive_gets_longer_and_moving_again_clears(self):
        nas = Nas()
        nas.drives["SER7"]["progress"] = {"left": 50, "minutes": 2400}
        nas.sample()
        self.assertEqual(nas.sample(11 * H), [])
        self.assertEqual(nas.sample(H)[0][0], "warning")
        nas.drives["SER7"]["progress"] = {"left": 40, "minutes": 2400}
        self.assertEqual(nas.sample(), [("resolved", "Drive 7: the long test is moving again, 40% left")])


class AreaTests(unittest.TestCase):
    """Short tests around failed sectors, which smart-scheduler runs."""

    def setUp(self):
        self.nas = Nas()
        self.nas.extra = {"area_testing": True, "area_tests": []}

    def wanted(self):
        return R.wanted(self.nas.state).get("SER7", {}).get("wanted", [])

    def result(self, result, sector=None, replaced=0, ident=None, what="around errors"):
        self.nas.extra["area_tests"].append({
            "id": ident or self.wanted()[0]["id"], "serial": "SER7", "at": self.nas.t.isoformat(),
            "result": result, "sector": sector, "replaced": replaced, "what": what})
        return self.nas.sample()

    def test_new_errors_ask_for_one_test(self):
        (_, msg), = self.nas.sample(kernel=[fail(2387385), fail(2390064)])
        self.assertIn("Next step: short test around the failed sectors, then a long test", msg)
        (w,), first = self.wanted(), self.wanted()[0]["id"]
        self.assertEqual(w["sectors"], [2387385, 2390064])
        self.nas.sample(kernel=[fail(2409103)])
        (w,) = self.wanted()
        self.assertEqual(w["sectors"], [2387385, 2390064, 2409103])
        self.assertNotEqual(w["id"], first)
        self.nas.sample(kernel=[fail(2409103)])                  # known already
        self.assertEqual(self.wanted(), [w])

    def test_a_pass_keeps_watch(self):
        self.nas.sample(kernel=[fail(2387385)])
        (level, msg), = self.result("passed", replaced=2)
        self.assertEqual((level, msg), ("info", """Drive 7: still Watch
Short test passed: the area around the failed sectors can be read again.
Drive health: 2 sectors replaced by the drive
Next step: long test of the whole drive"""))
        self.assertIn("Short test of the failed sectors passed, 2 sectors replaced", self.nas.logged())
        self.assertEqual((self.wanted(), self.nas.verdict(), self.nas.sample()), ([], "Watch", []))

    def test_a_failure_in_swap_is_tested_once_more_after_a_check(self):
        self.nas.sample(kernel=[fail(2387385)])
        (_, msg), = self.result("failed", 2387385)
        self.assertIn("a sector in swap still can't be read.\nNext step: run a check of the swap array (md0)", msg)
        self.assertEqual(self.wanted(), [])
        for action in ("check", "idle"):
            self.nas.md["md0"]["sync_action"] = action
            self.nas.sample()
        self.assertEqual(len(self.wanted()), 1)
        (_, msg), = self.result("failed", 2387385)
        self.assertIn("Short test failed again", msg)
        for action in ("check", "idle"):
            self.nas.md["md0"]["sync_action"] = action
            self.nas.sample()
        self.assertEqual(self.wanted(), [])

    def test_a_failure_in_data_points_to_a_scrub(self):
        self.nas.sample(kernel=[fail(20000000)])
        (_, msg), = self.result("failed", 20000000)
        self.assertIn("Next step: run a scrub in UniFi Drive", msg)
        for action in ("check", "idle"):                         # the other array
            self.nas.md["md0"]["sync_action"] = action
            self.nas.sample()
        self.assertEqual(self.wanted(), [])

    def test_a_long_test_covers_the_area(self):
        self.nas.sample(kernel=[fail(2387385)])
        self.nas.finish_test()
        self.assertEqual(self.wanted(), [])

    def test_one_that_could_not_run_or_was_started_by_hand_is_only_logged(self):
        self.nas.sample(kernel=[fail(2387385)])
        self.assertEqual(self.result("unavailable"), [])
        self.assertIn("Short test of the failed sectors couldn't run", self.nas.logged())
        self.assertEqual(self.result("passed", ident="manual:1", what="outside-scrubs"), [])
        self.assertIn("Short test of the areas scrubs don't read passed", self.nas.logged())
        self.assertEqual((self.nas.sample(), self.nas.logged()), ([], []))


if __name__ == "__main__":
    unittest.main()
