"""site-sync's folder rules, how it reads Unison's lists, its runs and the
answering side, with ssh and Unison faked. Run from the site-sync folder:

    python3 -m unittest discover -s tests

Unison's lines are copied from real output of 2.53.8; the names are made up.
Real syncs are in test_real.py.
"""

import argparse
import contextlib
import datetime as dt
import importlib.util
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
TOOL = os.path.dirname(HERE)
ROOT = os.path.dirname(TOOL)


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


ss = load("ss_tool", os.path.join(TOOL, "site_sync.py"))
P = load("core_plugins_for_ss", os.path.join(ROOT, "core", "plugins.py"))   # tests only
folders, program, serve, busy = ss.folders, ss.program, ss.serve, ss.busy
Pair = folders.Pair
from core.lib.alerts import Alerts  # noqa: E402  (site_sync.py put the suite home on sys.path)

TZ = dt.timezone(dt.timedelta(hours=-7))
NOON = dt.datetime(2026, 11, 23, 12, 0, tzinfo=TZ)
NIGHT = dt.datetime(2026, 11, 24, 1, 5, tzinfo=TZ)
SHARE = "/volume/1234-ab/.srv/.unifi-drive/Movies/.data"

LISTING = ("new file ---->            a new one.txt  \n"
           "         <---- new dir    photos  \n"
           "changed  ---->            report.odt  \n"
           "         <---- deleted    old  \n"
           "props    ---->            script.sh  \n"
           "changed  <-?-> changed    both.txt  \n")


def listing(text, skipped=None):
    n = len([x for x in text.splitlines() if x]) if skipped is None else skipped
    return f"{text}Synchronization incomplete at 12:00:00  (0 items transferred, {n} skipped, 0 failed)\n"


class Folders(unittest.TestCase):
    def cfg(self, **kw):
        return dict({"TWO_WAY": "", "HOME_HERE": "", "HOME_THERE": "", "MODE": "sync", "TWO_WAY_EVERY": 1,
                     "HOME_WINDOW": (dt.time(1), dt.time(7))}, **kw)

    def test_pairs(self):
        got = folders.pairs(self.cfg(TWO_WAY="/v/a/, /v/b c = /w/b c", HOME_THERE="/v/m"))
        self.assertEqual(got, [Pair("two-way", "/v/a", "/v/a"), Pair("two-way", "/v/b c", "/w/b c"),
                               Pair("home-there", "/v/m", "/v/m")])

    def test_labels(self):
        self.assertEqual(folders.label(SHARE), "Movies")
        self.assertEqual(folders.label(SHARE + "/4K"), "Movies/4K")
        self.assertEqual(folders.label("/mnt/x"), "/mnt/x")

    def test_problems(self):
        def why(**kw):
            return folders.problems(folders.pairs(self.cfg(**kw)))
        self.assertEqual(why(TWO_WAY="/v/a, /v/ab", HOME_HERE="/v/b"), [])
        self.assertIn("overlap", why(TWO_WAY="/v/a", HOME_HERE="/v/a/b")[0])
        self.assertIn("overlap", why(TWO_WAY="/v/a=/w/a, /v/b=/w/a/b")[0])     # only on the other side
        self.assertIn("too close to the top", why(TWO_WAY="/")[0])
        self.assertIn("too close to the top", why(TWO_WAY="/v/a/..")[0])
        self.assertIn("full path", why(TWO_WAY="v/a")[0])
        self.assertIn("better-unas itself", why(TWO_WAY="/persistent/better-unas/site-sync")[0])
        self.assertTrue(why(TWO_WAY="/persistent"))
        self.assertTrue(why(TWO_WAY="/v/a="))

    def test_window(self):
        late = (dt.time(23), dt.time(5))
        self.assertEqual(folders.window(late, NIGHT)[0], dt.datetime(2026, 11, 23, 23, tzinfo=TZ))
        self.assertIsNone(folders.window(late, NOON))

    def test_due(self):
        def due(rule, t, cfg=None, **rec):
            return folders.due(Pair(rule, "/v/a", "/v/a"), rec, cfg or self.cfg(), t, ss.parse_time)
        self.assertTrue(due("two-way", NOON))
        self.assertFalse(due("home-here", NOON))
        self.assertTrue(due("home-here", NIGHT))
        ago = (NOON - dt.timedelta(minutes=30)).isoformat()
        self.assertFalse(due("two-way", NOON, checked=ago, mode="sync"))
        self.assertTrue(due("two-way", NOON, checked=ago, mode="preview"))      # MODE was just changed
        self.assertTrue(due("two-way", NOON, checked=(NOON - dt.timedelta(minutes=58)).isoformat(), mode="sync"))
        self.assertFalse(due("home-here", NIGHT + dt.timedelta(hours=1), checked=NIGHT.isoformat(), mode="sync"))
        self.assertFalse(due("two-way", NOON, retry=(NOON + dt.timedelta(minutes=30)).isoformat()))


