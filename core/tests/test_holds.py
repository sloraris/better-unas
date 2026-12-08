"""Snoozed days and maintenance windows (core/lib/holds.py), how the busy
registry hands them to every tool, and the `better-unas snooze`,
`maintenance` and `unsnooze` commands. Run from the repository root:

    python3 -m unittest discover -s core/tests
"""

import datetime as dt
import io
import json
import os
import shutil
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.normpath(os.path.join(HERE, "..", ".."))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from core import cli as C                 # noqa: E402
from core.lib import busy                  # noqa: E402
from core.lib import holds as H            # noqa: E402

D = dt.date
NOW = dt.datetime(2026, 12, 8, 10, 0).astimezone()      # Tue 08 Dec, local time
TODAY = NOW.date()


def at(day, hour=0):
    return dt.datetime.combine(day, dt.time(hour)).astimezone()


class Store(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.home)


class HoldsFile(Store):
    def test_add_load_remove(self):
        h = H.add(self.home, TODAY, TODAY, "snooze", NOW)
        m = H.add(self.home, D(2026, 12, 10), D(2026, 12, 14), "maintenance", NOW, "  copying media back ")
        self.assertEqual([x["id"] for x in H.load(self.home)], [h["id"], m["id"]])
        self.assertEqual(m["note"], "copying media back")
        self.assertEqual([x["id"] for x in H.covering(H.load(self.home), D(2026, 12, 12))], [m["id"]])
        self.assertEqual(H.covering(H.load(self.home), D(2026, 12, 9)), [])
        self.assertEqual(H.remove(self.home, m["id"], TODAY)["id"], m["id"])
        self.assertIsNone(H.remove(self.home, m["id"], TODAY))
        self.assertEqual([x["id"] for x in H.load(self.home)], [h["id"]])

    def test_refuses_the_past_and_backwards_ranges(self):
        with self.assertRaisesRegex(ValueError, "already passed"):
            H.add(self.home, TODAY - H.DAY, TODAY, "snooze", NOW)
        with self.assertRaisesRegex(ValueError, "before the first"):
            H.add(self.home, D(2026, 12, 12), D(2026, 12, 10), "maintenance", NOW)
        self.assertFalse(os.path.exists(H.path(self.home)))

    def test_dry_run_writes_nothing(self):
        H.add(self.home, TODAY, TODAY, "snooze", NOW, dry=True)
        self.assertFalse(os.path.exists(H.path(self.home)))

    def test_ended_holds_are_dropped_on_save_and_bad_rows_ignored(self):
        with open(H.path(self.home), "w") as f:
            json.dump({"holds": [
                {"id": "old", "first": "2026-12-01", "last": "2026-12-02", "kind": "snooze"},
                {"id": "bad", "first": "2026-12-12", "last": "2026-12-10", "kind": "snooze"},
                {"id": "odd", "first": "2026-12-12", "last": "2026-12-12", "kind": "holiday"},
                "not a hold"]}, f)
        self.assertEqual([h["id"] for h in H.load(self.home)], ["old"])
        H.add(self.home, TODAY, TODAY, "snooze", NOW)
        self.assertNotIn("old", [h["id"] for h in H.load(self.home)])

    def test_broken_file_is_empty(self):
        with open(H.path(self.home), "w") as f:
            f.write("{")
        self.assertEqual(H.load(self.home), [])
        self.assertEqual(H.load(None), [])

    def test_labels(self):
        one = {"first": TODAY, "last": TODAY, "kind": "snooze", "note": ""}
        run = dict(one, last=D(2026, 12, 10))
        m = dict(run, kind="maintenance", note="copying")
        self.assertEqual(H.label(one), "snoozed day Tue 08 Dec")
        self.assertEqual(H.label(run), "snoozed days 08 Dec to 10 Dec")
        self.assertEqual(H.label(m), "maintenance window 08 Dec to 10 Dec (copying)")

    def test_parse_day(self):
        self.assertEqual(H.parse_day("2026-12-24", TODAY), D(2026, 12, 24))
        self.assertEqual(H.parse_day("+3", TODAY), D(2026, 12, 11))
        self.assertEqual(H.parse_day("3", D(2026, 12, 10)), D(2026, 12, 13))
        self.assertEqual(H.parse_day("Today", TODAY), TODAY)
        self.assertEqual(H.parse_day("tomorrow", TODAY), D(2026, 12, 9))
        self.assertEqual(H.parse_day("today", D(2026, 12, 12), TODAY), TODAY)    # not the base
        with self.assertRaisesRegex(ValueError, "not a date"):
            H.parse_day("next week", TODAY)


