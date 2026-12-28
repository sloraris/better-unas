"""The other end: what a UNAS does when the one that starts the syncs calls.

The key site-sync makes can do nothing on this UNAS but ask for one of the
requests below. Its line in authorized_keys (access.py) ties it to
`site_sync.py serve`, and sshd passes what the caller wanted in
SSH_ORIGINAL_COMMAND, which is compared with three fixed strings and never run.

    site-sync-probe   which folders are allowed and there, and the versions
    site-sync-count   how many files some paths in an allowed folder hold
    site-sync-serve   the other half of a sync

The sync itself runs in a jail: a private view of the system (`unshare`,
`mount --bind`, chroot) that holds Unison, its records and the folders in
SERVE_FOLDERS, and nothing else. The shipped program needs no library, so
nothing else has to be in there. A folder that isn't in the setting doesn't
exist for the caller, not even to read.
"""

import fcntl
import json
import os
import subprocess
import sys

import program

PROBE, COUNT = "site-sync-probe", "site-sync-count"
SERVE = f"{program.SERVE_WORD} -server __new-rpc-mode"      # what Unison 2.53 sends
JAIL_PROGRAM = "/unison"
JAIL_DATA = "/data"
MAX_REQUEST = 32 * 1024 * 1024


class Refused(Exception):
    pass


def folder_state(folder, allowed):
    if folder not in allowed:
        return "not allowed"
    return "ok" if os.path.isdir(folder) else "missing"


def owner(folder):
    """The numbers of a folder's owner and group, as "1000:1000"."""
    st = os.stat(folder)
    return f"{st.st_uid}:{st.st_gid}"


def probe(ask, allowed, info):
    states = {f: folder_state(f, allowed) for f in ask.get("folders") or []}
    return dict(info, folders=states, owners={f: owner(f) for f, s in states.items() if s == "ok"})


def count(ask, allowed):
    """Files under each path. Nothing outside the folder is looked at: a path
    is refused if it climbs out, and links aren't followed."""
    folder, paths = ask.get("folder"), ask.get("paths") or []
    if folder_state(folder, allowed) != "ok":
        raise Refused(f"{folder}: {folder_state(folder, allowed)}")
    top = os.path.realpath(folder)
    for p in paths:
        real = os.path.realpath(os.path.join(top, os.path.dirname(p)))
        if p.startswith("/") or ".." in p.split("/") or not (real == top or real.startswith(top + "/")):
            raise Refused("a path outside the folder")
    return {"files": program.count_files(top, paths)}


def request(command, allowed, info, data, stdin, stdout):
    """Answer one call. Returns an exit code; a sync never returns."""
    if command == SERVE:
        start_jail(allowed, data)
    if command not in (PROBE, COUNT):
        raise Refused("this key only does site-sync's own requests")
    ask = json.loads(stdin.read(MAX_REQUEST) or "{}")
    answer = probe(ask, allowed, info) if command == PROBE else count(ask, allowed)
    stdout.write(json.dumps(answer) + "\n")
    return 0


# --------------------------------------------------------------------------- the jail

def start_jail(allowed, data):
    """Replace this process with the server half of a sync, inside the jail."""
    folders = [f for f in allowed if os.path.isdir(f)]
    if not folders:
        raise Refused("no folder in SERVE_FOLDERS exists")
    # One sync at a time. The lock is inherited and held until Unison ends.
    lock = os.open(os.path.join(data, "serve.lock"), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise Refused("another sync is still going") from None
    os.set_inheritable(lock, True)
    os.execvp("unshare", ["unshare", "--mount", "--propagation", "private", "--",
                          sys.executable, os.path.abspath(__file__), data] + folders)


def _mount(*args):
    p = subprocess.run(("mount",) + args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                       stderr=subprocess.PIPE)
    if p.returncode:
        raise SystemExit(f"site-sync: couldn't build the jail: {p.stderr.decode('utf-8', 'replace').strip()}")


def jail(data, folders):
    """In a private mount namespace: build the jail, enter it, become Unison.
    The jail's top is made read-only once it's built, so a folder that isn't
    there can't be created and mistaken for an empty share."""
    root = os.path.join(data, "jail")
    os.makedirs(root, mode=0o700, exist_ok=True)
    _mount("-t", "tmpfs", "-o", "size=1m,mode=0755", "site-sync", root)
    with open(root + JAIL_PROGRAM, "w"):
        pass
    _mount("--bind", program.PROGRAM, root + JAIL_PROGRAM)
    for src, dest in [(os.path.join(data, "archive"), JAIL_DATA)] + [(f, f) for f in folders]:
        os.makedirs(root + dest, exist_ok=True)
        _mount("--rbind", src, root + dest)
    _mount("-o", "remount,bind,ro", root + JAIL_PROGRAM)
    _mount("-o", "remount,ro", root)
    os.chroot(root)
    os.chdir("/")
    os.execve(JAIL_PROGRAM, [JAIL_PROGRAM] + SERVE.split()[1:], program.environment(JAIL_DATA, "other"))


if __name__ == "__main__":
    jail(sys.argv[1], sys.argv[2:])
