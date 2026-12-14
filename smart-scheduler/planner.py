"""smart-scheduler's scheduling rules, shared by the hourly run and the TUI.

Everything here is pure: no API calls, no smartctl, no state writes. The
hourly run gathers facts (smart_scheduler.evaluate_drives) and asks
`decide()` whether to start a test right now. The calendar asks `plan()`
for the nights ahead. Both go through the same `_tick()`, so what the
calendar shows is what the run will do, as long as nothing on the NAS changes.

`cfg` is anything with the smart_scheduler.Config interface: `.window`
(start, end) times, `.int(key)` and `.float(key)`.

Extension points, so later rules plug in without restructuring:
  - `windows`: extra `Window`s (start, end, label, kind) during which no test
    may be running, e.g. backup or replication jobs (#5). Scrubs are added
    automatically from the storage response.
  - `not_before`: {serial: (datetime, reason)} or {serial: datetime}; that
    drive is not started before the given time, e.g. a snooze (#6).

Standard library only.
"""

import calendar
import datetime as dt
from collections import namedtuple

from core.lib import busy

# How far plan() looks ahead at most, whatever the horizon rule says.
MAX_NIGHTS = 400
# The extended test length assumed when smartctl doesn't report one.
DEFAULT_MINUTES = 720
# The hourly timer's period.
TICK = dt.timedelta(hours=1)


# How far ahead plan() looks for the first hour an urgent test can start.
URGENT_LOOKAHEAD = dt.timedelta(days=7)
# Causes that make a due test urgent (core/lib/busy.py tiers): it starts at
# once, outside the night window, and other tools' routine jobs give way.
URGENT_CAUSES = ("warning signs", "retry")


# A period during which no SMART test may be running. `tier` (core/lib/busy.py)
# says which tests must avoid it: those of its tier and below. UniFi's own
# scrubs and backups are "fixed", above everything.
Window = namedtuple("Window", "start end label kind tier", defaults=("fixed",))
# The run's answer for one moment. `start` is the drive to start (or None),
# `gate` why nothing may start at all (or None), `due` every due drive in
# priority order, `skipped` [(drive, reason)] for due drives passed over.
Decision = namedtuple("Decision", "start gate due skipped")


class Plan(list):
    """A list of planned test entries (dicts), oldest first, plus `.skipped`:
    [{"night", "reasons"}] for nights where a drive was due but none started."""

    def __init__(self, entries=(), skipped=()):
        super().__init__(entries)
        self.skipped = list(skipped)


# --------------------------------------------------------------------------- time helpers

def parse_time(value):
    if not value:
        return None
    try:
        return dt.datetime.fromisoformat(value)
    except ValueError:
        return None


def in_window(cfg, t):
    start, end = cfg.window
    cur = t.time()
    if start <= end:
        return start <= cur < end
    return cur >= start or cur < end


def night_key(cfg, t):
    """The date a night is filed under: the date its start window opens."""
    start, end = cfg.window
    if start > end and t.time() < end:
        return (t - dt.timedelta(days=1)).date().isoformat()
    return t.date().isoformat()


def night_bounds(cfg, day, tz):
    """(window opens, window closes) for the night filed under `day`."""
    start, end = cfg.window
    opens = dt.datetime.combine(day, start, tzinfo=tz)
    closes = dt.datetime.combine(day + dt.timedelta(days=1) if start > end else day, end, tzinfo=tz)
    return opens, closes


def test_length(cfg, minutes):
    return dt.timedelta(minutes=(minutes or DEFAULT_MINUTES) * cfg["DURATION_FACTOR"])


# --------------------------------------------------------------------------- per-drive rules

def is_running(test):
    return not test.get("finishedAt") or str(test.get("status", "")).lower() in RUNNING_STATUSES


TOO_SHORT = 0.5     # a pass in under this much of the drive's own estimate didn't read it all


def mark_short(history, minutes):
    """The history with `short` set on each extended test that passed too soon
    to have read the whole drive. Without an estimate or both times, none is."""
    def short(h):
        start, end = parse_time(h.get("createdAt")), parse_time(h.get("finishedAt"))
        return (minutes and start and end and not h.get("outside") and str(h.get("type")).lower() == "extended" and not is_running(h)
                and is_good(h) and dt.timedelta(0) < end - start < dt.timedelta(minutes=minutes * TOO_SHORT))
    return [dict(h, short=True, needs_minutes=minutes) if short(h) else h for h in history]