class Reading(unittest.TestCase):
    def test_items_and_plan(self):
        found = program.read_preview(1, listing(LISTING))
        self.assertEqual(len(found), 6)
        self.assertEqual(found[0], program.Item("new file", "", "a new one.txt", False))
        plan = program.plan("two-way", found, lambda side, paths: [40] if (side, paths) == ("here", ["old"]) else None)
        self.assertEqual(plan, program.Plan(new_here=1, new_there=1, replaced=1, deleted=40, clashes=1, kept=0, errors=0))

    def test_only_the_home_sides_changes_count(self):
        found = program.read_preview(1, listing(LISTING))
        here = program.plan("home-here", found)
        self.assertEqual((here.replaced, here.deleted, here.kept, here.new_here), (1, 0, 1, 1))
        there = program.plan("home-there", found)
        self.assertEqual((there.replaced, there.deleted, there.kept), (0, 1, 2))

    def test_an_unknown_word_counts_as_a_replacement(self):
        found = program.read_preview(1, listing("whatever ---->            x  \n"))
        self.assertEqual(program.plan("two-way", found).replaced, 1)

    def test_what_cannot_be_read_is_refused(self):
        for code, text in ((1, ""), (1, "something else\n"), (3, "Fatal error\n"), (-15, ""),
                           (1, listing(LISTING, skipped=7)),                    # a line is missing
                           (0, "x (1 item transferred, 0 skipped, 0 failed)")):      # a preview that copied
            with self.assertRaises(program.ProgramError, msg=repr(text)):
                program.read_preview(code, text)
        self.assertEqual(program.read_preview(0, ""), [])

    def test_a_name_with_a_line_break_only_adds(self):
        text = listing("deleted  ---->            a\nnew file ---->            b  \n", skipped=1)
        self.assertEqual(program.plan("two-way", program.read_preview(1, text)).deleted, 1)

    def test_an_emptied_side_is_refused(self):
        with self.assertRaisesRegex(program.ProgramError, "one side is empty"):
            program.read_preview(3, "The root of one of the replicas has been completely emptied.\n")

    def test_reasons_never_quote_unison(self):
        self.assertEqual(program.reason("Fatal: secret-name.pdf broke"), "Unison stopped with an error")
        self.assertIn("host key", program.reason("Host key verification failed."))
        self.assertEqual(program.reason("site-sync: another sync is still going\n"),
                         "the other UNAS said: another sync is still going")

    def test_arguments(self):
        def args(rule, preview, owners=False):
            return " ".join(program.arguments(Pair(rule, "/v/m", "/w/m"), "nas", 22, "/k", ["*.part"], owners, preview))
        there = "ssh://root@nas//w/m"
        for rule in ("two-way", "home-here", "home-there"):
            text = args(rule, True)
            for root in ("/v/m", there):
                self.assertIn(f"-noupdate {root} -nocreation {root}", text)
            self.assertNotIn("-prefer", text)
        self.assertIn("-prefer newer -copyonconflict", args("two-way", False))
        self.assertNotIn("-noupdate", args("two-way", False))
        self.assertIn("-noupdate /v/m -prefer /v/m -copyonconflict", args("home-here", False))
        self.assertIn(f"-noupdate {there} -prefer {there} -copyonconflict", args("home-there", False))
        self.assertIn("StrictHostKeyChecking=yes", args("two-way", False))
        self.assertIn("-ignore Name *.part", args("two-way", False))
        self.assertNotIn("-owner", args("two-way", False))
        self.assertIn("-owner -group -numericids", args("two-way", False, True))
        self.assertNotIn("confirmbigdel", args("two-way", False))       # the empty-side check stays on

    def test_time_limit(self):
        ticks = []
        with mock.patch.object(program, "PROGRAM", sys.executable):
            code, out, stopped = program.run(["-c", "import time; print('hi', flush=True); time.sleep(30)"], {}, 0.6,
                                             lambda: ticks.append(1), 0.25)
            self.assertTrue(stopped)
            self.assertIn("hi", out)
            self.assertGreaterEqual(len(ticks), 2)
            self.assertEqual(program.run(["-c", "print('ok')"], {}, 30), (0, "ok\n", False))


