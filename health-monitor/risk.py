"""Drive risk: is a drive at risk or not, and why (docs/drive-risk-design.md).
Pure, no I/O, like monitor.py, which calls it once per sample:

    actions = update(cfg, state, readings, changes, scrubs, t)

changes is {serial: {id: (old, new)}} for the watched SMART counters that
moved, scrubs is [(array, sync_action, mismatches)] for the md scrubs that just
finished. On top of monitor.py's, the readings used here are all optional:

    readings["smart"][serial]   "passed" (SMART's overall result), "errors"
                                (the drive's error count), "error_kinds" (the
                                newest errors' descriptions), "tests" (newest
                                first: {"long", "result", "hours", "lba"}),
                                "progress" ({"left", "minutes"} or None),
                                "long_minutes" (the drive's own estimate),
                                "hours", "temp"
    readings["md"][name]        "members" {serial: md's state}, "disks"
    readings["kernel"]          [{"serial", "sector", "op"}]: new failed requests
    readings["layout"]          {serial: [{"start", "size", "array"}]}
    readings["unifi"]           {serial: [reasons]} for every drive in a bay
                                (empty when fine), or None if unreadable
    readings["io"], ["boot"]    {serial: sectors moved since boot}, the boot's id
    readings["jobs"]            [{"label", "kind", "drive", "start", "end"}]: the
                                busy registry's windows
    readings["area_tests"]      [{"id", "serial", "at", "result", "sector",
                                "replaced", "what"}]: short tests of part of a
                                drive that smart-scheduler ran (core/lib/areas.py)
    readings["area_testing"]    True if smart-scheduler runs the ones asked for
    readings["scheduler"]       True if smart-scheduler is installed and on

Actions are monitor.py's, plus ("info", message) and ("log", serial, entry)
for the drive's timeline.

State it keeps, in state["drives"][serial]:

    "drive", "errors", "tests", "unifi", "sectors"   what was last seen
    "progress"   {"left", "since", "warned"}: a running long test
    "idle"       when no self-test was last seen running
    "cleared"    when the last incident ended
    "incident"   the open one, or None:
        "opened", "last"      first and newest sign of damage
        "first", "now"        {id: count} before the incident and now
        "grown"               {id: sum of its rises}
        "sectors"             failed sectors in the kernel log, in 4 KiB units
        "tested", "clean"     first long test to finish, last one to pass
        "areas_asked"         short tests asked for around failed sectors:
                              {"id", "at", "sectors", "retest", "result"}
        "failed"              long tests in a row that found an error
        "verdict", "msg"      what was last sent

Standard library only.
"""

import datetime as dt
import re

WATCH, AT_RISK, PREFAIL = "Watch", "At risk", "Pre-fail"
VERDICTS = (WATCH, AT_RISK, PREFAIL)                 # lowest first
LEVEL = {WATCH: "warning", AT_RISK: "error", PREFAIL: "error"}

BAD_SECTORS = ("197", "198", "5")       # counters of bad sectors, as shown first
READ_ERRORS, CONNECTION = "187", "199"
REPEAT_WITHIN = dt.timedelta(days=90)   # new damage this soon after clearing: At risk
GONE_AFTER = dt.timedelta(hours=1)      # out of its bay this long: the drive has left
STALL = dt.timedelta(hours=3)
TOO_SHORT = 0.5          # a pass in under this much of the drive's estimate didn't read it all
SOON = dt.timedelta(days=2)             # a planned long test this near is worth naming
BUSY_MBPS = 5
KEEP_SECTORS = 500
# A drive logs refused commands and link errors too. These are the ones that
# mean it couldn't read or find a sector.
MEDIA_ERROR = re.compile(r"\b(UNC|IDNF|AMNF)\b")
LINK_ERROR = re.compile(r"\bICRC\b")
SPARE = {"raid6": 2, "raid5": 1, "raid4": 1, "raid10": 1, "raid0": 0, "linear": 0}


def _parse(s):
    try:
        return dt.datetime.fromisoformat(s)
    except (TypeError, ValueError):
        return None


def name_of(serial, drive):
    return f"Drive {drive}" if drive is not None else serial


def count(n, one, many=None):
    return f"{n:,} {one if n == 1 else many or one + 's'}"


def day(t):
    return f"{t.day} {t:%b}"


def bad_sectors(inc):
    """How many bad sectors an incident has found. The counters and the kernel
    log describe the same sectors, so the largest counts, not the sum."""
    return max([len(inc["sectors"])] + [inc["grown"].get(k, 0) for k in BAD_SECTORS])