OUTSIDE_DAYS = 60     # older tests in a drive's log can't be dated well enough
MATCH = dt.timedelta(hours=2)


def outside_tests(log, hours, minutes, listed, most, t):
    """The finished tests in a drive's own log that UniFi doesn't list (started
    with smartctl or another tool), in the form of UniFi's entries.

    log: the drive's entries, newest first: {"key", "type", "result", "hours"}.
    hours: the drive's running hours now; they date each entry to within an
    hour or so, for a drive that stays on. listed: UniFi's history. most:
    {key: minutes}, the longest a test can have taken, as seen by the runs.

    The start isn't logged. A test began after the one before it in the log
    ended, which limits its length too. `most_minutes` is the tighter limit."""
    ends = {i: t - dt.timedelta(hours=hours - x["hours"]) for i, x in enumerate(log)
            if 0 <= hours - x["hours"] <= OUTSIDE_DAYS * 24}

    def gap(x, end, h):
        """How far apart two records of what may be one test are, or None."""
        if str(h.get("type")).lower() != x["type"]:
            return None
        if is_running(h):                    # UniFi hasn't noticed yet that it ended
            start = parse_time(h.get("createdAt"))
            return dt.timedelta(days=1) if start is not None and end >= start else None
        fin = parse_time(h.get("finishedAt"))
        if fin is None or is_good(h) != (x["result"] == "passed"):
            return None
        apart = abs(fin - end)
        # A drive that sleeps counts fewer hours, so older entries get more room.
        return apart if apart <= MATCH + (t - end) * 0.05 else None

    # The closest records pair up first, so tests a few hours apart stay apart.
    pairs = [(gap(log[i], end, h), i, j) for i, end in ends.items() for j, h in enumerate(listed)]
    known, used = set(), set()
    for _, i, j in sorted(p for p in pairs if p[0] is not None):
        if i not in known and j not in used:
            known.add(i)
            used.add(j)
    out = []
    for i, end in ends.items():
        x = log[i]
        if i in known:
            continue
        limits = [most[x["key"]]] if x["key"] in most else []
        if i + 1 < len(log) and x["hours"] >= log[i + 1]["hours"]:
            limits.append((x["hours"] - log[i + 1]["hours"] + 1) * 60)
        longest = min(limits) if limits else None
        short = bool(x["result"] == "passed" and x["type"] == "extended" and minutes and longest is not None
                     and longest < minutes * TOO_SHORT)
        status, result = {"passed": ("successful", "optimal"), "stopped": ("stopped", "stopped")}.get(
            x["result"], ("failed", "failed"))
        out.append({"id": "log:" + x["key"], "type": x["type"], "status": status, "result": result,
                    "createdAt": None, "finishedAt": end.isoformat(timespec="seconds"), "outside": True,
                    "short": short, "most_minutes": longest, "needs_minutes": minutes})
    return out


def hm(minutes):
    h, m = divmod(int(minutes), 60)
    return f"{h}h {m:02d}m" if h else f"{m}m"


def short_text(test):
    """Why a test that passed too soon doesn't count, or ""."""
    if outcome(test) != "too short":
        return ""
    return "a full read takes about " + hm(test["needs_minutes"])


def counts(test):
    """Whether a test counts for the schedule. One run outside UniFi that was
    stopped or too short is shown, and changes nothing. Nor does a selective
    test: the log doesn't say which part of the drive it read."""
    if str(test.get("type")).lower() == "selective":
        return False
    return not (test.get("outside") and outcome(test) in ("stopped", "too short"))


STOPPED = {"stopped", "cancelled", "canceled", "aborted"}


def outcome(test):
    """"running", "passed", "too short", "stopped" or "failed"."""
    if is_running(test):
        return "running"
    if STOPPED & {str(test.get("status")).lower(), str(test.get("result")).lower()}:
        return "stopped"                     # someone or something ended it: no verdict on the drive
    return "passed" if is_good(test) else "too short" if test.get("short") else "failed"


def is_good(test):
    return not test.get("short") and str(test.get("status")).lower() == "successful" and str(test.get("result")).lower() == "optimal"


RUNNING_STATUSES = {"running", "inprogress", "in_progress", "pending", "queued", "testing"}