class Registry(Store):
    def test_windows_cover_whole_local_days(self):
        H.add(self.home, D(2026, 12, 10), D(2026, 12, 11), "maintenance", NOW)
        (start, end, label, kind, tier), = H.windows(self.home, NOW)
        self.assertEqual((start, end), (at(D(2026, 12, 10)), at(D(2026, 12, 12))))
        self.assertEqual((label, kind, tier), ("maintenance window 10 Dec to 11 Dec", "snoozed", "scheduled"))
        self.assertEqual(H.windows(self.home, at(D(2026, 12, 12), 1)), [])        # over

    def test_busy_read_includes_holds_and_they_never_go_stale(self):
        h = H.add(self.home, TODAY, TODAY, "snooze", NOW)
        later = NOW + dt.timedelta(hours=10)                                      # still Tue 08 Dec
        os.utime(H.path(self.home), (0, 0))                                       # an old file
        (w,) = busy.read(self.home, later)
        self.assertEqual((w.tool, w.kind, w.tier, w.label), ("better-unas", "snoozed", "scheduled", H.label(h)))

    def test_routine_and_scheduled_wait_urgent_and_manual_do_not(self):
        H.add(self.home, TODAY, TODAY, "snooze", NOW)
        others = busy.read(self.home, NOW, exclude="smart-scheduler")
        for tier, blocked in (("routine", True), ("scheduled", True), ("urgent", False), ("manual", False)):
            with self.subTest(tier=tier):
                self.assertEqual(bool(busy.overlapping(busy.blocking(others, tier), NOW, NOW + H.DAY)), blocked)

    def test_running_routine_and_scheduled_jobs_give_way_when_the_day_starts(self):
        H.add(self.home, D(2026, 12, 9), D(2026, 12, 9), "snooze", NOW)
        t = at(D(2026, 12, 8), 23) + dt.timedelta(minutes=50)                    # 10 minutes before
        others = busy.read(self.home, t)
        for tier, gives_way in (("routine", True), ("scheduled", True), ("urgent", False)):
            mine = [busy.Busy(t - dt.timedelta(hours=1), t + dt.timedelta(hours=8), "a job", "running", "x", tier)]
            with self.subTest(tier=tier):
                self.assertEqual(bool(busy.must_yield(mine, others, t)), gives_way)
        early = [busy.Busy(t, t + dt.timedelta(hours=8), "a job", "running", "x", "routine")]
        self.assertEqual(busy.must_yield(early, others, t - dt.timedelta(hours=2)), [])  # not yet


class Commands(Store):
    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        cli = C.CLI(self.home, out, err, updater=object(), ask=False, root_check=False, clock=lambda: NOW)
        try:
            rc = cli.run(list(argv))
        except C.UsageError as e:
            rc, err = C.USAGE_ERROR, io.StringIO(str(e))
        except C.Problem as e:
            rc, err = C.PROBLEM, io.StringIO(str(e))
        return rc, out.getvalue(), err.getvalue()

    def test_snooze_and_unsnooze(self):
        rc, out, _ = self.run_cli("snooze", "tomorrow")
        self.assertEqual(rc, 0)
        self.assertIn("Set the snoozed day Wed 09 Dec: routine tests and scheduled scrubs wait", out)
        rc, out, _ = self.run_cli("unsnooze", "2026-12-09")
        self.assertEqual((rc, out.strip()), (0, "Removed the snoozed day Wed 09 Dec."))
        rc, _, err = self.run_cli("unsnooze", "2026-12-09")
        self.assertEqual((rc, err), (C.PROBLEM, "Wed 09 Dec 2026 isn't snoozed"))

    def test_maintenance_with_a_relative_end_and_a_note(self):
        rc, out, _ = self.run_cli("maintenance", "today", "+4", "copying", "media", "back")
        self.assertEqual(rc, 0)
        self.assertIn("maintenance window 08 Dec to 12 Dec (copying media back)", out)
        rc, out, _ = self.run_cli("unsnooze", "+2")                   # any day in it removes it all
        self.assertIn("Removed the maintenance window 08 Dec to 12 Dec", out)
        self.assertEqual(H.load(self.home), [])

    def test_usage_errors_change_nothing(self):
        for argv in (("snooze",), ("snooze", "yesterday"), ("snooze", "2026-12-01"), ("maintenance", "today"),
                     ("maintenance", "+3", "today"), ("snooze", "today", "extra"), ("snooze", "--all")):
            with self.subTest(argv=argv):
                self.assertEqual(self.run_cli(*argv)[0], C.USAGE_ERROR)
        self.assertFalse(os.path.exists(H.path(self.home)))


if __name__ == "__main__":
    unittest.main()