class Answering(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir)
        self.ok = os.path.join(self.dir, "ok")
        os.makedirs(os.path.join(self.ok, "d", "e"))
        for f in ("one", "d/two", "d/e/three"):
            open(os.path.join(self.ok, f), "w").close()
        os.symlink("/etc", os.path.join(self.ok, "link"))

    def ask(self, command, body=None, allowed=None):
        out = io.StringIO()
        serve.request(command, [self.ok] if allowed is None else allowed, {"program": "2.53.8"}, self.dir,
                      io.StringIO(json.dumps(body) if body else ""), out)
        return json.loads(out.getvalue())

    def test_probe(self):
        gone = os.path.join(self.dir, "gone")
        got = self.ask(serve.PROBE, {"folders": [self.ok, gone, "/etc"]}, [self.ok, gone])
        self.assertEqual(got["folders"], {self.ok: "ok", gone: "missing", "/etc": "not allowed"})
        self.assertEqual(list(got["owners"]), [self.ok])

    def test_count(self):
        self.assertEqual(self.ask(serve.COUNT, {"folder": self.ok, "paths": ["one", "d", "gone", "link"]}),
                         {"files": [1, 2, 1, 1]})
        for folder, path in (("/etc", "x"), (self.ok, "../x"), (self.ok, "/etc"), (self.ok, "link/ssh")):
            with self.assertRaises(serve.Refused, msg=path):
                self.ask(serve.COUNT, {"folder": folder, "paths": [path]})

    def test_nothing_else(self):
        for command in ("", "id", serve.PROBE + "; id", program.SERVE_WORD, serve.SERVE + " -x", "unison -server"):
            with mock.patch.object(serve, "start_jail") as jail, self.assertRaises(serve.Refused, msg=command):
                self.ask(command)
            jail.assert_not_called()

    def test_no_folder_no_jail(self):
        with mock.patch.object(serve.os, "execvp") as ex, self.assertRaises(serve.Refused):
            serve.start_jail([os.path.join(self.dir, "gone")], self.dir)
        ex.assert_not_called()


