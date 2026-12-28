"""site-sync's plugin module for the better-unas TUI (docs/plugin-contract.md).

A Home card and the alerts, both from state.json, so nothing here reads a
folder or calls the other UNAS. The 15-minute run never imports this file.
"""

import importlib.util
import os

CONTRACT = 1
HERE = os.path.dirname(os.path.abspath(__file__))


def _load(name, filename):
    spec = importlib.util.spec_from_file_location(name, os.path.join(HERE, filename))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


ss = _load("better_unas_site_sync", "site_sync.py")          # puts the core library on the path
folders = ss.folders

from core.lib import alerts as A  # noqa: E402

ROWS = 6          # what a Home card holds


def _level(active):
    if any(a.get("level") == "error" for a in active):
        return "error"
    return "warn" if active else "ok"


def status(ctx):
    """Cheap: config, state and trigger files only."""
    cfg = ctx.config()
    problems = [f"{k}: {msg}" for k, msg in ctx.config_errors().items()]
    if not cfg["ENABLED"]:
        return {"enabled": False, "state": "off", "problems": problems,
                "detail": ["Turned off (ENABLED=no): nothing syncs, and the other UNAS is turned away."]}
    problems += ss.trigger_problems()
    state = ss.load_state()
    last = ss.parse_time(state.get("last_tick"))
    level = _level(list(A.open_alerts(state).values()))
    return {"enabled": True, "state": "warn" if level == "ok" and problems else level, "problems": problems,
            "detail": [f"Last check {last:%a %d %b %H:%M}"] if last else []}


def _row(pair, rec):
    """A folder's line on the card."""
    label = folders.label(pair.here)
    label = label if len(label) <= 16 else label[:15] + "…"
    said, ok = ss.outcome(rec), ss.parse_time(rec.get("ok"))
    if rec.get("held") or rec.get("failing") or rec.get("failed"):
        return {"label": label, "value": said, "status": "failed" if rec.get("held") else "warning",
                "tone": "bad" if rec.get("held") else "warn"}
    if rec.get("mode") == "preview" or not ok:
        return {"label": label, "value": said, "status": "planned", "tone": "normal"}
    return {"label": label, "value": f"synced {ok:%a %d %b %H:%M}", "status": "ok", "tone": "normal"}


def summary(ctx):
    """The Home card, from state.json: one line per folder."""
    cfg = ctx.config()
    if not cfg["ENABLED"]:
        return {"state": "off", "headline": "Turned off (ENABLED=no)", "items": []}
    state = ss.load_state()
    pairs, served = folders.pairs(cfg), ss.served(cfg)
    level = _level(list(A.open_alerts(state).values()))
    if not pairs:
        n = len(served)
        if n and not cfg["SERVE_KEY"]:
            return {"state": level, "items": [], "headline": "No key for the other UNAS yet"}
        return {"state": level, "items": [], "headline":
                f"Answers the other UNAS for {n} folder{'s' if n != 1 else ''}" if n else "No folders set up yet"}
    recs = state.get("pairs") or {}
    rows = [_row(p, recs.get(folders.key(p)) or {}) for p in pairs]
    if len(rows) > ROWS:
        rows.sort(key=lambda r: r["status"] in ("ok", "planned"))       # the ones that need a look first
        rows = rows[:ROWS - 1] + [{"label": "More", "value": f"{len(rows) - ROWS + 1} other folders", "tone": "dim"}]
    n = len(pairs)
    headline = f"{n} folder{'s' if n != 1 else ''} with the other UNAS"
    if state.get("waiting"):
        headline = f"Waiting for {state['waiting']}"[:60]
    elif cfg["MODE"] == "preview":
        headline += ", preview only"
    return {"state": level, "headline": headline, "items": rows}


def alerts(ctx):
    """The open, cleared and recent alerts, from state.json."""
    return A.listing(ss.load_state())


def clear_alerts(ctx, ids):
    """The Alerts tab's `c`. The core holds the run lock."""
    state = ss.load_state()
    n = A.clear_by_hand(state, ids, ctx.now())
    if n:
        ss.TOOL.save_state(state, False)
    return n


def validate(values):
    """Folders: usable paths, one rule each."""
    out = {}
    found = []
    for rule, key in folders.RULES:
        mine = [folders.Pair(rule, a, b) for a, b in folders.split(values.get(key) or "")]
        found += mine
        # The clash is shown on the setting that adds the later folder.
        problems = folders.problems(found)
        if problems and key not in out and not any(k in out for _, k in folders.RULES):
            out[key] = problems[0]
    bad = folders.serve_problems([a for a, _ in folders.split(values.get("SERVE_FOLDERS") or "")])
    if bad:
        out["SERVE_FOLDERS"] = bad[0]
    if found and not values.get("OTHER_HOST"):
        out["OTHER_HOST"] = "needed to sync folders"
    return out
