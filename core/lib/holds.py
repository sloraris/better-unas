"""Snoozed days and maintenance windows: whole days when routine and
scheduled jobs leave the disks alone, set by hand from the Calendar or the
`better-unas snooze` and `maintenance` commands.

    holds.json (in the suite folder, beside the tools)
      {"holds": [{"id", "first": "YYYY-MM-DD", "last": "YYYY-MM-DD",
                  "kind": "snooze" | "maintenance", "note", "created"}]}

A hold covers its days from local midnight to midnight, `last` included.
The busy registry (core/lib/busy.py) hands every hold to every tool as a
`scheduled`-tier window of kind "snoozed", so:

- routine and scheduled jobs (a due SMART test, a calendar scrub) stay clear
  of it, and one already running gives way when the day starts;
- urgent and manual jobs, and UniFi's own, still run.

Unlike a tool's busy.json, holds never go stale: they stay until their last
day ends or someone removes them. Days that have ended are dropped on the
next save.

Standard library only.
"""

import datetime as dt
import json
import os
import uuid

from core.lib import util

FILE = "holds.json"
KINDS = ("snooze", "maintenance")
TIER = "scheduled"          # what a hold blocks: this tier and below (busy.TIERS)
BUSY_KIND = "snoozed"       # its kind in the busy registry and on the Calendar
DAY = dt.timedelta(days=1)


def path(home):
    return os.path.join(home, FILE)


def _parse(h):
    try:
        first, last = dt.date.fromisoformat(h["first"]), dt.date.fromisoformat(h["last"])
    except (KeyError, TypeError, ValueError):
        return None
    if last < first or h.get("kind") not in KINDS:
        return None
    return {"id": str(h.get("id") or ""), "first": first, "last": last, "kind": h["kind"],
            "note": str(h.get("note") or ""), "created": str(h.get("created") or "")}


def load(home):
    """Every readable hold, by first day. A missing or broken file is []."""
    if not home:
        return []
    try:
        with open(path(home)) as f:
            data = json.load(f)
        raw = data.get("holds") or []
    except (OSError, ValueError, AttributeError):
        return []
    out = [h for h in (_parse(x) for x in raw if isinstance(x, dict)) if h]
    return sorted(out, key=lambda h: (h["first"], h["last"]))


def save(home, holds, today, dry=False):
    """Write holds, dropping those whose last day is before today."""
    keep = [h for h in holds if h["last"] >= today]
    if dry:
        return keep
    rows = [{"id": h["id"], "first": h["first"].isoformat(), "last": h["last"].isoformat(), "kind": h["kind"],
             "note": h["note"], "created": h["created"]} for h in keep]
    util.write_atomic(path(home), json.dumps({"holds": rows}, indent=1) + "\n", 0o644, "better-unas")
    return keep


def add(home, first, last, kind, now, note="", dry=False):
    """Add a hold. Raises ValueError for a day in the past or last < first."""
    today = now.date()
    if kind not in KINDS:
        raise ValueError(f"kind must be one of {', '.join(KINDS)}")
    if first < today:
        raise ValueError(f"{first:%a %d %b %Y} has already passed")
    if last < first:
        raise ValueError(f"the last day ({last:%d %b}) is before the first ({first:%d %b})")
    h = {"id": uuid.uuid4().hex[:12], "first": first, "last": last, "kind": kind, "note": note.strip(),
         "created": now.isoformat()}
    save(home, load(home) + [h], today, dry)
    return h


def remove(home, hold_id, today, dry=False):
    """Remove one hold by id. Returns it, or None if there's no such hold."""
    holds = load(home)
    gone = next((h for h in holds if h["id"] == hold_id), None)
    if gone:
        save(home, [h for h in holds if h["id"] != hold_id], today, dry)
    return gone


def covering(holds, day):
    """The holds that include `day`."""
    return [h for h in holds if h["first"] <= day <= h["last"]]


def days_of(h):
    d = h["first"]
    while d <= h["last"]:
        yield d
        d += DAY


def span_text(h):
    """'Tue 08 Dec' or '08 Dec to 12 Dec'."""
    if h["first"] == h["last"]:
        return f"{h['first']:%a %d %b}"
    return f"{h['first']:%d %b} to {h['last']:%d %b}"


def label(h):
    """How reasons name it: "snoozed day Tue 08 Dec", "maintenance window
    08 Dec to 12 Dec (copying media back)"."""
    what = "snoozed day" if h["kind"] == "snooze" and h["first"] == h["last"] else \
        "snoozed days" if h["kind"] == "snooze" else "maintenance window"
    return f"{what} {span_text(h)}" + (f" ({h['note']})" if h["note"] else "")


def bounds(h):
    """(start, end) as local, zone-aware times: midnight on the first day to
    midnight after the last."""
    start = dt.datetime.combine(h["first"], dt.time()).astimezone()
    end = dt.datetime.combine(h["last"] + DAY, dt.time()).astimezone()
    return start, end


def windows(home, now):
    """The holds that haven't ended, as busy-registry entries:
    [(start, end, label, kind, tier)]."""
    out = []
    for h in load(home):
        start, end = bounds(h)
        if end > now:
            out.append((start, end, label(h), BUSY_KIND, TIER))
    return out


def parse_day(text, base, today=None):
    """'2026-12-12', '+3' or '3' (days after base), 'today' or 'tomorrow'
    (from today, which defaults to base) -> a date. Raises ValueError."""
    t = text.strip().lower()
    today = today or base
    if t == "today":
        return today
    if t == "tomorrow":
        return today + DAY
    n = t[1:] if t.startswith("+") else t
    if n.isdigit() and len(n) <= 4:
        return base + int(n) * DAY
    try:
        return dt.date.fromisoformat(t)
    except ValueError:
        raise ValueError(f"not a date: {text.strip()!r} (want YYYY-MM-DD or +days)")