# Each interval's name (docs/tui-style.md §8): `source` is the short word the
# Drives page shows beside the days; the name is the plan's reason.
INTERVAL_NAMES = {"default": "default interval", "old drive": "old-drive interval",
                  "watch": "watch interval", "drive": "drive interval"}


def interval_name(source):
    return INTERVAL_NAMES.get(source or "default", "default interval")


def rise_state(history, attrs, baseline, rose, t):
    """The outstanding rise after this look at a drive: {"at", "ids"} or None.

    A rise is outstanding from the moment a watched count goes above the
    baseline (the counts when the last test started) until an extended test
    passes after it with no further rise: the counts are back at, or below,
    that test's baseline."""
    increased = sorted((k for k, v in attrs.items() if baseline is not None and v > baseline.get(k, 0)), key=str)
    if increased:
        return {"at": t.isoformat(timespec="seconds"), "ids": [str(k) for k in increased]}
    if not rose:
        return None
    since = parse_time(rose.get("at"))
    clean = any(str(h.get("type")).lower() == "extended" and not is_running(h) and is_good(h)
                and (since is None or (parse_time(h.get("finishedAt")) or since) > since)
                for h in history)
    return None if clean else rose


def assess(cfg, disk, history, attrs, baseline, t, rose=None):
    """Work out one drive's interval and due date from its facts.

    disk: the drive's entry in GET /storage. history: its SMART test history.
    attrs: {attr id: raw} for the watched attributes. baseline: the attrs
    recorded when the last test started (or None). rose: an earlier rise in
    a watched count that no clean test has followed yet ({"at", "ids"}, from
    the tool's state; see rise_state), or None. Returns a dict with running,
    interval, why, due, reason and last, plus rising (a watched count rose,
    no clean test since) and risk (UniFi's own verdicts on the drive, as
    sentences) for the screens.

    A watched count that stays where it is says nothing: a drive with 14
    offline-uncorrectable sectors that passes its tests is a working drive.
    A count that rises makes the drive due at once and puts it on the
    warning interval until a test passes with no further rise.
    """
    extended = [h for h in history if str(h.get("type")).lower() == "extended" and counts(h)]
    finished = sorted((h for h in extended if not is_running(h)),
                      key=lambda h: h.get("finishedAt") or "", reverse=True)
    last_good = next((h for h in finished if is_good(h)), None)
    latest = finished[0] if finished else None
    serial = disk.get("serial")

    rising = []
    increased = [k for k, v in attrs.items() if baseline is not None and v > baseline.get(k, 0)]
    if increased:
        rising.append("SMART attribute rose since the last test: " + ", ".join(
            f"S{k} {baseline.get(k, 0)}->{attrs[k]}" for k in sorted(increased, key=str)))
    elif rose:
        rising.append(f"SMART attribute {', '.join(f'S{i}' for i in rose.get('ids') or [])} rose; "
                    "no clean test since")
    warn = []                    # UniFi's own verdicts: they stay until UniFi clears them
    if disk.get("riskReasons"):
        warn.append("UniFi risk: " + ", ".join(map(str, disk["riskReasons"])))
    if disk.get("state") not in (None, "optimal"):
        warn.append(f"UniFi state {disk.get('state')}")
    # `source` and `cause` are the short words screens show (docs/tui-style.md
    # §8, smart-scheduler vocabulary); `why` and `reason` are the long forms
    # for the CLI and the log.
    def pick(signs):
        if serial in cfg.overrides:
            return cfg.overrides[serial], "set in config", "drive"
        if signs:
            return cfg["WARN_INTERVAL_DAYS"], "; ".join(signs), "watch"
        if (disk.get("powerOnHours") or 0) >= cfg["OLD_DRIVE_HOURS"]:
            return cfg["OLD_INTERVAL_DAYS"], f"{disk['powerOnHours']:,} power-on hours", "old drive"
        return cfg["INTERVAL_DAYS"], "healthy", "default"

    interval, why, source = pick(rising + warn)
    # After a clean test the rise no longer counts: the plan uses this for the
    # tests that follow a planned one (it assumes planned tests pass).
    after_clean = dict(zip(("interval", "why", "source"), pick(warn)))

    if latest is not None and not is_good(latest):
        due = parse_time(latest["finishedAt"]) + dt.timedelta(days=cfg["RETRY_FAILED_DAYS"])
        reason, cause = {
            "too short": "retrying: last test passed too soon to have read the whole drive",
            "stopped": "retrying: last test was stopped before it finished",
        }.get(outcome(latest), f"retrying: last test ended {latest.get('status')}/{latest.get('result')}"), "retry"
    elif last_good is None:
        due, reason, cause = t, "never tested; first test sets a baseline", "baseline"
    elif increased:
        due, cause = t, "warning signs"
        reason = "SMART attribute rose since last test: " + ", ".join(
            f"S{k} {baseline.get(k, 0)}->{attrs[k]}" for k in sorted(increased, key=str))
    else:
        due = parse_time(last_good["finishedAt"]) + dt.timedelta(days=interval)
        reason = f"every {interval} days ({why})"
        cause = interval_name(source)
    return {"running": any(is_running(h) for h in history), "interval": interval, "why": why,
            "source": source, "cause": cause, "rose": sorted(increased, key=str), "after_clean": after_clean,
            "due": due, "reason": reason, "last": last_good.get("finishedAt") if last_good else None,
            "rising": bool(rising), "risk": warn}


