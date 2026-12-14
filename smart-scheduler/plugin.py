"""smart-scheduler's plugin module for the better-unas TUI (docs/plugin-contract.md).

The core imports this file by path. It loads smart_scheduler.py and its own
screen modules by path too, so it never relies on the tool folder being on
sys.path. The scheduled run never imports this file; removing it leaves the
tool working.

Settings are read only through ctx.config() (never the config file), so a
Settings preview with unsaved values flows through everything here.
"""

import importlib.util
import os
import sys

CONTRACT = 1
HERE = os.path.dirname(os.path.abspath(__file__))


def _load(name, filename):
    spec = importlib.util.spec_from_file_location(name, os.path.join(HERE, filename))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


ss = _load("better_unas_smart_scheduler", "smart_scheduler.py")
calendar_data = _load("better_unas_smart_scheduler_calendar", "calendar_data.py")
drives_screen = _load("better_unas_smart_scheduler_drives", "screens_drives.py")


def _load_actions():
    # actions.py does `import smart_scheduler`; hand it our copy rather than a second one.
    added = "smart_scheduler" not in sys.modules
    if added:
        sys.modules["smart_scheduler"] = ss
    try:
        return _load("better_unas_smart_scheduler_actions", "actions.py")
    finally:
        if added:
            del sys.modules["smart_scheduler"]


actions = _load_actions()

LEVELS = {"error": "error", "warning": "warn", "warn": "warn"}


# ------------------------------------------------------------------ data API

def status(ctx):
    """Cheap: config, state and trigger files only."""
    cfg = ctx.config()
    problems = [f"{k}: {msg}" for k, msg in ctx.config_errors().items()]
    if not cfg["ENABLED"]:
        return {"enabled": False, "state": "off", "problems": problems,
                "detail": ["Turned off (ENABLED=no): no new tests start."]}
    problems += ss.trigger_problems()
    state = ss.load_state()
    detail = []
    last = ss.parse_time(state.get("last_tick"))
    if last:
        detail.append(f"Last run {last:%a %d %b %H:%M}")
    active = (state.get("alerts") or {}).values()
    if any(a.get("level") == "error" for a in active):
        level = "error"
    elif problems or active:
        level = "warn"
    else:
        level = "ok"
    return {"enabled": True, "state": level, "problems": problems, "detail": detail}


def summary(ctx):
    """The Home card. Live: reads UniFi Drive and plans like the calendar."""
    if not ctx.config()["ENABLED"]:
        return {"state": "off", "headline": "Turned off (ENABLED=no)", "items": []}
    try:
        data = calendar_data.gather(ss, ctx)
    except calendar_data.CalendarError as e:
        return {"state": "error", "headline": str(e)[:60], "items": []}
    t = data["now"]
    drives = [d for d in data["drives"] if not d.get("excluded") and not d.get("error")]
    due = [d for d in drives if not d.get("running") and d.get("due") and d["due"] <= t]
    headline = f"{len(drives)} drive{'s' if len(drives) != 1 else ''} scheduled"
    if due:
        headline += f", {len(due)} due now"
    items = []
    running = [x for v in data["days"].values() for x in v["tests"] if x["outcome"] == "running"]
    if running:
        r = running[0]
        items.append({"label": "Running", "value": f"Drive {r['slot']} ({r['serial']})", "tone": "normal",
                      "status": "running", "target": f"Drives:{r['serial']}", "target_label": f"Drive {r['slot']}"})
    planned = sorted((e for v in data["days"].values() for e in v["planned"]), key=lambda e: e["start"])
    if planned:
        e = planned[0]
        items.append({"label": "Next test", "value": f"{e['start']:%a %d %b}, Drive {e['slot']} ({e['serial']})",
                      "tone": "normal", "status": "planned"})
    done = sorted((x for v in data["days"].values() for x in v["tests"]
                   if x["outcome"] != "running" and x.get("counts", True)),
                  key=lambda x: x["end"] or x["start"])
    if done:
        x = done[-1]
        passed, short = x["outcome"] == "passed", x["outcome"] in ("too short", "stopped")
        items.append({"label": "Last result",
                      "value": f"{x['outcome']}, Drive {x['slot']}, {(x['end'] or x['start']):%a %d %b}",
                      "tone": "good" if passed else "warn" if short else "bad",
                      "status": "ok" if passed else "warning" if short else "failed",
                      "target": f"Drives:{x['serial']}", "target_label": f"Drive {x['slot']}"})
    scrubs = sorted((d, b) for d, v in data["days"].items() for b in v["blocks"]
                    if b["kind"] == "scrub" and not b["past"] and d >= t.date())
    if scrubs:
        d, b = scrubs[0]
        items.append({"label": "Next scrub", "value": f"{d:%a %d %b}, {b['short']}", "tone": "normal",
                      "status": "scrub"})
    if data["snoozes"]:
        z = data["snoozes"][0]
        more = f" (+{len(data['snoozes']) - 1})" if len(data["snoozes"]) > 1 else ""
        items.append({"label": "Snoozed", "value": f"Drive {z['slot']} until {z['until']:%a %d %b}{more}",
                      "tone": "normal"})
    level = "warn" if data["problems"] or any(x["outcome"] in ("failed", "too short", "stopped") for x in done[-1:]) else "ok"
    return {"state": level, "headline": headline, "items": items[:6]}


def alerts(ctx):
    """state["alerts"] mapped onto the contract: key -> id, msg -> message, sent -> last."""
    out = []
    for key, a in sorted((ss.load_state().get("alerts") or {}).items()):
        since = a.get("since") or a.get("sent")
        if not since:
            continue
        out.append({"id": key, "level": LEVELS.get(a.get("level"), "info"), "message": a.get("msg", ""),
                    "active": True, "since": since, "last": a.get("sent")})
    return out


def validate(values):
    """Cross-field rules: the shorter intervals shouldn't be longer than the healthy one."""
    out = {}
    healthy = values.get("INTERVAL_DAYS")
    for key in ("WARN_INTERVAL_DAYS", "OLD_INTERVAL_DAYS"):
        v = values.get(key)
        if isinstance(v, int) and isinstance(healthy, int) and v > healthy:
            out[key] = f"should be at most the healthy interval ({healthy} days)"
    return out


# ------------------------------------------------------------------ calendar and screens

def calendar(ctx):
    """The contract's calendar hook (docs/plugin-contract.md §4): drive tests,
    past and planned, with scrubs, backups and snoozes. The core draws it in
    the Calendar tab, and `p` on the Settings screen shows it planned with
    the unsaved values (ctx.config() answers with them)."""
    try:
        data = calendar_data.gather(ss, ctx)
    except calendar_data.CalendarError as e:
        return {"error": str(e)}
    return calendar_data.to_calendar(data)


def _env():
    # Looked up on each use, so tests can swap in a faked `ss` or `actions`.
    actions.ss = ss
    return ss, actions, calendar_data


def _drives(ctx):
    return drives_screen.DrivesScreen(ctx, _env)


def screens(ctx):
    return [{"id": "drives", "tab": "Drives", "make": _drives}]
