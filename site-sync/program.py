"""Running Unison and reading what it says.

Unison (https://github.com/bcpierce00/unison) does the comparing and copying.
It is the one program site-sync ships: bin/unison-arm64, a single file with
every library inside it (bin/README.md says where it comes from).

Every sync is two calls. The first is a preview: the same comparison with
every change forbidden on both sides, so Unison lists what it would do and
does none of it. The counts from that list decide whether the second call,
the real one, happens at all.
"""

import os
import re
import shlex
import subprocess
import sys
from collections import namedtuple

HERE = os.path.dirname(os.path.abspath(__file__))
RELAY = os.path.join(HERE, "relay.py")
PROGRAM = os.path.join(HERE, "bin", "unison-arm64")
SUMS = os.path.join(HERE, "bin", "SHA256SUMS")
# The command Unison asks the other UNAS to run. There it is a request to
# serve.py, not a program: see serve.request().
SERVE_WORD = "site-sync-serve"
STOP_GRACE = 60          # seconds Unison gets to stop cleanly at the time limit

# Exit codes (the manual's "Exit Code").
FATAL = 3

NEW = ("new file", "file", "new dir", "dir", "new link", "link")
CHANGED = ("changed", "chgd lnk", "chgd dir", "renamed", "rnmd dir")
DELETED = ("deleted",)
DETAILS = ("props",)     # only the date or the permissions differ

ITEM = re.compile(r"^(.{8}) (error|<-\?->|<=\?=>|---->|====>|<----|<====|--\?->|==\?=>|<-\?--|<=\?==|<-M->|<=M=>)"
                  r" (.{8})   (.*)$")
SUMMARY = re.compile(r"\((\d+) items? transferred, (\d+) skipped, (\d+) failed\)")
EMPTIED = "completely emptied"

# here, there: what happened to the path on each side ("" for nothing)
Item = namedtuple("Item", "here there path error")


class ProgramError(Exception):
    """Unison didn't do what was asked. The message never holds a file name."""


def environment(data, side):
    """Unison's whole environment. The host name is fixed because Unison files
    its record of the last sync under it: a renamed UNAS would start over."""
    return {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "HOME": data, "LC_ALL": "C", "TERM": "dumb",
            "UNISON": data, "UNISONLOCALHOSTNAME": f"site-sync-{side}"}


def ssh_options(ssh_dir, host, port, mbps=0, trust_new=False):
    """The ssh options, as a list. Nothing is read from root's own ssh setup.
    An unknown or changed host key is refused, except by `connect` the first
    time. With a speed limit (megabits a second), relay.py makes the connection."""
    options = ["-F", "/dev/null", "-p", str(port), "-i", os.path.join(ssh_dir, "id_ed25519"),
            "-o", "IdentitiesOnly=yes", "-o", "BatchMode=yes",
            "-o", f"StrictHostKeyChecking={'accept-new' if trust_new else 'yes'}",
            "-o", f"UserKnownHostsFile={os.path.join(ssh_dir, 'known_hosts')}",
            "-o", "ConnectTimeout=20", "-o", "ServerAliveInterval=30", "-o", "ServerAliveCountMax=6"]
    if mbps:
        relay = shlex.join([sys.executable, "-I", RELAY, str(mbps * 125000), host, str(port)])
        options += ["-o", "ProxyCommand=" + relay.replace("%", "%%")]
    return options


def remote_root(host, there):
    return f"ssh://root@{host}/{there}"


def join_words(words):
    """Words as one setting for Unison, which splits it at spaces again."""
    return " ".join(re.sub(r"([\\ ])", r"\\\1", w) for w in words)


def arguments(pair, host, ssh, ignore, owners, preview, group):
    """Unison's command line for one pair; `ssh` is ssh_options(), `group` the
    number of the group the folder has over there. The first root is always
    this UNAS."""
    here, there = pair.here, remote_root(host, pair.there)
    args = [here, there, "-ui", "text", "-batch", "-auto", "-terse", "-color", "false", "-log=false",
            "-contactquietly", "-times", "-perms", "-1", "-fastcheck", "true",
            "-ignorelocks",             # the run lock and serve.lock already keep syncs apart
            "-servercmd", f"{SERVE_WORD}-{group}", "-sshargs", join_words(ssh)]
    for name in ignore:
        args += ["-ignore", f"Name {name}"]
    if owners:
        args += ["-owner", "-group", "-numericids"]
    if preview:
        for root in (here, there):
            args += ["-noupdate", root, "-nocreation", root]
    elif pair.rule == "two-way":
        args += ["-prefer", "newer", "-copyonconflict"]
    else:
        home = here if pair.rule == "home-here" else there
        args += ["-noupdate", home, "-prefer", home, "-copyonconflict"]
    return args


