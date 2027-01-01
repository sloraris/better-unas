"""Real syncs: two copies of the suite on this machine, joined by a real sshd
on the loopback address, with the forced command and the jail. Skipped unless
SITE_SYNC_REAL names a Unison program that runs here. Once it's set, nothing is
skipped: without root, Linux and sshd the tests fail. CI runs them on an arm64
machine with the shipped file. By hand, run from the site-sync folder:

    sudo sh bin/build.sh --host                    # prints where it put the program
    sudo SITE_SYNC_REAL=/path/to/it python3 -m unittest tests.test_real -v

On an arm64 machine SITE_SYNC_REAL=bin/unison-arm64 tests the shipped file.
Everything happens in a temporary folder.
"""

import hashlib
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
TOOL = os.path.dirname(HERE)
SUITE = os.path.dirname(TOOL)
REAL = os.environ.get("SITE_SYNC_REAL")
OLD = time.time() - 86400


def write(path, text, when=None):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(text)
    if when:
        os.utime(path, (when, when))


def read(path):
    try:
        with open(path) as f:
            return f.read()
    except OSError:
        return None


def tree(top):
    return sorted(os.path.relpath(os.path.join(r, f), top) for r, _, fs in os.walk(top) for f in fs)


@unittest.skipUnless(REAL, "set SITE_SYNC_REAL and run as root")
class RealSync(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if os.geteuid() != 0:
            raise RuntimeError("SITE_SYNC_REAL is set, but these tests need root")

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="site-sync-test-")
        self.addCleanup(shutil.rmtree, self.tmp)
        self.a, self.b = os.path.join(self.tmp, "a"), os.path.join(self.tmp, "b")
        for box in (self.a, self.b):
            home = os.path.join(box, "suite")
            shutil.copytree(os.path.join(SUITE, "core"), os.path.join(home, "core"),
                            ignore=shutil.ignore_patterns("tests", "__pycache__"))
            shutil.copy(os.path.join(SUITE, "VERSION"), home)
            shutil.copytree(TOOL, os.path.join(home, "site-sync"),
                            ignore=shutil.ignore_patterns("tests", "__pycache__", "data", "config", "state.json"))
            prog = os.path.join(home, "site-sync", "bin", "unison-arm64")
            shutil.copy(REAL, prog)
            os.chmod(prog, 0o755)
            with open(prog, "rb") as f:
                digest = hashlib.sha256(f.read()).hexdigest()
            write(os.path.join(home, "site-sync", "bin", "SHA256SUMS"), f"{digest}  unison-arm64\n")
        for f in ("movies", "drive", "secret"):
            os.makedirs(os.path.join(self.a, f))
            os.makedirs(os.path.join(self.b, f))
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        self.key = ""
        self.configure()
        for box in (self.a, self.b):
            self.python(box, "import site_sync; site_sync.TOOL.write_manifest()")
        self.sshd()

    def configure(self, mode="sync", **extra):
        base = {"MODE": mode, "OTHER_HOST": "127.0.0.1", "OTHER_PORT": self.port,
                "TWO_WAY": f"{self.a}/drive={self.b}/drive", "HOME_HERE": f"{self.a}/movies={self.b}/movies"}
        base.update(extra)
        write(f"{self.a}/suite/site-sync/config", "".join(f"{k}={v}\n" for k, v in base.items()))
        write(f"{self.b}/suite/site-sync/config", f"SERVE_FOLDERS={self.b}/drive, {self.b}/movies\nSERVE_KEY={self.key}\n")

    def python(self, box, code):
        subprocess.run([sys.executable, "-c", code], cwd=f"{box}/suite/site-sync", check=True)

    def tool(self, *args, env=None):
        return subprocess.run([sys.executable, f"{self.a}/suite/site-sync/site_sync.py"] + list(args),
                              capture_output=True, text=True, timeout=300, env=dict(os.environ, **(env or {})))

    def sshd(self):
        d = f"{self.b}/ssh"
        os.makedirs(d, mode=0o700)
        os.makedirs("/run/sshd", exist_ok=True)
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", f"{d}/host"], check=True)
        write(f"{d}/keys", "")
        write(f"{d}/conf", f"ListenAddress 127.0.0.1:{self.port}\nHostKey {d}/host\nAuthorizedKeysFile {d}/keys\n"
              f"StrictModes no\nPidFile none\nPasswordAuthentication no\nPermitRootLogin yes\n")
        p = subprocess.Popen(["/usr/sbin/sshd", "-D", "-f", f"{d}/conf", "-E", f"{d}/log"])
        self.addCleanup(p.wait)
        self.addCleanup(p.terminate)
        time.sleep(0.5)
        first = self.tool("connect")
        self.key = next(x for x in first.stdout.splitlines() if x.startswith("ssh-ed25519"))
        self.configure()
        # Only the key line, into this sshd's own file: no triggers on this machine.
        self.python(self.b, f"import site_sync as s; s.TOOL.keys_file = {d + '/keys'!r}; s.TOOL.heal_key(s.TOOL.key(), False)")
        self.assertEqual(self.tool("connect").returncode, 0, first.stdout)

    def ssh(self, *command):
        d = f"{self.a}/suite/site-sync/data/ssh"
        return subprocess.run(["ssh", "-F", "/dev/null", "-i", f"{d}/id_ed25519", "-o", f"UserKnownHostsFile={d}/known_hosts",
                               "-p", str(self.port), "root@127.0.0.1"] + list(command), capture_output=True, text=True,
                              stdin=subprocess.DEVNULL, timeout=60)

    def sync(self, code=0, *args):
        p = self.tool("sync", *args)
        self.assertEqual(p.returncode, code, p.stdout + p.stderr)
        return p.stdout

    def state(self, name):
        s = json.loads(read(f"{self.a}/suite/site-sync/state.json"))
        return next(v for k, v in s["pairs"].items() if k.startswith(f"{self.a}/{name}="))

    def test_a_preview_copies_nothing(self):
        self.configure("preview")
        write(f"{self.a}/drive/one.txt", "1")
        write(f"{self.b}/movies/new.mkv", "m")
        self.assertIn("preview only: 1 new for the other side", self.sync())
        self.assertEqual((tree(f"{self.b}/drive"), tree(f"{self.a}/movies")), ([], []))
        self.assertIn("one.txt", self.tool("show", f"{self.a}/drive").stdout)

    def test_two_way(self):
        write(f"{self.a}/drive/Ünï/one.txt", "1")
        write(f"{self.b}/drive/two.txt", "2")
        write(f"{self.a}/drive/.DS_Store", "x")
        os.chmod(f"{self.a}/drive/Ünï/one.txt", 0o640)
        self.sync()
        self.assertEqual(tree(f"{self.b}/drive"), ["two.txt", "Ünï/one.txt"])
        self.assertEqual(tree(f"{self.a}/drive"), [".DS_Store", "two.txt", "Ünï/one.txt"])
        self.assertEqual(os.stat(f"{self.b}/drive/Ünï/one.txt").st_mode & 0o777, 0o640)
        # a deletion travels
        os.remove(f"{self.b}/drive/two.txt")
        self.sync()
        self.assertEqual(tree(f"{self.a}/drive"), [".DS_Store", "Ünï/one.txt"])
        # changed on both sides: the newer wins, the other is kept beside it
        write(f"{self.a}/drive/Ünï/one.txt", "older", time.time() - 600)
        write(f"{self.b}/drive/Ünï/one.txt", "newer")
        self.sync()
        self.sync()         # the kept version travels at the next one
        for box in (self.a, self.b):
            names = tree(f"{box}/drive/Ünï")
            self.assertEqual(len(names), 2, names)
            self.assertEqual(sorted(read(f"{box}/drive/Ünï/{n}") for n in names), ["newer", "older"])
            self.assertEqual(read(f"{box}/drive/Ünï/one.txt"), "newer")

    def test_owners(self):
        self.configure(COPY_OWNERS="yes")
        for name, uid in (("mine", 1234), ("yours", 1235)):
            write(f"{self.a}/drive/{name}", name)
            os.chown(f"{self.a}/drive/{name}", uid, uid)
        self.sync()
        self.assertEqual([os.stat(f"{self.b}/drive/{n}").st_uid for n in ("mine", "yours")], [1234, 1235])
        os.chown(f"{self.b}/drive", 99, 99)
        self.assertIn("belongs to 0:0 here and 99:99 there", self.sync(1, f"{self.a}/drive"))

    def owner(self, path):
        st = os.stat(path)
        return st.st_uid, st.st_gid

    def test_new_files_get_the_folders_group(self):
        """Like a share: each side's folder has a group, which opens its files."""
        for box, gid in ((self.a, 988), (self.b, 977)):
            os.chown(f"{box}/drive", 988, gid)
        for box, name in ((self.a, "from-a"), (self.b, "from-b")):
            write(f"{box}/drive/{name}/f", name)
            os.chmod(f"{box}/drive/{name}/f", 0o660)
            os.chmod(f"{box}/drive/{name}", 0o770)
            for p in (f"{box}/drive/{name}", f"{box}/drive/{name}/f"):
                os.chown(p, 1000, os.stat(f"{box}/drive").st_gid)
        self.sync()
        for path in ("from-a", "from-a/f"):
            self.assertEqual(self.owner(f"{self.a}/drive/{path}"), (1000, 988))     # the original is left alone
            self.assertEqual(self.owner(f"{self.b}/drive/{path}"), (0, 977))
        for path in ("from-b", "from-b/f"):
            self.assertEqual(self.owner(f"{self.a}/drive/{path}"), (0, 988))
            self.assertEqual(self.owner(f"{self.b}/drive/{path}"), (1000, 977))
        # someone who is only in the group can open the copy
        os.chmod(self.tmp, 0o755)
        p = subprocess.run(["cat", f"{self.b}/drive/from-a/f"], user=65534, group=977, extra_groups=[], capture_output=True)
        self.assertEqual(p.stdout, b"from-a", p.stderr)
        # an edit, and the older version kept beside a clash, too
        write(f"{self.a}/drive/from-b/f", "older", time.time() - 600)
        write(f"{self.b}/drive/from-b/f", "newer")
        self.sync()
        self.sync()
        for box, gid in ((self.a, 988), (self.b, 977)):
            self.assertEqual(len(tree(f"{box}/drive/from-b")), 2)
            for n in tree(f"{box}/drive/from-b"):
                self.assertEqual(os.stat(f"{box}/drive/from-b/{n}").st_gid, gid, n)

    def test_turning_owners_on_later_leaves_the_originals(self):
        write(f"{self.a}/drive/sub/f", "x")
        for p in ("sub", "sub/f"):
            os.chown(f"{self.a}/drive/{p}", 1000, 988)
        self.sync()
        self.configure(COPY_OWNERS="yes")
        self.assertIn("set it back to no", self.sync(1, f"{self.a}/drive"))
        for p in ("sub", "sub/f"):
            self.assertEqual(self.owner(f"{self.a}/drive/{p}"), (1000, 988))
            self.assertEqual(self.owner(f"{self.b}/drive/{p}"), (0, 0))
        self.configure()
        self.sync()

    def test_turning_owners_off_later_changes_nothing(self):
        self.configure(COPY_OWNERS="yes")
        write(f"{self.a}/drive/f", "x")
        os.chown(f"{self.a}/drive/f", 1000, 988)
        self.sync()
        self.configure()
        self.assertIn("drive: both sides match", self.sync())
        for box in (self.a, self.b):
            self.assertEqual(self.owner(f"{box}/drive/f"), (1000, 988))

    def test_a_copy_cut_off_carries_on(self):
        with open(f"{self.a}/drive/big", "wb") as f:
            for _ in range(800):
                f.write(os.urandom(1 << 20))
        for i in range(5):
            write(f"{self.a}/drive/small/{i}", str(i))
        # Stop Unison as soon as the big file's temporary copy shows up over there.
        code = f"""
import glob, subprocess, sys, site_sync as s
run, procs = s.program.run, []
def popen(*a, **k):
    procs.append(subprocess.Popen(*a, **k))
    return procs[-1]
def tick():
    if glob.glob({self.b + '/drive/.unison.big*'!r}):
        procs[-1].terminate()
s.program.run = lambda args, env, limit, **k: run(args, env, limit, tick, 0.02, popen)
sys.argv = ["site_sync.py", "sync", {self.a + '/drive'!r}]
s.main()
"""
        self.python(self.a, code)
        self.assertIn("failing", self.state("drive"))
        self.assertNotIn("big", tree(f"{self.b}/drive"))
        for _ in range(10):                 # the other side notices the lost connection first
            time.sleep(1)
            if self.tool("sync", f"{self.a}/drive").returncode == 0:
                break
        self.assertEqual(tree(f"{self.b}/drive"), tree(f"{self.a}/drive"))
        self.assertEqual(subprocess.call(["cmp", f"{self.a}/drive/big", f"{self.b}/drive/big"]), 0)

    def test_home_side(self):
        write(f"{self.a}/movies/A/a.mkv", "a", OLD)
        write(f"{self.a}/movies/b.mkv", "b", OLD)
        write(f"{self.b}/movies/c.mkv", "c", OLD)
        self.sync()
        both = ["A/a.mkv", "b.mkv", "c.mkv"]
        self.assertEqual((tree(f"{self.a}/movies"), tree(f"{self.b}/movies")), (both, both))
        # the other side's deletion and change stay there; the home side's travel
        os.remove(f"{self.b}/movies/b.mkv")
        write(f"{self.b}/movies/c.mkv", "changed")
        os.remove(f"{self.a}/movies/A/a.mkv")
        os.rmdir(f"{self.a}/movies/A")
        self.sync()
        self.assertEqual(tree(f"{self.a}/movies"), ["b.mkv", "c.mkv"])
        self.assertEqual(read(f"{self.a}/movies/c.mkv"), "c")
        self.assertFalse(os.path.exists(f"{self.b}/movies/A"))
        self.assertEqual(self.state("movies")["plan"]["kept"], 2)

    def test_deleted_here_edited_there(self):
        for f in ("movies", "drive"):
            write(f"{self.a}/{f}/x.txt", "original", OLD)
            write(f"{self.a}/{f}/stays.txt", "x", OLD)
        self.sync()
        for f in ("movies", "drive"):
            os.remove(f"{self.a}/{f}/x.txt")
            write(f"{self.b}/{f}/x.txt", "edited over there")
        self.sync()
        self.sync()
        for box in (self.a, self.b):
            for f in ("movies", "drive"):
                self.assertIn("edited over there", [read(os.path.join(box, f, n)) for n in tree(f"{box}/{f}")])

    def test_the_first_sync_only_adds(self):
        """Same names on both sides before the first sync: no deletion, and
        where they differ both versions are kept."""
        for box, text, when in ((self.a, "home", OLD), (self.b, "away", None)):
            write(f"{box}/movies/m.mkv", text, when)
            write(f"{box}/drive/same.txt", "same", OLD if box == self.a else OLD - 500)
            write(f"{box}/drive/d.txt", text, when)
        self.sync()
        self.assertEqual(read(f"{self.a}/movies/m.mkv"), "home")
        self.assertEqual(read(f"{self.b}/movies/m.mkv"), "home")
        self.assertEqual(read(f"{self.a}/drive/d.txt"), "away")
        self.sync()         # the version kept beside the winner travels at the next sync
        for f in ("movies", "drive"):
            texts = [read(os.path.join(self.b, f, n)) for n in tree(f"{self.b}/{f}")]
            self.assertIn("away", texts, f)
            self.assertIn("home", texts, f)
        self.assertEqual(sum(n.startswith("same") for n in tree(f"{self.a}/drive")), 1)

    def test_many_deletions_are_held(self):
        for i in range(60):
            write(f"{self.a}/drive/d/{i}.txt", str(i))
        write(f"{self.a}/drive/stays.txt", "x")
        self.sync()
        shutil.rmtree(f"{self.b}/drive/d")
        self.sync(1, f"{self.a}/drive")
        self.assertEqual(self.state("drive")["held"], 60)
        self.assertEqual(len(tree(f"{self.a}/drive")), 61)
        self.assertEqual(self.tool("approve", f"{self.a}/drive").returncode, 0)
        self.sync(0, f"{self.a}/drive")
        self.assertEqual(tree(f"{self.a}/drive"), ["stays.txt"])
        # and the other way: files deleted here are counted there
        for i in range(60):
            write(f"{self.b}/drive/e/{i}.txt", str(i))
        self.sync()
        shutil.rmtree(f"{self.a}/drive/e")
        self.sync(1, f"{self.a}/drive")
        self.assertEqual(self.state("drive")["held"], 60)

    def test_an_empty_or_missing_folder_stops_it(self):
        write(f"{self.a}/drive/one.txt", "1")
        write(f"{self.a}/drive/two.txt", "2")
        self.sync()
        shutil.rmtree(f"{self.b}/drive")
        self.assertIn("isn't there", self.sync(1, f"{self.a}/drive"))
        os.makedirs(f"{self.b}/drive")
        self.assertIn("one side is empty", self.sync(1, f"{self.a}/drive"))
        self.assertEqual(tree(f"{self.a}/drive"), ["one.txt", "two.txt"])

    def test_the_speed_limit(self):
        """8 MB at 16 Mbps takes 4 seconds, whichever way it goes."""
        self.configure(SPEED_LIMIT=16)
        for box in (self.a, self.b):
            name = f"from-{os.path.basename(box)}"
            with open(f"{box}/drive/{name}", "wb") as f:
                f.write(os.urandom(8_000_000))
            began = time.monotonic()
            self.sync(0, f"{self.a}/drive")
            self.assertGreater(time.monotonic() - began, 3.5)
            self.assertEqual(subprocess.call(["cmp", f"{self.a}/drive/{name}", f"{self.b}/drive/{name}"]), 0)
        self.configure(SPEED_LIMIT=16, OTHER_PORT=1)
        self.sync(1, f"{self.a}/drive")
        self.assertIn("refused the connection", self.state("drive")["why"])

    def test_the_key_does_nothing_else(self):
        for command in (("id",), (), ("site-sync-serve", "-version"), ("site-sync-probe; id",),
                        ("/persistent/better-unas/better-unas",)):
            p = self.ssh(*command)
            self.assertNotEqual(p.returncode, 0, command)
            self.assertNotIn("uid=", p.stdout)
            self.assertIn("only does site-sync's own requests", p.stderr)

    def test_the_jail_hides_other_folders(self):
        write(f"{self.b}/secret/s.txt", "secret")
        d = f"{self.a}/suite/site-sync"
        # Straight to Unison, past the tool's own checks: what a stolen key could try.
        p = subprocess.run([f"{d}/bin/unison-arm64", f"{self.a}/secret", f"ssh://root@127.0.0.1:{self.port}/{self.b}/secret",
                            "-batch", "-auto", "-ui", "text", "-servercmd", "site-sync-serve", "-log=false", "-sshargs",
                            f"-F /dev/null -i {d}/data/ssh/id_ed25519 -o UserKnownHostsFile={d}/data/ssh/known_hosts"],
                           env={"HOME": self.tmp, "UNISON": f"{self.tmp}/u", "PATH": "/usr/bin:/bin"},
                           capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
        self.assertNotEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(tree(f"{self.a}/secret"), [])
        self.assertEqual(tree(f"{self.b}/secret"), ["s.txt"])


if __name__ == "__main__":
    unittest.main()
