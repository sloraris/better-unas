"""Bad areas of a drive: where reads failed, and what a short test of just
that area found. health-monitor and smart-scheduler tell each other through
one file each, like the busy registry (busy.py):

    health-monitor/areas.json
        {"tool", "updated", "drives": {serial: {"sectors": [...],
         "wanted": [{"id", "at", "sectors"}]}}}
        the failed sectors of each drive with a verdict, and the tests it wants

    smart-scheduler/areas.json
        {"tool", "updated", "results": [{"id", "serial", "at", "result",
         "sector", "replaced", "what"}]}
        result: "passed", "failed", "stopped" or "unavailable" (it couldn't
        run). sector: where it failed, or None. replaced: how many sectors the
        drive swapped for spares since the test started, or None.

Sectors are the kernel's: 512 bytes, whatever the drive's own size is.
Standard library only.
"""

import datetime as dt
import json
import os

from core.lib import util

FILE = "areas.json"
STALE = dt.timedelta(days=2)


def publish(base, name, data, now, dry=False):
    if dry:
        return
    util.write_atomic(os.path.join(base, FILE),
                      json.dumps(dict(data, tool=name, updated=now.isoformat()), indent=1) + "\n", tag=name)


def _load(home, tool):
    try:
        with open(os.path.join(home, tool, FILE)) as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _sectors(x):
    return [s for s in x or () if isinstance(s, int) and not isinstance(s, bool) and s >= 0]


def read_wanted(home, now):
    """{serial: {"sectors", "wanted"}} from health-monitor, or {} when it isn't
    there or has stopped running."""
    data = _load(home, "health-monitor")
    updated = util.parse_time(data.get("updated"))
    if updated is None or now - updated > STALE:
        return {}
    out = {}
    try:
        for serial, d in (data.get("drives") or {}).items():
            out[serial] = {"sectors": _sectors(d.get("sectors")), "wanted": [
                {"id": str(w["id"]), "at": util.parse_time(w["at"]), "sectors": _sectors(w["sectors"])}
                for w in d.get("wanted") or () if util.parse_time(w.get("at")) and _sectors(w.get("sectors"))]}
    except (AttributeError, KeyError, TypeError):
        return {}
    return out


def read_results(home):
    """smart-scheduler's results, oldest first."""
    results = _load(home, "smart-scheduler").get("results")
    return [r for r in results if isinstance(r, dict) and r.get("id") and r.get("serial") and util.parse_time(r.get("at"))
            ] if isinstance(results, list) else []
