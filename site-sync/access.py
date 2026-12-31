"""The one line site-sync keeps in root's authorized_keys, on the UNAS that
answers. It lets the other UNAS's key run `site_sync.py serve` (serve.py) and
nothing else.

SERVE_KEY in the settings decides it: with a key there the line is kept as it
should be, and without one it's taken out. Every other line in the file is
left exactly as it is. Nothing here runs a command.
"""

import os
import re

FILE = "/root/.ssh/authorized_keys"
KEY = re.compile(r"ssh-ed25519 [A-Za-z0-9+/]{68}")


def key_part(text):
    """The key itself, without the comment after it, or ""."""
    m = KEY.match(text)
    return m.group(0) if m else ""


def start(base):
    """How site-sync's own line begins, whichever key it's for."""
    return f'command="/usr/bin/python3 {base}/site_sync.py serve"'


def line(base, key):
    return f"{start(base)},restrict {key} site-sync"


def _mine(row, base):
    return row.lstrip().startswith(start(base).encode())


def ours(text, base):
    """site-sync's own lines in the file, for any key."""
    return [x.strip().decode("utf-8", "replace") for x in text.splitlines() if _mine(x, base)]


def loose(text, base, key):
    """Is the key on another line too, without the limits? sshd goes by the
    first line that has it."""
    return any(key.encode() in x and not _mine(x, base) and not x.lstrip().startswith(b"#")
               for x in text.splitlines())


def fixed(text, base, key):
    """The file's text as it should be: one line for `key`, or none without a key."""
    if ours(text, base) == ([line(base, key)] if key else []):
        return text
    rest = b"".join(x for x in text.splitlines(True) if not _mine(x, base))
    if not key:
        return rest
    return rest + (b"\n" if rest and not rest.endswith(b"\n") else b"") + line(base, key).encode() + b"\n"


def read(path):
    """The file's bytes; a missing file is empty. Any other trouble raises, so
    a file that can't be read is never taken for an empty one."""
    try:
        with open(path, "rb") as f:
            return f.read()
    except FileNotFoundError:
        return b""


def write(path, text):
    """Put the file in place whole, with the mode and owner it had."""
    path = os.path.realpath(path)
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    try:
        st = os.stat(path)
        mode, uid, gid = st.st_mode & 0o7777, st.st_uid, st.st_gid
    except FileNotFoundError:
        mode, uid, gid = 0o600, os.geteuid(), os.getegid()
    tmp = f"{path}.tmp-site-sync"
    try:
        with open(tmp, "wb") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.chown(tmp, uid, gid)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)