def tier_of(d):
    """A due drive's busy-registry tier: urgent for a rise or a retry, else routine."""
    return "urgent" if d.get("cause") in URGENT_CAUSES else "routine"


def priority(d):
    """Urgent first, then shorter interval (drives with warning signs), then the longest overdue."""
    return -busy.rank(tier_of(d)), d["interval"], d["due"]


# --------------------------------------------------------------------------- blocking windows

def _add_months(t, months, day_of_month):
    y, m = divmod(t.month - 1 + months, 12)
    y, m = t.year + y, m + 1
    last = calendar.monthrange(y, m)[1]
    if str(day_of_month).upper() == "L":
        day = last
    elif str(day_of_month).isdigit():
        day = min(int(day_of_month), last)
    else:
        day = min(t.day, last)
    return t.replace(year=y, month=m, day=day)


def scrub_runs(scrub, until):
    """Scheduled scrub start times from `nextRun` up to `until`.

    UniFi only reports the next run; later ones are projected from the
    schedule's frequency (day, week or month, with month's dayOfMonth,
    including "L" for the last day). An unknown unit projects nothing.
    """
    nxt = parse_time(scrub.get("nextRun"))
    schedule = scrub.get("schedule") or {}
    if not schedule.get("enabled") or not nxt:
        return []
    freq = schedule.get("frequency") or {}
    unit, every = str(freq.get("unit", "")).lower(), freq.get("interval") or 1
    if not isinstance(every, int) or every < 1:
        every = 1
    runs, k = [], 0
    while True:
        if unit == "day":
            t = nxt + dt.timedelta(days=every * k)
        elif unit == "week":
            t = nxt + dt.timedelta(weeks=every * k)
        elif unit == "month":
            t = _add_months(nxt, every * k, freq.get("dayOfMonth", nxt.day)) if k else nxt
        else:
            t = nxt if k == 0 else None
        if t is None or t > until or k > 1000:
            return runs
        runs.append(t)
        k += 1


def scrub_windows(cfg, storage, until, whole_night=False):
    """A Window per scheduled scrub whose window opens before `until`: from
    SCRUB_MARGIN_HOURS before it starts until an hour after (UniFi's nextRun
    can be an hour early across a DST change). After that the run's live
    "pool is scrubbing" check takes over. plan() can't see that for future
    nights, so with `whole_night` the window lasts until that night's start
    window closes."""
    margin = dt.timedelta(hours=cfg["SCRUB_MARGIN_HOURS"])
    out = []
    for p in storage["pools"]:
        for t in scrub_runs(p.get("dataScrubbing") or {}, until + margin):
            end = t + dt.timedelta(hours=1)
            if whole_night:
                end = max(end, night_bounds(cfg, dt.date.fromisoformat(night_key(cfg, t)), t.tzinfo)[1])
            out.append(Window(t - margin, end,
                              f"pool {p.get('number', p['id'])} scrub at {t:%a %d %b %H:%M}", "scrub"))
    return out


def running_until(cfg, d, now):
    """When a running test on drive d should end: its estimated length, scaled
    by what the drive says is left."""
    length = test_length(cfg, d.get("minutes"))
    if isinstance(d.get("remaining_percent"), int):
        length = length * max(d["remaining_percent"], 10) / 100
    return now + length


