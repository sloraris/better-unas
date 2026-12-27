"""site-sync's folder pairs: reading them from the settings, checking them,
and when each one is due. Nothing here touches a file or the network.

A pair is one folder on this UNAS and the same folder on the other one, with
one rule:

    two-way     changes on either side go to the other
    home-here   this UNAS has the original; the other side may only add files
    home-there  the other UNAS has the original; this side may only add files
"""

import datetime as dt
import os
import re
from collections import namedtuple

RULES = (("two-way", "TWO_WAY"), ("home-here", "HOME_HERE"), ("home-there", "HOME_THERE"))
RETRY = dt.timedelta(hours=1)          # a pair that failed is tried again after this
EARLY = dt.timedelta(minutes=5)        # timers wander: this close to due counts as due

# rule: one of RULES; here, there: the folder's full path on each UNAS
Pair = namedtuple("Pair", "rule here there")


def key(pair):
    """What state.json files a pair under."""
    return f"{pair.here}={pair.there}"


def label(path):
    """A folder as people know it: "Movies/4K", not
    "/volume/<id>/.srv/.unifi-drive/Movies/.data/4K"."""
    parts = [p for p in path.split("/") if p]
    if ".unifi-drive" in parts:
        parts = [p for p in parts[parts.index(".unifi-drive") + 1:] if p != ".data"]
        return "/".join(parts) or path
    return path


def split(text):
    """"/a, /b=/c" -> [("/a", "/a"), ("/b", "/c")], without trailing slashes."""
    out = []
    for item in text.split(","):
        here, eq, there = (x.strip() for x in item.partition("="))
        if here:
            out.append((_clean(here), _clean(there if eq else here)))
    return out


def _clean(path):
    return os.path.normpath(path) if path else path


def pairs(cfg):
    """Every pair in the settings, in the order they run: two-way first."""
    return [Pair(rule, here, there) for rule, k in RULES for here, there in split(cfg[k])]


def overlap(a, b):
    """Is one folder the other, or inside it?"""
    return a == b or a.startswith(b.rstrip("/") + "/") or b.startswith(a.rstrip("/") + "/")


def bad_path(path):
    """Why a path can't be synced, or None. The top of the system and the
    suite's own folder would never be meant."""
    if not path.startswith("/"):
        return "must be a full path starting with /"
    if len([p for p in path.split("/") if p]) < 2:
        return "is too close to the top of the system"
    if overlap(path, "/persistent/better-unas"):
        return "holds better-unas itself"
    return None


def problems(found):
    """What is wrong with the pairs: [message]. Any problem stops every pair,
    since a folder under two rules has no right answer."""
    out = []
    for p in found:
        for path in dict.fromkeys((p.here, p.there)):
            why = bad_path(path)
            if why:
                out.append(f"{path or 'a folder'} {why}")
    for i, a in enumerate(found):
        for b in found[i + 1:]:
            if overlap(a.here, b.here) or overlap(a.there, b.there):
                out.append(f"{label(a.here)} and {label(b.here)} overlap; give each folder one rule")
    return list(dict.fromkeys(out))


def serve_problems(folders):
    return [f"{f} {bad_path(f)}" for f in folders if bad_path(f)]


# --------------------------------------------------------------------------- when

def window(win, t):
    """The (start, end) of the time window t is in, or None."""
    a, b = win
    for day in (t.date(), t.date() - dt.timedelta(days=1)):
        start = dt.datetime.combine(day, a, t.tzinfo)
        end = dt.datetime.combine(day + dt.timedelta(days=1 if b <= a else 0), b, t.tzinfo)
        if start <= t < end:
            return start, end
    return None


def due(pair, rec, cfg, t, parse_time):
    """Should this pair be synced now? rec is its record in state.json."""
    retry = parse_time(rec.get("retry"))
    if retry and t < retry - EARLY:
        return False
    checked = parse_time(rec.get("checked"))
    if checked is None or rec.get("mode") != cfg["MODE"]:
        return pair.rule == "two-way" or window(cfg["HOME_WINDOW"], t) is not None
    if pair.rule == "two-way":
        return t - checked >= dt.timedelta(hours=cfg["TWO_WAY_EVERY"]) - EARLY
    now = window(cfg["HOME_WINDOW"], t)
    return now is not None and checked < now[0]


def safe_name(text):
    """A pair's key as a file name."""
    return re.sub(r"[^A-Za-z0-9._-]+", "_", text).strip("_.")[-120:]