class Fake(unittest.TestCase):
    """A run with Unison and the other UNAS faked: `previews` and `syncs` are
    what Unison says, `other` what the other side's probe answers."""

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir)
        self.drive, self.movies = (os.path.join(self.dir, d) for d in ("drive", "movies"))
        os.makedirs(self.drive), os.makedirs(self.movies)
        self.t, self.calls, self.published, self.others, self.pings = NOON, [], [], [], []
        self.preview, self.real, self.counts = (0, "", False), (0, "", False), None
        self.other = {"program": "2.53.8", "suite": "v9", "starts": False,
                      "folders": {self.drive: "ok", self.movies: "ok"}, "owners": {}}
        for name, value in (("base", self.dir), ("state_file", os.path.join(self.dir, "state.json")),
                            ("verify_manifest", lambda: []), ("heal", lambda dry: []), ("trigger_problems", lambda: []),
                            ("ping", self.pings.append), ("which", lambda x: "/usr/bin/" + x),
                            ("others_busy", lambda t: list(self.others)),
                            ("publish_busy", lambda w, t, dry=False: self.published.append(list(w)))):
            self.patch(ss.TOOL, name, value)
        self.patch(ss, "now", lambda: self.t)
        self.patch(ss, "program_problem", lambda: None)
        self.patch(ss, "program_version", lambda: "2.53.8")
        self.patch(ss, "ssh", self.ssh)
        self.patch(program, "run", self.unison)
        self.patch(Alerts, "flush", lambda alerts: None)
        self.config(TWO_WAY=self.drive)

    def patch(self, obj, name, value):
        p = mock.patch.object(obj, name, value)
        p.start()
        self.addCleanup(p.stop)

    def config(self, **kw):
        values = dict({"MODE": "sync", "OTHER_HOST": "nas"}, **kw)
        path = os.path.join(self.dir, "config")
        with open(path, "w") as f:
            f.write("".join(f"{k}={v}\n" for k, v in values.items()))
        self.cfg = ss.Config(path, os.path.join(self.dir, "core-config"))
        self.assertEqual(self.cfg.errors, [])

    def ssh(self, cfg, word, ask=None, trust_new=False, timeout=60):
        if isinstance(self.other, Exception):
            raise self.other
        return self.other if word == serve.PROBE else {"files": self.counts}

    def unison(self, args, env, limit, tick=None):
        kind = "preview" if "-nocreation" in args else "sync"
        self.calls.append(kind)
        return self.preview if kind == "preview" else self.real

    def do(self, command="run", folder=None, dry=False):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = ss.COMMANDS[command](self.cfg, argparse.Namespace(dry_run=dry, source="timer", folder=folder))
        self.said = out.getvalue()
        return code

    def rec(self, folder=None):
        return next(v for k, v in ss.load_state()["pairs"].items() if k.startswith((folder or self.drive) + "="))

    def alerts(self):
        return ss.load_state().get("alerts") or {}