def conflict(cfg, windows, minutes, t, tier="routine"):
    """The first window a `tier` test of this length started at `t` would run
    into, as a reason. Windows below its tier don't count."""
    end = t + test_length(cfg, minutes)
    for w in sorted(busy.blocking(windows, tier), key=lambda w: w.start):
        if t < w.end and end > w.start:
            return f"would overlap {w.label}"
    return None


def blocking_windows(cfg, storage, until, extra=(), whole_night=False):
    return scrub_windows(cfg, storage, until, whole_night) + list(extra or ())


# --------------------------------------------------------------------------- the gate

def pool_problem(storage):
    """Why the pools rule out a test now, or None.

    UniFi calls a whole pool "atRisk" when it flags one drive. A long test
    only reads, and is how that drive gets checked, so then the arrays decide:
    storage["arrays"], from the kernel. If they can't be read, it blocks."""
    for p in storage["pools"]:
        name = p.get("number", p["id"])
        groups = p.get("raidGroups") or []
        if p.get("status") == "atRisk":
            problem = ("a RAID group is resyncing" if any(rg.get("progress") for rg in groups)
                       else array_problem(storage.get("arrays")))
            if problem:
                return f"pool {name} is at risk{_flagged(storage, p)} and {problem}"
        elif p.get("status") != "fullyOperational":
            return f"pool {name} is {p.get('status')}"
        elif any(rg.get("currentProtection", 1) < rg.get("expectedProtection", 0) or rg.get("progress")
                 for rg in groups):
            return f"pool {name} RAID group is degraded or resyncing"
        if (p.get("dataScrubbing") or {}).get("status", "idle") != "idle":
            return f"pool {name} is scrubbing"
    return None


def array_problem(arrays):
    """What is wrong with the data arrays, or None when all are complete and idle."""
    if not arrays:
        return "the arrays' state can't be read"
    for a in arrays:
        if a["degraded"] is None or a["action"] is None:
            return f"the state of array {a['name']} can't be read"
        if a["degraded"]:
            return f"array {a['name']} is degraded"
        if a["action"] not in ("idle", "frozen"):
            return f"array {a['name']} is being {'checked' if a['action'] in ('check', 'repair') else 'rebuilt'}"
    return None


def _flagged(storage, pool):
    """" (UniFi flags Drive 7)", the drives behind an at-risk pool."""
    slots = [str(d.get("slotId")) for d in storage.get("disks") or []
             if d.get("poolId") == pool["id"] and (d.get("riskReasons") or d.get("state") not in (None, "optimal"))]
    return f" (UniFi flags Drive {', '.join(slots)})" if slots else ""


def gate(cfg, storage, running, starts_tonight, t):
    """None if a test may start at `t`, else why not. `storage` None skips the
    live pool checks (used for future nights, where we assume pools are fine)."""
    if not in_window(cfg, t):
        return "outside start window"
    if cfg["MAX_STARTS_PER_NIGHT"] == 0:
        return "paused (MAX_STARTS_PER_NIGHT=0 in config)"
    if starts_tonight >= cfg["MAX_STARTS_PER_NIGHT"]:
        return "already started tonight's test(s)"
    if running >= cfg["MAX_CONCURRENT"]:
        return "a SMART test is already running"
    if storage is not None:
        return pool_problem(storage)
    return None


def urgent_gate(cfg, storage):
    """The gate for an urgent test: only a pause in config or a pool problem
    (UniFi's rebuilds and scrubs are above everything) holds it back. The
    start window, the nightly count and MAX_CONCURRENT don't."""
    if cfg["MAX_STARTS_PER_NIGHT"] == 0:
        return "paused (MAX_STARTS_PER_NIGHT=0 in config)"
    if storage is not None:
        return pool_problem(storage)
    return None


def start_gate(cfg, storage, drives, state, t):
    """The run's gate: None if a test may start now, otherwise the reason it may not."""
    return gate(cfg, storage, sum(1 for d in drives if d.get("running")),
                state.get("starts", {}).get(night_key(cfg, t), 0), t)


# --------------------------------------------------------------------------- one tick

def _not_before(not_before, serial):
    value = (not_before or {}).get(serial)
    if value is None:
        return None, None
    if isinstance(value, tuple):
        return value[0], value[1]
    return value, f"not before {value:%a %d %b %Y}"


def _due(drives, t):
    """Drives the run counts as due at `t`, most urgent first."""
    return sorted((d for d in drives if not d.get("excluded") and not d.get("error")
                   and d.get("due") and d["due"] <= t), key=priority)