def open_incidents(state):
    """{serial: drive record} for every drive with a verdict."""
    return {s: d for s, d in (state.get("drives") or {}).items() if d.get("incident")}


# ------------------------------------------------------------------ the sample

def update(cfg, state, readings, changes, scrubs, t):
    smart = readings.get("smart") or {}
    drives = state.setdefault("drives", {})
    excluded = set(cfg["EXCLUDE_SERIALS"])
    out = []
    _adopt_old_alerts(state, smart, t)
    for serial in sorted(excluded & set(drives)):
        if drives[serial].get("incident"):
            out.append(("clear", f"drive:{serial}",
                        f"{name_of(serial, drives[serial].get('drive'))}: no longer watched"))
        del drives[serial]

    dropped = _dropped(state, readings.get("md"))
    rates = _rates(state, readings, t)
    kernel = {}
    for e in readings.get("kernel") or []:
        kernel.setdefault(e["serial"], []).append(e)

    signs = {}
    for serial in sorted((set(smart) | dropped) - excluded):
        signs[serial] = _signs(cfg, state, readings, serial, changes.get(serial) or {},
                               kernel.get(serial) or [], serial in dropped, out, t)
    troubled = [s for s in signs if signs[s]["damage"]]
    for serial, found in signs.items():
        others = sorted((name_of(s, drives[s].get("drive")) for s in troubled if s != serial))
        seen = Seen(cfg, state, readings, serial, rates.get(serial), others, t)
        seen.scrubbed = {array for array, _, _ in scrubs}
        _log_area_tests(seen, out)
        _judge(seen, found, out)
        _stall(seen, out)
    for array, action, mismatches in scrubs:
        for serial in ((readings.get("md") or {}).get(array) or {}).get("members") or {}:
            _log(out, serial, t, "scrub", f"Array check on {array} finished, {count(mismatches, 'mismatch', 'mismatches')}")
    _departed(state, readings, smart, dropped, out, t)
    return out


class Seen:
    """One drive in one sample: what the messages are written from."""

    def __init__(self, cfg, state, readings, serial, rate, others, t):
        self.cfg, self.state, self.readings, self.serial = cfg, state, readings, serial
        self.rate, self.others, self.t = rate, others, t
        self.r = (readings.get("smart") or {}).get(serial) or {}
        self.ds = state["drives"][serial]
        self.name = name_of(serial, self.ds.get("drive"))


def _log(out, serial, t, kind, text, context=None):
    entry = {"at": t.isoformat(timespec="seconds"), "kind": kind, "text": text}
    if context:
        entry["context"] = context
    out.append(("log", serial, entry))


# ------------------------------------------------------------------ signs

