"""Tests of part of a drive (selective.py, core/lib/areas.py): which areas,
when the hourly run starts one, and what it records. Nothing touches a NAS.

    python3 -m unittest discover -s tests
"""

import datetime as dt
import json
import os
import tempfile
import unittest

from test_scheduling import NIGHT, Fake, ss

import actions

S, GIB = ss.selective, ss.selective.GIB
SIZE = 7814037168
PARTS = [(2048, 1050623, None), (2097152, 6291455, "md0"), (6291456, 8388607, None), (16777216, 7814037134, "md3")]
MIN = dt.timedelta(minutes=1)


def patch(test, obj, name, value):
    test.addCleanup(setattr, obj, name, getattr(obj, name))
    setattr(obj, name, value)


class Spans(unittest.TestCase):
    def test_nearby_errors_share_one_area(self):
        self.assertEqual(S.around([3 * GIB, 3 * GIB + 21000], SIZE), [(2 * GIB, 4 * GIB + 21000)])
        self.assertEqual(S.around([100, SIZE - 1], SIZE), [(0, 100 + GIB), (SIZE - 1 - GIB, SIZE - 1)])
        self.assertEqual(S.around([SIZE + 5], SIZE), [])

    def test_at_most_five_areas_and_every_error_is_in_one(self):
        bad = [n * 100 * GIB for n in range(1, 9)]
        spans = S.around(bad, SIZE)
        self.assertEqual(len(spans), 5)
        self.assertTrue(all(any(a <= s <= b for a, b in spans) for s in bad))

    def test_outside_scrubs_is_all_but_the_data_partition(self):
        self.assertEqual(S.outside_scrubs(PARTS, {"md3"}, SIZE),
                         [(0, 16777215 + GIB // 2), (7814037135 - GIB // 2, SIZE - 1)])
        self.assertEqual(S.outside_scrubs(PARTS, set(), SIZE), [])

    def test_start_uses_the_drives_own_sector_size(self):
        calls = []
        self.assertIsNone(S.start(lambda *c, **k: (calls.append(c), (64, "Testing has begun."))[1], "/dev/sda",
                                  [(0, 79), (800, 1599)], block=8))
        self.assertEqual(calls, [("smartctl", "-t", "select,0-9", "-t", "select,100-199", "-t", "afterselect,off",
                                  "/dev/sda")])
        refused = "Can't start self-test without aborting current test (50% remaining)"
        self.assertEqual(S.start(lambda *c, **k: (0, refused), "/dev/sda", [(0, 9)]), refused)
        self.assertIsNotNone(S.start(lambda *c, **k: (4, ""), "/dev/sda", [(0, 9)]))


class Runs(unittest.TestCase):
    """The hourly run with a drive whose selective test takes `polls` looks."""

    def setUp(self):
        self.fake = Fake()
        self.fake.install()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home, self.t = tmp.name, NIGHT
        for tool in ("health-monitor", "smart-scheduler"):
            os.mkdir(os.path.join(self.home, tool))
        patch(self, ss.TOOL, "home", self.home)
        patch(self, ss.TOOL, "base", os.path.join(self.home, "smart-scheduler"))
        patch(self, ss.TOOL, "others_busy", lambda t: [])
        self.cfg, self.state = ss.Config("/nonexistent"), {}
        self.alerts = ss.Alerts(self.cfg, self.state, True)
        self.started, self.polls, self.left, self.result = [], 1, {}, ("passed", None)
        self.log, self.s5 = {}, 0
        patch(self, ss, "now", lambda: self.t)
        patch(self, ss, "save_state", lambda state, dry: None)
        patch(self, ss.time, "sleep", self.sleep)
        patch(self, ss, "read_smart", self.read_smart)
        patch(self, ss, "scrub_conflict", lambda *a: None)
        patch(self, S, "facts", lambda dev: {"size": SIZE, "block": 1, "parts": PARTS})
        patch(self, S, "arrays_busy", lambda: None)
        patch(self, S, "start", self.start)

    def start(self, sh, dev, spans, block=1):
        self.started.append((dev[5:], spans))
        self.left[dev] = self.polls
        return None

    def sleep(self, seconds):
        self.t += dt.timedelta(seconds=seconds)
        for dev in list(self.left):
            self.left[dev] -= 1
            if self.left[dev] <= 0:
                del self.left[dev]
                self.log.setdefault(dev, []).insert(0, {
                    "key": "k", "type": "selective", "result": self.result[0], "hours": 1000, "lba": self.result[1]})

    def read_smart(self, dev, ids):
        return 571, {"5": self.s5}, 50 if dev in self.left else None, {"hours": 1000, "tests": self.log.get(dev, [])}

    def want(self, ago=20 * MIN, ident="a", serial="SERIAL4", updated=None):
        ss.areas.publish(os.path.join(self.home, "health-monitor"), "health-monitor", {"drives": {serial: {
            "sectors": [3 * GIB], "wanted": [{"id": ident, "at": (self.t - ago).isoformat(), "sectors": [3 * GIB]}]}}},
            updated or self.t)

    def run_once(self, windows=(), **over):
        drives = [dict({"serial": d["serial"], "slot": d["slotId"]}, **over.get(d["serial"], {}))
                  for d in self.fake.storage["disks"]]
        ss.finish_areas(self.state, self.t)
        ss.test_area(self.cfg, self.fake.storage, drives, self.state, self.t, list(windows), False)
        return self.state.get("area_results", [])

    def test_a_settled_error_is_tested_once(self):
        self.want(ago=5 * MIN)
        self.assertEqual((self.run_once(), self.started), ([], []))
        self.want()
        r = self.run_once()
        self.assertEqual(self.started, [("SERIAL4", [(2 * GIB, 4 * GIB)])])
        self.assertEqual([(x["id"], x["serial"], x["result"], x["replaced"]) for x in r], [("a", "SERIAL4", "passed", 0)])
        self.run_once()
        self.assertEqual(len(self.started), 1)

    def test_a_failure_says_where(self):
        self.want()
        self.result = ("failed", 3 * GIB + 7)
        self.assertEqual([(x["result"], x["sector"]) for x in self.run_once()], [("failed", 3 * GIB + 7)])

    def test_a_slow_test_is_picked_up_by_the_next_run(self):
        self.want()
        self.polls = 100
        self.assertEqual(self.run_once(), [])
        self.assertIn("area_test", self.state["drives"]["SERIAL4"])
        self.run_once(SERIAL4={"running": True})
        for _ in range(100):
            self.sleep(5)
        self.s5 = 2
        self.assertEqual([(x["result"], x["replaced"]) for x in self.run_once()], [("passed", 2)])
        self.assertEqual(len(self.started), 1)

    def test_it_waits_for_everything_else(self):
        self.want()
        self.run_once(SERIAL1={"running": True})
        self.run_once(windows=[ss.planner.Window(self.t, self.t + 60 * MIN, "backup", "backup", "fixed")])
        self.run_once(SERIAL4={"excluded": True})
        patch(self, S, "arrays_busy", lambda: "md0")
        self.run_once()
        self.assertEqual(self.started, [])

    def test_off_in_settings_or_a_stopped_health_monitor(self):
        self.want(updated=self.t - dt.timedelta(days=3))
        self.run_once()
        self.want()
        self.cfg.typed["TEST_FAILED_SECTORS"] = False
        self.run_once()
        self.cfg.typed.update(TEST_FAILED_SECTORS=True, MAX_STARTS_PER_NIGHT=0)      # paused
        self.run_once()
        self.assertEqual(self.started, [])

    def test_one_that_cannot_start_is_not_tried_again(self):
        self.want()
        patch(self, S, "start", lambda *a: "not supported")
        self.assertEqual([x["result"] for x in self.run_once()], ["unavailable"])
        patch(self, S, "start", self.start)
        self.run_once()
        self.assertEqual(self.started, [])

    def test_by_hand(self):
        patch(self, actions, "ss", ss)
        for name, value in (("resolve_identity", lambda cfg: ("uid", "owner", None)), ("check_access", lambda *a: None),
                            ("backup_windows", lambda *a, **k: ([], None)), ("load_state", lambda: self.state),
                            ("self_test_progress", lambda dev: None)):
            patch(self, ss, name, value)
        self.fake.storage["arrays"] = [{"name": "md3", "degraded": 0, "action": "idle"}]
        patch(self, ss, "get_storage", lambda: self.fake.storage)
        r = actions.run_now("4", "around-errors", cfg=self.cfg, lock=False, t=self.t, override=True)
        self.assertEqual((r.started, "no failed sectors" in r.message), (False, True))
        r = actions.run_now("4", "outside-scrubs", cfg=self.cfg, lock=False, t=self.t, override=True)
        self.assertTrue(r.started, r.message)
        self.assertEqual(len(self.started[0][1]), 2)
        self.assertEqual([p for m, p, _ in self.fake.calls if m == "POST"], [])       # not through UniFi
        self.sleep(5)
        self.assertEqual([x["what"] for x in self.run_once()], ["outside-scrubs"])


if __name__ == "__main__":
    unittest.main()