def _tick(cfg, drives, t, *, storage, running, starts_tonight, windows, not_before, live):
    """One hourly decision. Returns a Decision. `live` applies facts that are
    only known for right now (drive busy); `storage` None skips pool checks."""
    due = _due(drives, t)
    g = gate(cfg, storage, running, starts_tonight, t)
    if g and not any(tier_of(d) == "urgent" for d in due):
        return Decision(None, g, due, [])
    hold = urgent_gate(cfg, storage) if g else None
    if hold:
        return Decision(None, hold, due, [])
    skipped = []
    busy_kbps = cfg["BUSY_KBPS"]
    for d in due:
        tier = tier_of(d)
        if g and tier != "urgent":
            skipped.append((d, g))
            continue
        if d.get("running"):
            skipped.append((d, "its test is still running"))
            continue
        until, why = _not_before(not_before, d["serial"])
        if until is not None and t < until:
            skipped.append((d, why))
            continue
        if live and busy_kbps and d.get("kbps", 0) > busy_kbps:
            skipped.append((d, f"drive busy ({d['kbps']} KB/s)"))
            continue
        c = conflict(cfg, windows, d.get("minutes"), t, tier)
        if c:
            skipped.append((d, c))
            continue
        return Decision(d, None, due, skipped)
    return Decision(None, None, due, skipped)


def decide(cfg, storage, drives, state, t, windows=(), not_before=None):
    """Should the hourly run start a test at `t`, and on which drive?

    drives: smart_scheduler.evaluate_drives output. windows: extra blocking
    Windows (scrubs are added here). not_before: per-serial earliest start.
    """
    longest = max((test_length(cfg, d.get("minutes")) for d in drives), default=dt.timedelta(0))
    return _tick(cfg, drives, t, storage=storage,
                 running=sum(1 for d in drives if d.get("running")),
                 starts_tonight=state.get("starts", {}).get(night_key(cfg, t), 0),
                 windows=blocking_windows(cfg, storage, t + longest, windows),
                 not_before=not_before, live=True)


# --------------------------------------------------------------------------- the plan

def _ticks(cfg, day, tz, after):
    opens, closes = night_bounds(cfg, day, tz)
    t = opens
    if after > opens:
        t = after if after < closes else closes
    while t < closes:
        yield t
        t += TICK


