"""Short tests of part of a drive, with smartctl's selective self-test.

UniFi Drive can't start these, so they go to the drive directly. The drive
reads the given areas itself and stops at a sector it can't read. Nothing is
written: a bad sector is only repaired when the array rewrites it.

Sectors here are the kernel's (512 bytes); smartctl gets the drive's own.
Standard library only.
"""

import os
import re

from core.lib import util

GIB = 2 * 1024 * 1024              # in sectors
MARGIN = GIB                       # tested either side of a failed sector
OVERLAP = GIB // 2                 # how far a test reaches into the area scrubs read
MAX_SPANS = 5                      # the most a drive's selective test takes
MINUTES = 10                       # room to leave for one when planning


def facts(dev, sys_block="/sys/block"):
    """{"size", "block" (sectors per logical block), "parts": [(start, end, array or None)]}
    of a drive, or None if its size can't be read."""
    name = os.path.basename(dev)
    root = os.path.join(sys_block, name)

    def num(*path):
        v = util.read_file(os.path.join(root, *path)) or ""
        return int(v) if v.isdigit() else None
    size = num("size")
    if not size:
        return None
    parts = []
    for p in sorted(n for n in os.listdir(root) if re.fullmatch(name + r"p?\d+", n)):
        start, length = num(p, "start"), num(p, "size")
        try:
            arrays = [h for h in os.listdir(os.path.join(root, p, "holders")) if re.fullmatch(r"md\d+", h)]
        except OSError:
            arrays = []
        if start is not None and length:
            parts.append((start, start + length - 1, arrays[0] if arrays else None))
    return {"size": size, "block": (num("queue", "logical_block_size") or 512) // 512, "parts": parts}


def arrays_busy(sys_block="/sys/block"):
    """The name of an array being checked or rebuilt (swap included), or None."""
    try:
        names = sorted(n for n in os.listdir(sys_block) if re.fullmatch(r"md\d+", n))
    except OSError:
        return None
    return next((n for n in names if (util.read_file(os.path.join(sys_block, n, "md", "sync_action")) or "idle")
                 not in ("idle", "frozen")), None)


def _tidy(spans, size):
    """Sorted (first, last) spans inside the drive, overlapping ones joined and
    the closest joined until at most MAX_SPANS are left."""
    out = []
    for a, b in sorted((max(0, a), min(size - 1, b)) for a, b in spans):
        if a > b:
            continue
        if out and a <= out[-1][1] + 1:
            out[-1] = (out[-1][0], max(out[-1][1], b))
        else:
            out.append((a, b))
    while len(out) > MAX_SPANS:
        i = min(range(len(out) - 1), key=lambda i: out[i + 1][0] - out[i][1])
        out[i:i + 2] = [(out[i][0], out[i + 1][1])]
    return out


def around(sectors, size):
    """The areas around failed sectors."""
    return _tidy([(s - MARGIN, s + MARGIN) for s in sectors if s < size], size)


def outside_scrubs(parts, data_arrays, size):
    """Everything UniFi's scrubs don't read: all but the data arrays'
    partitions, with some overlap. [] when the drive is in no data array."""
    covered = sorted((a, b) for a, b, array in parts if array in data_arrays)
    if not covered:
        return []
    spans, at = [], 0
    for a, b in covered:
        spans.append((at, a - 1 + OVERLAP))
        at = b + 1
    spans.append((at - OVERLAP, size - 1))
    return _tidy(spans, size)


def start(sh, dev, spans, block=1):
    """Start the test. None if the drive took it, else why not. smartctl
    refuses when another test is running, and leaves that one alone."""
    args = []
    for a, b in spans:
        args += ["-t", f"select,{a // block}-{b // block}"]
    rc, out = sh("smartctl", *args, "-t", "afterselect,off", dev, timeout=30)
    # The exit code's low bits are command failures; the others describe the drive.
    if rc & 7 or "Can't start" in out:
        lines = [ln.strip() for ln in out.splitlines() if ln.strip()]
        return (lines[-1] if lines else f"smartctl returned {rc}")[:200]
    return None