def _signs(cfg, state, readings, serial, changed, kernel, dropped, out, t):
    """What is new about one drive since the last sample. Updates what was
    last seen; the incident itself is _judge's."""
    r = (readings.get("smart") or {}).get(serial) or {}
    ds = state["drives"].setdefault(serial, {"incident": None, "sectors": []})
    if r.get("drive") is not None or "drive" not in ds:
        ds["drive"] = r.get("drive")
    found = {"rises": {}, "sectors": [], "errors": 0, "link": False, "tests": [], "dropped": False,
             "failing": r.get("passed") is False, "unifi": None, "reasons": [], "damage": False}

    for k, (old, new) in sorted(changed.items(), key=lambda p: int(p[0])):
        if new > old:
            found["rises"][k] = (old, new)
        else:
            _log(out, serial, t, "fell", f"S{k} fell {old}->{new}")

    seen, reread = set(ds["sectors"]), False
    for e in kernel:
        unit = e["sector"] // 8           # 512-byte sectors, eight to a physical one
        if unit in seen:
            _log(out, serial, t, "read", f"Failed {e.get('op', 'request').lower()} of sector {e['sector']}, "
                                         "already known to be bad")
            reread = True
            continue
        seen.add(unit)
        ds["sectors"].append(unit)
        # Failures from before the first sample are noted, not new.
        if not e.get("old"):
            found["sectors"].append(e)
    del ds["sectors"][:-KEEP_SECTORS]

    if r.get("errors") is not None:
        was = ds.get("errors")
        if was is not None and r["errors"] > was:
            n = r["errors"] - was
            kinds = (r.get("error_kinds") or [])[:n]
            if reread and not found["sectors"]:
                _log(out, serial, t, "errors", f"The drive logged {count(n, 'error')} for sectors already known")
            elif not kinds or any(MEDIA_ERROR.search(k) for k in kinds):
                found["errors"] = n
            elif any(LINK_ERROR.search(k) for k in kinds):
                found["errors"], found["link"] = n, True
            else:
                _log(out, serial, t, "errors", f"The drive logged {count(n, 'refused command')}")
        ds["errors"] = r["errors"]

    if r.get("tests") is not None:
        keys = [f"{x['hours']}:{x['result']}" for x in r["tests"] if x["long"]]
        tests = dict(zip(keys, (x for x in r["tests"] if x["long"])))
        was = ds.get("tests")
        if was is not None:
            found["tests"] = [tests[k] for k in reversed(list(tests)) if k not in was]
        elif ds["incident"] and r.get("hours") is not None:
            # An incident taken over from an older version: a test may have
            # finished since it opened. Running hours give the time.
            opened = _parse(ds["incident"]["last"])
            found["tests"] = [x for x in reversed(list(tests.values()))
                              if t - dt.timedelta(hours=r["hours"] - x["hours"]) > opened + dt.timedelta(hours=1)]
        ds["tests"] = keys
        found["tests"] = [dict(x, result="short") if _too_short(x, r, ds, t) else x for x in found["tests"]]
    if "progress" in r and r["progress"] is None:
        ds["idle"] = t.isoformat()

    unifi = readings.get("unifi")
    if unifi is not None and serial in unifi:
        reasons = unifi[serial]
        was = ds.get("unifi")
        if was is not None and bool(reasons) != was:
            found["unifi"] = bool(reasons)
        elif was is None and ds["incident"] and reasons:
            found["unifi"] = True
        found["reasons"] = reasons
        ds["unifi"] = bool(reasons)

    inc = ds["incident"]
    if inc and inc.get("dropped") and not dropped and readings.get("md") is not None:
        inc["dropped"] = False           # back in its array; the verdict stays
        _log(out, serial, t, "array", "The array is using the drive again")
    found["dropped"] = dropped and not (inc and inc.get("dropped"))
    found["damage"] = bool(found["rises"] or found["sectors"] or (found["errors"] and not (inc and not found["link"]))
                           or found["dropped"] or any(x["result"] == "failed" for x in found["tests"]))
    return found


def _dropped(state, md):
    """Serials a data array has lost: md marks the drive faulty, or the array
    is degraded and a drive that was in it no longer is."""
    if md is None:
        return set()
    was = state.setdefault("members", {})
    out = set()
    for array, r in md.items():
        if not r.get("data") or r.get("members") is None:
            continue
        working = {s for s, st in r["members"].items() if "faulty" not in st}
        out |= set(r["members"]) - working
        if r.get("degraded", 0) > 0:
            out |= set(was.get(array) or ()) - working
            was[array] = sorted(set(was.get(array) or ()) | working)
        else:
            was[array] = sorted(working)
    return out


def _rates(state, readings, t):
    """{serial: MB/s since the last sample}, when there is one to compare with."""
    io = readings.get("io")
    if io is None:
        return {}
    last, now = state.get("io") or {}, {"at": t.isoformat(), "boot": readings.get("boot"), "sectors": io}
    state["io"] = now
    at = _parse(last.get("at"))
    if at is None or last.get("boot") != now["boot"] or t <= at:
        return {}
    secs = (t - at).total_seconds()
    was = last.get("sectors") or {}
    return {s: (n - was[s]) * 512 / 1e6 / secs for s, n in io.items() if s in was and n >= was[s]}


# ------------------------------------------------------------------ the verdict

def _too_short(x, r, ds, t):
    """Whether a long test passed too soon to have read the whole drive. Its
    start isn't logged, but it came after the test before it ended and after
    the last sample with none running. Unknown counts as long enough."""
    if x["result"] != "passed" or not r.get("long_minutes"):
        return False
    most = []
    if ds.get("idle"):
        most.append((t - _parse(ds["idle"])).total_seconds() / 60)
    at = next((i for i, y in enumerate(r["tests"]) if y is x), None)
    if at is not None and at + 1 < len(r["tests"]):
        hours = x["hours"] - r["tests"][at + 1]["hours"]
        if hours >= 0:                     # whole running hours, so up to one more
            most.append((hours + 1) * 60)
    return bool(most) and min(most) < TOO_SHORT * r["long_minutes"]