def plan(storage, drives, state, cfg, now, horizon=None, windows=(), not_before=None):
    """Simulate the hourly run night by night from `now`.

    Assumes every planned test passes, so the drive's next due date moves to
    its estimated end plus its interval. Live facts (pool health, scrub in
    progress, busy drives, tests already started tonight) count for tonight
    only; later nights assume a healthy, idle NAS, and a night in which a
    scrub starts stays blocked until its start window closes (tonight, the
    run's live "pool is scrubbing" check does that job instead).

    horizon: None plans until every drive that can be planned (not excluded,
    history readable) has one test; a datetime plans every night up to it.
    Urgent tests (tier_of) are planned first, hour by hour from now, outside
    the night window. Returns a Plan: entries {serial, slot, model, night,
    start, end, due, tier, interval, reason, delayed_by: [reasons]} plus
    `.skipped` nights.
    """
    if cfg["MAX_STARTS_PER_NIGHT"] == 0:
        return Plan(skipped=[{"night": night_key(cfg, now), "reasons": ["paused (MAX_STARTS_PER_NIGHT=0 in config)"]}])

    sim = []
    for d in drives:
        s = dict(d)
        if s.get("running"):
            # Assume the running test passes and ends after its estimated length
            # (scaled by what the drive says is left). It blocks other starts even
            # on an excluded drive or one whose history couldn't be read.
            s["busy_until"] = running_until(cfg, s, now)
            if not s.get("excluded") and not s.get("error") and s.get("interval"):
                s.update(s.get("after_clean") or {})     # it passes clean: a rise no longer counts
                s["due"] = s["busy_until"] + dt.timedelta(days=s["interval"])
                s["reason"] = f"every {s['interval']} days ({s.get('why', 'after the running test')})"
                s["cause"] = interval_name(s.get("source"))
        s["running"] = False
        sim.append(s)
    wanted = {s["serial"] for s in sim if not s.get("excluded") and not s.get("error") and s.get("due")}

    last_night = dt.date.fromisoformat(night_key(cfg, now)) + dt.timedelta(days=MAX_NIGHTS)
    until = horizon if horizon is not None else night_bounds(cfg, last_night, now.tzinfo)[1]
    longest = max((test_length(cfg, s.get("minutes")) for s in sim), default=dt.timedelta(0))
    # Tonight uses the run's own windows (its live scrub check covers the rest).
    live_blocks = blocking_windows(cfg, storage, until + longest, windows)
    blocks = blocking_windows(cfg, storage, until + longest, windows, whole_night=True)

    entries, skipped, delays, planned = [], [], {}, set()
    starts = dict(state.get("starts", {}))
    tonight = night_key(cfg, now)
    max_starts = cfg["MAX_STARTS_PER_NIGHT"]

    def book(d, t, nk):
        end = t + test_length(cfg, d.get("minutes"))
        entries.append({"serial": d["serial"], "slot": d["slot"], "model": d.get("model", "?"),
                        "night": nk, "start": t, "end": end, "due": d["due"], "tier": tier_of(d),
                        "interval": d["interval"], "reason": d["reason"],
                        "cause": d.get("cause") or interval_name(d.get("source")),
                        "delayed_by": delays.pop(d["serial"], [])})
        planned.add(d["serial"])
        d["busy_until"] = end
        d.update(d.get("after_clean") or {})         # it passes clean: a rise no longer counts
        d["due"] = end + dt.timedelta(days=d["interval"])
        d["reason"] = f"every {d['interval']} days ({d.get('why', 'after the planned test')})"
        d["cause"] = interval_name(d.get("source"))

    # Urgent tests don't wait for the night: hour by hour from now, they start
    # at the first hour nothing at their tier or above is in the way.
    def urgent_left():
        return [s for s in sim if tier_of(s) == "urgent" and not s.get("excluded") and not s.get("error")
                and s.get("due") and s["serial"] not in planned]
    t = now
    while t <= min(until, now + URGENT_LOOKAHEAD) and urgent_left():
        for s in sim:
            s["running"] = bool(s.get("busy_until") and s["busy_until"] > t)
        live = t == now
        dec = _tick(cfg, urgent_left(), t, storage=storage if live else None, running=0, starts_tonight=0,
                    windows=live_blocks, not_before=not_before, live=live)
        for d, why in dec.skipped + [(d, dec.gate) for d in dec.due if dec.gate]:
            if why not in delays.setdefault(d["serial"], []):
                delays[d["serial"]].append(why)
        if dec.start:
            book(dec.start, t, night_key(cfg, t))
        t += TICK

    day = dt.date.fromisoformat(tonight)
    while day <= last_night:
        if horizon is None and wanted <= planned:
            break
        nk = day.isoformat()
        live = nk == tonight
        started = sum(1 for e in entries if e["night"] == nk)     # urgent tests booked above
        reasons = []
        for t in _ticks(cfg, day, now.tzinfo, now):
            if t > until:
                break
            for s in sim:
                s["running"] = bool(s.get("busy_until") and s["busy_until"] > t)
            dec = _tick(cfg, sim, t, storage=storage if live else None,
                        running=sum(1 for s in sim if s["running"]),
                        starts_tonight=starts.get(nk, 0), windows=live_blocks if live else blocks,
                        not_before=not_before, live=live)
            notes = [(d, dec.gate) for d in dec.due if dec.gate] + dec.skipped
            if dec.start:
                notes += [(d, f"waiting its turn ({max_starts} start(s) per night, most urgent first)")
                          for d in dec.due if d is not dec.start and not any(d is x for x, _ in notes)]
            for d, why in notes:
                if why == "already started tonight's test(s)":
                    why = f"waiting its turn ({max_starts} start(s) per night, most urgent first)"
                if why not in delays.setdefault(d["serial"], []):
                    delays[d["serial"]].append(why)
                if why not in reasons and not why.startswith("waiting its turn"):
                    reasons.append(why)
            d = dec.start
            if d is None:
                continue
            if tier_of(d) != "urgent":           # urgent starts don't use up the night's count
                starts[nk] = starts.get(nk, 0) + 1
            started += 1
            book(d, t, nk)
        if not started and reasons:
            skipped.append({"night": nk, "reasons": reasons})
        if horizon is not None and night_bounds(cfg, day, now.tzinfo)[0] > horizon:
            break
        day += dt.timedelta(days=1)
    return Plan(entries, skipped)