class Run(Fake):
    def test_nothing_set_up_does_nothing(self):
        self.config()
        self.other = AssertionError("called")
        self.assertEqual(self.do(), 0)
        self.assertEqual((self.calls, self.alerts()), ([], {}))

    def test_a_quiet_folder_is_only_compared(self):
        self.assertEqual(self.do(), 0)
        self.assertEqual(self.calls, ["preview"])
        self.assertEqual(self.rec()["ok"], NOON.isoformat())
        self.do()
        self.assertEqual(self.calls, ["preview"])           # not due again yet

    def test_changes_are_synced(self):
        self.preview = (1, listing(LISTING.replace("deleted ", "new file")), False)
        self.real = (0, "Synchronization complete at 1  (6 items transferred, 0 skipped, 0 failed)", False)
        self.assertEqual(self.do(), 0)
        self.assertEqual(self.calls, ["preview", "sync"])
        self.assertEqual(self.rec()["copied"], 6)
        self.assertEqual([w[0][4] if w else None for w in self.published], ["routine", None])
        self.assertNotIn("report.odt", self.said + json.dumps(ss.load_state()))
        self.do("show", self.drive)
        self.assertIn("report.odt", self.said)
        path = ss.list_file(folders.pairs(self.cfg)[0])
        self.assertEqual((os.stat(path).st_mode & 0o777, os.stat(os.path.dirname(path)).st_mode & 0o777), (0o600, 0o700))

    def test_preview_mode_and_dry_run_never_sync(self):
        self.preview = (1, listing(LISTING.replace("deleted ", "new file")), False)
        self.do(dry=True)
        self.assertEqual(ss.load_state().get("pairs") or {}, {})
        self.config(MODE="preview", TWO_WAY=self.drive)
        self.do()
        self.assertEqual(self.calls, ["preview", "preview"])
        self.assertIn("preview only", ss.outcome(self.rec()))

    def test_held_until_approved_once(self):
        self.preview = (1, listing("deleted  ---->            photos  \n"), False)
        self.counts = [51]
        self.real = (0, "(1 item transferred, 0 skipped, 0 failed)", False)
        self.assertEqual(self.do(), 1)
        self.assertEqual((self.calls, self.rec()["held"]), (["preview"], 51))
        alert = self.alerts()[f"held:{self.drive}={self.drive}"]
        self.assertIn("51 files", alert["msg"])
        self.assertNotIn("photos", alert["msg"])
        self.assertEqual(self.do("approve", self.drive), 0)
        self.assertEqual(self.do(), 0)                      # at once, not an hour later
        self.assertEqual(self.calls, ["preview", "preview", "sync"])
        self.assertEqual(self.alerts(), {})
        self.t += dt.timedelta(hours=2)
        self.assertEqual(self.do(), 1)                      # the approval was for one sync

    def test_an_approval_covers_only_what_it_showed(self):
        self.preview, self.counts = (1, listing("deleted  ---->            photos  \n"), False), [51]
        self.do()
        self.do("approve", self.drive)
        self.counts = [400]
        self.assertEqual(self.do(), 1)
        self.assertEqual((self.rec()["held"], self.calls), (400, ["preview", "preview"]))

    def test_a_count_that_does_not_come_back_stops_it(self):
        self.preview, self.counts = (1, listing("deleted  ---->            photos  \n"), False), None
        self.do()
        self.assertEqual(self.calls, ["preview"])
        self.assertIn("couldn't count", self.rec()["why"])

    def test_failures_become_alerts_only_when_they_last(self):
        self.other = ss.NotReady("the other UNAS didn't answer")
        self.assertEqual((self.do(), self.alerts()), (0, {}))
        self.t += dt.timedelta(minutes=15)
        self.do()
        self.t = NOON + dt.timedelta(hours=3, minutes=5)
        self.do()
        (alert,) = self.alerts().values()
        self.assertEqual((alert["level"], "didn't answer" in alert["msg"]), ("warning", True))
        self.t = NOON + dt.timedelta(days=3, hours=1)
        self.assertEqual(self.do(), 1)
        self.other = {"program": "2.53.8", "folders": {self.drive: "ok"}}
        self.t += dt.timedelta(hours=1)
        self.assertEqual((self.do(), self.alerts()), (0, {}))

    def test_the_other_side_must_fit(self):
        for change, why in (({"program": "2.50.0"}, "Unison differs"), ({"starts": True}, "both UNAS systems"),
                            ({"folders": {self.drive: "missing"}}, "isn't there on the other"),
                            ({"folders": {}}, "SERVE_FOLDERS")):
            with mock.patch.dict(self.other, change):
                self.assertEqual(self.do("sync"), 1)
            self.assertIn(why, self.rec()["why"])
        self.config(TWO_WAY=self.drive, COPY_OWNERS="yes")
        self.other["owners"] = {self.drive: "98765:1"}
        self.do("sync")
        self.assertIn("wrong user", self.rec()["why"])
        self.assertEqual(self.calls, [])

    def test_a_missing_folder_here(self):
        os.rmdir(self.drive)
        self.do()
        self.assertIn("isn't there on this UNAS", self.rec()["why"])
        self.assertFalse(os.path.exists(self.drive))

    def test_a_bad_setup_stops_everything(self):
        self.config(TWO_WAY=self.drive, HOME_HERE=self.drive + "/x")
        self.assertEqual(self.do(), 1)
        self.assertIn("overlap", self.alerts()["setup"]["msg"])
        self.assertEqual(self.do("sync"), 1)
        self.config(TWO_WAY=self.drive)
        with mock.patch.object(ss.TOOL, "verify_manifest", lambda: ["x changed"]):
            self.do()
        self.assertEqual(self.calls, [])

    def test_waits_for_scheduled_work_not_for_smart_tests(self):
        h = dt.timedelta(hours=1)
        self.others = [busy.Busy(self.t, self.t + h, "SMART test", "smart", "x", "routine")]
        self.do()
        self.assertEqual(self.calls, ["preview"])
        self.t += 2 * h
        self.others = [busy.Busy(self.t, self.t + h, "scrub", "scrub", "x", "scheduled")]
        self.do()
        self.assertEqual((self.calls, ss.load_state()["waiting"]), (["preview"], "scrub"))

    def test_the_time_limit(self):
        self.preview = (1, listing("new file ---->            big  \n"), False)
        self.real = (-15, "", True)
        self.assertEqual((self.do(), self.alerts()), (0, {}))
        self.assertIn("carries on", ss.outcome(self.rec()))
        self.do()                                           # due again at once
        self.assertEqual(self.calls, ["preview", "sync"] * 2)

    def test_away_changes_are_reported_once(self):
        self.config(HOME_HERE=self.movies)
        self.t = NIGHT
        self.preview = (1, listing("         <-?-- changed    m.mkv  \n"), False)
        self.real = (1, "(0 items transferred, 1 skipped, 0 failed)", False)
        self.assertEqual(self.do(), 0)
        self.assertEqual([a["level"] for a in self.alerts().values()], ["warning"])
        self.assertEqual(self.rec(self.movies)["plan"]["kept"], 1)

    def test_a_folder_taken_out_of_the_settings(self):
        self.preview, self.counts = (1, listing("deleted  ---->            photos  \n"), False), [51]
        self.do()
        self.config()
        self.do()
        self.assertEqual((ss.load_state()["pairs"], self.alerts()), ({}, {}))