def _judge(seen, found, out):
    cfg, ds, t, serial = seen.cfg, seen.ds, seen.t, seen.serial
    inc = ds["incident"]
    sign = found["damage"] or found["failing"] or (found["unifi"] and not inc)
    if not inc and not sign:
        for x in found["tests"]:
            _log(out, serial, t, "test", test_text(x))
        return
    was = inc["verdict"] if inc else None
    if not inc:
        inc = ds["incident"] = {"opened": t.isoformat(), "last": t.isoformat(), "first": {}, "now": {}, "grown": {},
                                "sectors": [], "areas": [], "tested": None, "clean": None, "failed": 0,
                                "errors": 0, "verdict": None, "msg": ""}
    context = at_the_time(seen)
    quiet = dt.timedelta(days=cfg["QUIET_DAYS"])
    late = bool(inc["tested"]) or t - _parse(inc["opened"]) > quiet
    before, other = bad_sectors(inc), False

    for k, (old, new) in found["rises"].items():
        inc["first"].setdefault(k, old)
        inc["now"][k] = new
        inc["grown"][k] = inc["grown"].get(k, 0) + new - old
        other |= k not in BAD_SECTORS + (READ_ERRORS, CONNECTION)
        _log(out, serial, t, "sign", f"S{k} rose {old}->{new}", context)
    for e in found["sectors"]:
        area = area_of(seen.readings, serial, e["sector"])
        inc["sectors"].append(e["sector"] // 8)
        if area and area not in inc["areas"]:
            inc["areas"].append(area)
        _log(out, serial, t, "sign", f"Failed {e.get('op', 'request').lower()} of sector {e['sector']}"
                                     + (f" ({area})" if area else ""), context)
    told = _area_tests(seen, inc, found)
    if found["errors"]:
        inc["errors"] += found["errors"]
        inc["link"] = inc.get("link") or found["link"]
        _log(out, serial, t, "errors", f"The drive logged {count(found['errors'], 'new error')}", context)
    new = bad_sectors(inc) - before
    if found["damage"]:
        inc["last"] = t.isoformat()

    cleared = _parse(ds.get("cleared"))
    again = was is None and cleared is not None and t - cleared < REPEAT_WITHIN
    reason = None
    if new or other:
        reason = ("after_test" if was and inc["tested"] else "later" if was and late else "again" if again else None)

    result = None
    for x in found["tests"]:
        _log(out, serial, t, "test", test_text(x), context)
        if x["result"] == "short":
            result = result or "short"
        if x["result"] in ("stopped", "short"):
            continue
        inc["tested"] = inc["tested"] or t.isoformat()
        result = x["result"]
        if result == "passed":
            inc["failed"] = 0
            if not found["damage"]:
                inc["clean"] = t.isoformat()
        else:
            inc["failed"] += 1
            inc["clean"] = None
    if inc["failed"] >= 2:
        reason = reason or "tests"
    if bad_sectors(inc) >= cfg["RISE_ERROR_JUMP"]:
        reason = reason or "many"

    if found["dropped"]:
        inc["dropped"], inc["drops"] = True, inc.get("drops", 0) + 1
    if found["failing"]:
        inc["failing"] = True
    verdict = PREFAIL if inc.get("dropped") or inc.get("failing") else AT_RISK if reason else WATCH
    if was and VERDICTS.index(was) > VERDICTS.index(verdict):
        verdict = was
    key = f"drive:{serial}"
    if verdict != was or (found["dropped"] and was == PREFAIL):
        inc["verdict"] = verdict
        inc["msg"] = verdict_text(seen, found, inc, reason, new)
        _log(out, serial, t, "verdict", first_lines(inc["msg"]), context)
    elif found["unifi"] is not None:
        out.append(("info", unifi_text(seen, found, inc)))
        _log(out, serial, t, "unifi", "UniFi reports the drive as at risk" if found["unifi"]
             else "UniFi no longer reports the drive as at risk")

    out += [("info", text) for text in told]
    if verdict == WATCH and _clears(inc, t, quiet):
        _close(seen, inc, out)
        return
    # Raised every time: Alerts sends it again only when it changed or the
    # shared repeat time has passed.
    out.append(("raise", key, inc["msg"], LEVEL[verdict]))
    if result and verdict == was:
        out.append(("info", tested_text(seen, inc, result, quiet)))


def _only_connection(inc):
    """Nothing but link errors: a long test says nothing about a cable."""
    return (bool(inc["grown"].get(CONNECTION) or inc.get("link")) and not bad_sectors(inc) and not inc["failed"]
            and set(inc["grown"]) <= {CONNECTION})


def _clears(inc, t, quiet):
    if t - _parse(inc["last"]) < quiet:
        return False
    clean = _parse(inc["clean"])
    return _only_connection(inc) or (clean is not None and clean >= _parse(inc["last"]))


def _close(seen, inc, out):
    days = count(seen.cfg["QUIET_DAYS"], "day")
    text = (f"{seen.name}: Clear\nNo new errors for {days}." if _only_connection(inc)
            else f"{seen.name}: Clear\nLong test passed. No new errors for {days}.")
    out.append(("clear", f"drive:{seen.serial}", text))
    _log(out, seen.serial, seen.t, "cleared", first_lines(text))
    seen.ds["incident"], seen.ds["cleared"] = None, seen.t.isoformat()


def clear(state, serial, t):
    """Clear a drive's verdict by hand. Returns (message, timeline entry), or
    None when it has none."""
    ds = (state.get("drives") or {}).get(serial)
    if not ds or not ds.get("incident"):
        return None
    text = f"{name_of(serial, ds.get('drive'))}: {ds['incident']['verdict']} cleared by hand"
    ds["incident"], ds["cleared"] = None, t.isoformat()
    return text, {"at": t.isoformat(timespec="seconds"), "kind": "cleared", "text": text}


def _departed(state, readings, smart, dropped, out, t):
    """Close the incident of a drive that has left its bay. Only when the list
    of bays could be read, and not while its array still misses it."""
    if readings.get("unifi") is None or not smart:
        return
    for serial, ds in state["drives"].items():
        if serial in smart or serial in dropped:
            ds.pop("gone", None)
            continue
        gone = _parse(ds.setdefault("gone", t.isoformat()))
        if ds.get("incident") and t - gone >= GONE_AFTER:
            text = f"{name_of(serial, ds.get('drive'))}: removed\nThe drive is no longer in its bay."
            out.append(("clear", f"drive:{serial}", text))
            _log(out, serial, t, "cleared", first_lines(text))
            ds["incident"], ds["cleared"] = None, t.isoformat()


def _adopt_old_alerts(state, smart, t):
    """Turn the per-counter SMART alerts of older versions into incidents."""
    rises = state.get("rises") or {}
    for key in [k for k in rises if k.startswith("smart:")]:
        _, serial, k = key.split(":")
        o = rises.pop(key)
        (state.get("alerts") or {}).pop(key, None)
        m = re.search(r" (\d+)->(\d+)", o.get("msg", ""))
        opened, last = _parse(o.get("opened")), _parse(o.get("last"))
        if not m or opened is None or last is None or serial not in smart:
            continue
        old, new = int(m.group(1)), int(m.group(2))
        ds = state["drives"].setdefault(serial, {"incident": None, "sectors": [],
                                                 "drive": smart[serial].get("drive")})
        inc = ds["incident"]
        if not inc:
            inc = ds["incident"] = {"opened": o["opened"], "last": o["last"], "first": {}, "now": {}, "grown": {},
                                    "sectors": [], "areas": [], "tested": None, "clean": None, "failed": 0,
                                    "errors": 0, "verdict": None, "msg": ""}
        inc["opened"], inc["last"] = min(inc["opened"], o["opened"]), max(inc["last"], o["last"])
        inc["first"][k], inc["now"][k], inc["grown"][k] = old, new, new - old


# ------------------------------------------------------------------ tests of a failed area

AREA_TEXT = {"around errors": "the failed sectors", "around-errors": "the failed sectors",
             "outside-scrubs": "the areas scrubs don't read"}


def _log_area_tests(seen, out):
    """Put each new result in the timeline, asked for or started by hand."""
    last = _parse(seen.ds.get("area_at"))
    for r in seen.readings.get("area_tests") or []:
        at = _parse(r["at"])
        if r["serial"] != seen.serial or (last and at <= last):
            continue
        what = AREA_TEXT.get(r.get("what"), "part of the drive")
        end = {"passed": "passed", "stopped": "stopped before it finished", "unavailable": "couldn't run"}.get(
            r["result"], "failed" + (f" at sector {r['sector']}" if r.get("sector") is not None else ""))
        _log(out, seen.serial, seen.t, "test", f"Short test of {what} {end}"
             + (f", {count(r['replaced'], 'sector')} replaced" if r.get("replaced") else ""))
        seen.ds["area_at"] = r["at"]


def _ask(inc, serial, sectors, t, retest=False):
    """Ask for a test around these sectors. More errors before its result is in
    join it, under a new id: a test already running may have missed them."""
    asked = inc.setdefault("areas_asked", [])
    ident = f"{serial}:{t.isoformat(timespec='seconds')}" + (":retest" if retest else "")
    for a in asked:
        if not a["result"] and not a["retest"] and not retest:
            a["sectors"] = sorted(set(a["sectors"]) | set(sectors))
            a["at"], a["id"] = t.isoformat(), ident
            return
    asked.append({"id": ident, "at": t.isoformat(), "sectors": sorted(set(sectors)), "retest": retest,
                  "result": None})


def _area_tests(seen, inc, found):
    """Match results to what was asked for, ask again once after a repair, and
    ask for new failed sectors. Returns the messages to send."""
    told, t = [], seen.t
    results = {r["id"]: r for r in seen.readings.get("area_tests") or []}
    for a in list(inc.get("areas_asked") or []):
        if not a["result"]:
            r = results.get(a["id"])
            if r:
                a["result"], a["sector"] = r["result"], r.get("sector")
                if r["result"] in ("passed", "failed"):
                    told.append(area_tested_text(seen, inc, a, r))
            elif any(x["result"] in ("passed", "failed") for x in found["tests"]):
                a["result"] = "long test"        # it read this area too
        elif a["result"] == "failed" and not a["retest"] and not a.get("again"):
            bad = [a["sector"]] if a.get("sector") is not None else a["sectors"]
            if {array_of(seen.readings, seen.serial, s) for s in bad} & seen.scrubbed:
                a["again"] = True
                _ask(inc, seen.serial, a["sectors"], t, retest=True)
    if found["sectors"]:
        _ask(inc, seen.serial, [e["sector"] for e in found["sectors"]], t)
    return told


def wanted(state):
    """What health-monitor publishes for smart-scheduler: each drive's failed
    sectors and the tests it still wants (core/lib/areas.py)."""
    return {s: {"sectors": sorted(u * 8 for u in ds["incident"]["sectors"]),
                "wanted": [{"id": a["id"], "at": a["at"], "sectors": a["sectors"]}
                           for a in ds["incident"].get("areas_asked") or [] if not a["result"]]}
            for s, ds in open_incidents(state).items() if ds["incident"]["sectors"]}


def area_tested_text(seen, inc, a, r):
    head = f"{seen.name}: still {inc['verdict'] or WATCH}\n"
    if r["result"] == "passed":
        n = r.get("replaced")
        return (head + "Short test passed: the area around the failed sectors can be read again."
                + ("" if n is None else f"\nDrive health: {count(n, 'sector')} replaced by the drive"
                   if n else "\nDrive health: no sectors replaced")
                + ("\nNext step: long test of the whole drive" if inc["verdict"] == WATCH and not inc["clean"] else ""))
    sector = r["sector"] if r.get("sector") is not None else a["sectors"][0]
    area, array = area_of(seen.readings, seen.serial, sector), array_of(seen.readings, seen.serial, sector)
    where = f" in {area}" if area else ""
    if a["retest"]:
        return head + f"Short test failed again: a sector{where} still can't be read after the array was checked."
    step = ("run a scrub in UniFi Drive, which can rewrite it from the other drives" if area == "data" else
            f"run a check of the {area} array ({array}), which can rewrite it from the other drives" if array else
            "long test of the whole drive. This area has no copy on the other drives")
    return head + f"Short test failed: a sector{where} still can't be read.\nNext step: {step}"


# ------------------------------------------------------------------ long tests

def _stall(seen, out):
    """A long test whose progress stands still. Drives report it in steps of
    10%, so a large drive gets the time three steps should take."""
    ds, key, t = seen.ds, f"stall:{seen.serial}", seen.t
    if seen.r.get("asleep") or seen.r.get("error") or "progress" not in seen.r:
        return
    p, was = seen.r["progress"], ds.get("progress")
    if p is None:
        if was and was.get("warned"):
            out.append(("clear", key, f"{seen.name}: the stuck long test has ended"))
        ds.pop("progress", None)
        return
    if not was or was["left"] != p["left"]:
        if was and was.get("warned"):
            out.append(("clear", key, f"{seen.name}: the long test is moving again, {p['left']}% left"))
        ds["progress"] = {"left": p["left"], "since": t.isoformat()}
        return
    stuck = t - _parse(was["since"])
    if stuck >= max(STALL, dt.timedelta(minutes=3 * (p.get("minutes") or 0) / 10)) and not was.get("warned"):
        was["warned"] = (f"{seen.name}: long test not progressing\n"
                         f"Stuck at {p['left']}% left for {count(int(stuck.total_seconds() // 3600), 'hour')}."
                         + (f"\nActivity: {load(seen.rate)}" if seen.rate is not None else ""))
        _log(out, seen.serial, t, "test", first_lines(was["warned"]), at_the_time(seen))
    if was.get("warned"):
        out.append(("raise", key, was["warned"], "warning"))


def test_text(x):
    if x["result"] == "passed":
        return "Long test passed"
    if x["result"] == "short":
        return "Long test reported a pass, but too soon to have read the whole drive"
    if x["result"] == "stopped":
        return "Long test stopped before it finished"
    return "Long test failed" + (f" at sector {x['lba']}" if x.get("lba") is not None else "")


# ------------------------------------------------------------------ messages

ACTION = {WATCH: "No replacement needed at this point.", AT_RISK: "Order a replacement.",
          PREFAIL: "Replace this drive now."}


def first_lines(msg):
    """A message on one line."""
    lines = [ln.strip() for ln in msg.split("\n") if ln.strip()]
    return " ".join(ln if ln.endswith(".") else ln + "." for ln in lines).rstrip(".") if lines else ""


def verdict_text(seen, found, inc, reason, new):
    action = ACTION[inc["verdict"]]
    if inc.get("dropped") and not inc.get("failing"):
        action = ("The array has stopped using this drive again. Replace it now." if inc["drops"] > 1 else
                  "The array has stopped using this drive. Reseat it; if it drops out again, replace it.")
    lines = [f"{seen.name}: {inc['verdict']}", action, ""]
    what = found_text(seen, found, inc, reason, new)
    if what:
        lines.append(f"Problem: {what}")
    lines.append(f"Drive health: {health(seen)}")
    array = array_text(seen)
    if array:
        lines.append(f"Array: {array}")
    if found["damage"]:
        lines.append(f"Activity: {at_the_time(seen)}")
    if found["reasons"] and (bad_sectors(inc) or inc["verdict"] != WATCH):
        lines.append("UniFi: also reports this drive as at risk")
    if found["damage"] and (found["link"] or CONNECTION in found["rises"]):
        lines.append("Possible connection fault: check that the drive is seated firmly")
    if found["damage"] and seen.others:
        lines.append(f"Possible shared cause: {' and '.join(seen.others)} also "
                     f"{'has' if len(seen.others) == 1 else 'have'} new errors")
    if inc["verdict"] == WATCH:
        lines.append(f"Next step: {next_text(seen, inc)}")
    return "\n".join(lines)


def found_text(seen, found, inc, reason, new):
    if inc.get("failing"):
        return "SMART reports the drive as failing"
    if reason == "tests":
        return f"{inc['failed']} long tests in a row found errors"
    if reason in ("after_test", "later") and new:
        tail = " after a finished long test" if reason == "after_test" else f" since {day(_parse(inc['opened']))}"
        return f"{new:,} more unreadable {'sector' if new == 1 else 'sectors'}{tail}"
    parts, sectors = [], bad_sectors(inc)
    if sectors:
        k = max(BAD_SECTORS, key=lambda k: inc["grown"].get(k, 0))
        counted = inc["grown"].get(k, 0)
        parts.append(count(sectors, "new bad sector" if k == "5" and counted else "new unreadable sector")
                     + (f" in {' and '.join(inc['areas'])}" if inc["areas"] else ""))
    for k in sorted(set(inc["grown"]) - set(BAD_SECTORS), key=int):
        n = inc["grown"][k]          # a counter picked in Settings has no name but its number
        parts.append(count(n, "new connection error") if k == CONNECTION else count(n, "new read error")
                     if k == READ_ERRORS else f"S{k} rose from {inc['first'][k]} to {inc['now'][k]}")
    if inc["errors"] and not parts:
        parts.append(f"{count(inc['errors'], 'new error')} in the drive's own log")
    if inc["failed"]:
        parts.append("a failed long test")
    if not parts and found["reasons"]:
        parts.append("UniFi reports this drive as at risk")
    return ", ".join(parts) + (", the second time in 90 days" if reason == "again" else "")


def health(seen):
    passed = seen.r.get("passed")
    replaced = ((seen.r.get("attrs") or {}).get(5) or {}).get("raw")
    parts = []
    if passed is not None:
        parts.append("SMART passed" if passed else "SMART failed")
    if replaced is not None:
        parts.append(f"{count(replaced, 'sector')} replaced" if replaced else "no sectors replaced")
    return ", ".join(parts) or "SMART can't be read"


def array_text(seen):
    """The data array this drive is in (or was)."""
    for array, r in sorted((seen.readings.get("md") or {}).items()):
        if not r.get("data") or seen.serial not in (set(r.get("members") or {})
                                                    | set((seen.state.get("members") or {}).get(array) or ())):
            continue
        n, missing = r.get("disks") or len(r.get("members") or {}), r.get("degraded") or 0
        spare = (n - 1 if r.get("level") == "raid1" else SPARE.get(r.get("level"), 0)) - missing
        lose = f"{count(spare, 'more drive')} can fail safely" if spare > 0 else "no more drives can fail safely"
        if missing:
            return f"degraded, {n - missing} of {n} drives working, {lose}"
        return f"healthy, {lose}"
    return None


def load(rate):
    return f"drive busy at {rate:.0f} MB/s" if rate >= BUSY_MBPS else "drive mostly idle"


def at_the_time(seen):
    t, jobs = seen.t, []
    for array, r in sorted((seen.readings.get("md") or {}).items()):
        action = r.get("sync_action")
        if seen.serial in (r.get("members") or {}) and action not in (None, "idle", "frozen"):
            jobs.append(f"array {'check' if action in ('check', 'repair') else 'rebuild'} running")
    if seen.r.get("progress"):
        jobs.append("long test running")
    own = f" test on Drive {seen.ds.get('drive')}"
    notes = []
    for j in seen.readings.get("jobs") or []:
        if not j["start"] <= t < j["end"]:
            continue
        if j["kind"] == "snoozed":
            notes.append(j["label"])
        elif j["kind"] in ("running", "backup") and not j["label"].endswith(own):
            jobs.append(f"{j['label']} {'running' if j['kind'] == 'running' else 'due'}")
    parts = [", ".join(dict.fromkeys(jobs)) or "no jobs running"]
    if seen.rate is not None:
        parts.append(load(seen.rate))
    if seen.r.get("temp") is not None:
        parts.append(f"{seen.r['temp']} C")
    if seen.readings.get("restarted"):
        parts.append("restarted since the last check")
    return ", ".join(parts + notes)


def next_text(seen, inc):
    t, d = seen.t, seen.ds.get("drive")
    if seen.r.get("progress"):
        return f"long test running, {seen.r['progress']['left']}% left"
    if _only_connection(inc):
        return f"clears after {count(seen.cfg['QUIET_DAYS'], 'day')} without new errors"
    if seen.readings.get("area_testing") and any(not a["result"] for a in inc.get("areas_asked") or []):
        return "short test around the failed sectors, then a long test"
    for j in sorted(seen.readings.get("jobs") or [], key=lambda j: j["start"]):
        if j["kind"] == "planned" and j["label"] == f"smart-scheduler test on Drive {d}" and t < j["start"] <= t + SOON:
            when = "today" if j["start"].date() == t.date() else f"{j['start']:%a}"
            return f"long test, {when} at {j['start']:%H:%M}"
    # A risen counter or a failed test makes smart-scheduler start one itself.
    if seen.readings.get("scheduler") and (bad_sectors(inc) or inc["failed"]) and (inc["grown"] or inc["failed"]):
        return "long test, as soon as possible"
    return "run a long test on this drive"


def tested_text(seen, inc, result, quiet):
    head = f"{seen.name}: still {inc['verdict']}\n"
    if result == "short":
        return head + "Long test ended too soon to have read the whole drive, so its pass doesn't count."
    if result == "passed":
        if inc["verdict"] != WATCH:
            return head + "Long test passed. The verdict stays until the drive is replaced or cleared by hand."
        if inc["clean"] is None:
            return head + "Long test passed, but new errors appeared while it ran."
        return head + f"Long test passed. Clears {day(_parse(inc['last']) + quiet)} if nothing new appears."
    if inc["verdict"] != WATCH:
        return head + "Long test found errors."
    return head + "Long test found errors. A second failed test in a row means At risk."


def unifi_text(seen, found, inc):
    head = f"{seen.name}: still {inc['verdict']}\n"
    if not found["unifi"]:
        return head + "UniFi no longer reports it as at risk."
    return head + "UniFi reports it as at risk. " + ("New errors were found too." if found["damage"]
                                                     else "No new damage.")


def array_of(readings, serial, sector):
    """The md array a sector belongs to, or None."""
    return next((p.get("array") for p in (readings.get("layout") or {}).get(serial) or []
                 if p["start"] <= sector < p["start"] + p["size"]), None)


def area_of(readings, serial, sector):
    """Where a sector is, in words: "data", "swap" or "the system area"."""
    for p in (readings.get("layout") or {}).get(serial) or []:
        if p["start"] <= sector < p["start"] + p["size"]:
            md = (readings.get("md") or {}).get(p.get("array"))
            return "the system area" if md is None else "data" if md.get("data") else "swap" if md.get("swap") else \
                "the system area"
    return None