def run(args, env, limit, tick=lambda: None, every=600, popen=subprocess.Popen, group=None):
    """Run Unison for at most `limit` seconds, calling tick() every `every`
    seconds. With `group`, the files it makes belong to that group. Returns
    (exit code, output, stopped). Stopping it is safe: files are swapped in
    whole, and the next sync carries on."""
    p = popen([PROGRAM] + args, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
              group=group)
    stopped, left = False, limit
    while not stopped:
        try:
            out, _ = p.communicate(timeout=min(left, every))
            break
        except subprocess.TimeoutExpired:
            left -= every
            stopped = left <= 0
            tick()
    if stopped:
        p.terminate()
        try:
            out, _ = p.communicate(timeout=STOP_GRACE)
        except subprocess.TimeoutExpired:
            p.kill()
            out, _ = p.communicate()
    return p.returncode, out.decode("utf-8", "surrogateescape"), stopped


def items(text):
    """The Item for each path Unison lists."""
    out = []
    for line in text.replace("\r", "\n").split("\n"):
        m = ITEM.match(line)
        if m:
            here, action, there, path = m.groups()
            path = path[:-2] if path.endswith("  ") else path
            out.append(Item(here.strip(), there.strip(), path, action == "error"))
    return out


def totals(text):
    """(transferred, skipped, failed) from Unison's last line, or None."""
    found = SUMMARY.findall(text)
    return tuple(int(n) for n in found[-1]) if found else None


def read_preview(code, text):
    """The items a preview lists. Raises ProgramError unless its own total
    accounts for them: a list that can't be read must never look like "no
    deletions"."""
    if EMPTIED in text:
        raise ProgramError("one side is empty, or a whole folder in it is. Nothing was changed")
    if code >= FATAL or code < 0:
        raise ProgramError(reason(text))
    found, total = items(text), totals(text)
    if total is None:
        if code == 0 and not found:       # a preview with anything to do always exits 1
            return []
        raise ProgramError("Unison's list of changes couldn't be read")
    # A file name with a line break can add a line, never hide one.
    if total[0] or len(found) < total[1]:
        raise ProgramError("Unison's list of changes doesn't add up")
    return found


def reason(text):
    """Why Unison stopped, in words, without the output (it may name files)."""
    said = re.search(r"^site-sync: (.+)$", text, re.M)       # serve.py's own words
    if said:
        return f"the other UNAS said: {said.group(1).strip()[:200]}"
    low = text.lower()
    for sign, why in (("host key verification failed", "the other UNAS's host key isn't the one trusted"),
                      ("permission denied", "the other UNAS refused the key, or a folder can't be read"),
                      ("connection refused", "the other UNAS refused the connection"),
                      ("timed out", "the other UNAS didn't answer"),
                      ("no route to host", "the other UNAS can't be reached"),
                      ("could not resolve", "the other UNAS's name can't be found"),
                      ("lost connection", "the connection to the other UNAS dropped"),
                      ("no space left", "a volume is full"),
                      ("read-only file system", "a folder can't be written")):
        if sign in low:
            return why
    return "Unison stopped with an error"


# --------------------------------------------------------------------------- what the items mean

Plan = namedtuple("Plan", "new_here new_there replaced deleted clashes kept errors")


def plan(rule, found, count=lambda side, paths: [1] * len(paths)):
    """What a real sync would do with a preview's items.

    new_here, new_there   paths that would be added on each side
    replaced, deleted     files on either side whose content would be lost.
                          A deleted folder counts every file in it: count(side,
                          paths) says how many each path holds on `side`.
    clashes               changed on both sides: both versions are kept
    kept                  changes on the side that may only add, left as they are
    errors                paths Unison couldn't read
    """
    n = dict.fromkeys(Plan._fields, 0)
    gone = {"here": [], "there": []}
    home = {"home-here": "here", "home-there": "there"}.get(rule)
    for i in found:
        if i.error:
            n["errors"] += 1
        elif i.here and i.there:
            n["clashes"] += 1
        else:
            side, what = ("here", i.here) if i.here else ("there", i.there)
            other = "there" if side == "here" else "here"
            if what in NEW:
                n[f"new_{other}"] += 1
            elif home and side != home:
                n["kept"] += 1
            elif what in DELETED:
                gone[other].append(i.path)
            elif what not in DETAILS:       # an unknown word counts as a replacement
                n["replaced"] += 1
    for side, paths in gone.items():
        if paths:
            n["deleted"] += sum(count(side, paths))
    return Plan(**n)


def count_files(folder, paths):
    """How many files each path under folder holds; a file is 1, and so is an
    empty or missing one."""
    out = []
    for path in paths:
        full = os.path.join(folder, path)
        total = 1
        if os.path.isdir(full) and not os.path.islink(full):
            total = max(1, sum(len(files) for _, _, files in os.walk(full)))
        out.append(total)
    return out