class Plugin(Fake):
    def setUp(self):
        super().setUp()
        self.plugin = load("ss_plugin", os.path.join(TOOL, "plugin.py"))
        self.patch(self.plugin.ss, "load_state", ss.load_state)
        self.ctx = argparse.Namespace(config=lambda: self.cfg, config_errors=dict, now=lambda: self.t)

    def test_card(self):
        def card():
            got = self.plugin.summary(self.ctx)
            self.assertEqual(P.check_summary(got), [])
            return got
        self.assertEqual(card()["items"][0]["value"], "not compared yet")
        self.do()
        self.assertEqual(card()["items"][0]["status"], "ok")
        self.preview, self.counts, self.t = (1, listing("deleted  ---->            p  \n"), False), [51], NIGHT
        self.do()
        self.assertEqual((card()["state"], card()["items"][0]["status"]), ("error", "failed"))
        self.config(TWO_WAY=", ".join(f"/v/f{i}" for i in range(9)))
        self.assertEqual(len(card()["items"]), 6)
        self.config(SERVE_FOLDERS="/v/a, /v/b")
        self.assertEqual(card()["headline"], "Answers the other UNAS for 2 folders")
        self.config()
        self.assertEqual(card()["headline"], "No folders set up yet")

    def test_validate(self):
        v = self.plugin.validate
        self.assertEqual(v({"TWO_WAY": "/v/a", "OTHER_HOST": "nas"}), {})
        self.assertEqual(list(v({"TWO_WAY": "/v/a", "OTHER_HOST": ""})), ["OTHER_HOST"])
        self.assertEqual(list(v({"TWO_WAY": "/v/a", "HOME_THERE": "/v/a/b", "OTHER_HOST": "nas"})), ["HOME_THERE"])
        self.assertEqual(list(v({"SERVE_FOLDERS": "/"})), ["SERVE_FOLDERS"])


class Shipped(unittest.TestCase):
    def test_the_program_matches_its_checksum(self):
        with open(program.SUMS) as f:
            self.assertEqual(f.read().split()[0], ss.util.sha256(program.PROGRAM))
        self.assertTrue(os.access(program.PROGRAM, os.X_OK))

    def test_a_changed_program_is_refused(self):
        with tempfile.NamedTemporaryFile() as f, mock.patch.object(program, "PROGRAM", f.name):
            self.assertIn("isn't the file", ss.program_problem())

    def test_the_tool_folder(self):
        tool = P.load_tool(TOOL)
        self.assertFalse(getattr(tool, "errors", None))


if __name__ == "__main__":
    unittest.main()
