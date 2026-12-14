"""The Alerts tab (issue #13): every tool's alerts.

AlertsScreen merges each tool's alerts(ctx) (docs/plugin-contract.md,
section 4): active first, newest first, with when each started and, for the
recent ones, when it resolved. `c` clears the selected alert and `C` all
active ones, through each tool's clear_alerts(ctx, ids). The header says
where alerts are sent (the webhook in Settings › Notifications, core/notify.py).
"""

import datetime as dt

from .. import notify as N
from .. import plugins as P
from .. import updates as U
from ..lib.alerts import one_line
from . import widgets as W
from .screens import DetailScreen


def parse_time(iso):
    try:
        return dt.datetime.fromisoformat(iso.replace("Z", "+00:00"))
    except (AttributeError, ValueError):
        return None


def short(iso):
    """'20 Nov 01:04', or '' for no time."""
    t = parse_time(iso)
    return f"{t:%d %b %H:%M}" if t else ""


def long(iso):
    t = parse_time(iso)
    return f"{t:%a %d %b %Y %H:%M}" if t else str(iso or "")


class AlertsScreen:
    """Every tool's alerts merged: active first, newest first."""

    title = "Alerts"
    LEVEL_TONE = {"error": "bad", "warn": "warn", "info": "normal"}

    def __init__(self, ctx):
        self.ctx = ctx
        self.alerts = []
        self.table = W.Table([("Level", 6), ("Tool", 15), ("Since", 12), ("Resolved", 12),
                              ("Message", None)], empty="No alerts.")

    def keys(self):
        can = [na for na in self.alerts if self.clearable(*na)]
        here = self.alerts and self.clearable(*self.alerts[self.table.index])
        return ([("Enter", "open")] + ([("c", "clear")] if here else [])
                + ([("C", "clear all")] if len(can) > 1 else []) + [("r", "refresh")] + self.table.keys())

    def clearable(self, name, a):
        """An active alert of a tool that has the hook."""
        return a["active"] and callable(getattr(self.ctx.app.plugins.get(name), "clear_alerts", None))

    def clear(self, picked):
        """Clear these (tool, alert) pairs, each tool's under its run lock."""
        app, n = self.ctx.app, 0
        if self.ctx.dry_run:
            self.ctx.message(f"(dry-run) would clear {len(picked)} alert{'s' if len(picked) != 1 else ''}.")
            return
        for name in sorted({name for name, _ in picked}):
            tctx = app.contexts[name]
            with tctx.lock():
                n += app.plugins[name].clear_alerts(tctx, [a["id"] for tool, a in picked if tool == name])
        self.show()
        if n:
            self.ctx.message(f"Cleared {n} alert{'s' if n != 1 else ''}.", "good")
        else:
            self.ctx.message("Nothing to clear: it had already gone.")

    def sent_to(self):
        """Where alerts go: the webhook's host, from better-unas.conf."""
        from .suite import home_of
        try:
            return N.sent_to(U.core_settings(home_of(self.ctx.app)))
        except Exception:
            return None

    def show(self):
        app = self.ctx.app
        found = []
        for name, mod in app.plugins.items():
            tctx = app.contexts[name]
            try:
                alerts = tctx.run_slow(lambda: mod.alerts(tctx), f"Reading {name}")
                problems = P.check_alerts(alerts)
            except Exception as e:
                alerts, problems = [], [f"{type(e).__name__}: {e}"]
            if problems:
                found.append((name, {"level": "error", "active": True, "since": "",
                                     "message": "; ".join(problems), "id": "plugin"}))
                continue
            found += [(name, a) for a in alerts]

        def newest(na):
            a = na[1]
            t = parse_time(a.get("since") if a["active"] else (a.get("resolved") or a.get("since")))
            return t.timestamp() if t else float("inf")

        found.sort(key=newest, reverse=True)
        found.sort(key=lambda na: not na[1]["active"])
        self.alerts = found
        rows = []
        for name, a in found:
            tone = self.LEVEL_TONE[a["level"]]
            if a["active"]:
                rows.append([(a["level"], tone), name, short(a["since"]), ("active", tone),
                             one_line(a["message"])])
            else:
                rows.append([(a["level"], "dim"), (name, "dim"), (short(a["since"]), "dim"),
                             (short(a.get("resolved")) or "resolved", "good"),
                             (one_line(a["message"]), "dim")])
        self.table.set_rows(rows)

    def render(self, canvas):
        active = sum(1 for _, a in self.alerts if a["active"])
        canvas.text(0, 0, f"{active} active · {len(self.alerts) - active} recent",
                    "bad" if active else "dim", bold=bool(active))
        host = self.sent_to()
        label, value = "Sent to: ", host or "no webhook set"
        room = max(0, canvas.width // 2 - len(label))
        value = W.fit(value, room)
        x = canvas.width - len(label) - len(value)
        canvas.styled(0, x, label, "label")
        canvas.styled(0, x + len(label), value, "value" if host else "label")
        self.table.render(canvas.sub(2, 0, canvas.height - 2, canvas.width))

    def key(self, k):
        if k == "enter" and self.alerts:
            name, a = self.alerts[self.table.index]
            tone = self.LEVEL_TONE[a["level"]] if a["active"] else "dim"
            lines = [(ln, tone) for ln in a["message"].split("\n")] + [
                     "", f"Tool:      {name}", f"Level:     {a['level']}",
                     f"Since:     {long(a['since'])}"]
            if a.get("last"):
                lines.append(f"Last sent: {long(a['last'])}")
            else:
                lines.append("Last sent: never (not picked under Send alerts for)")
            if a["active"]:
                lines.append(("Resolved:  no, still active", tone))
            elif a.get("cleared"):
                lines.append((f"Cleared:   {long(a.get('resolved'))}, by hand", "good"))
            else:
                lines.append((f"Resolved:  {long(a.get('resolved')) or 'yes'}", "good"))
            self.ctx.push(AlertDetail(self, name, a, lines))
            return True
        can = [na for na in self.alerts if self.clearable(*na)]
        if k == "c" and self.alerts and self.clearable(*self.alerts[self.table.index]):
            self.clear([self.alerts[self.table.index]])
            return True
        if k == "C" and len(can) > 1:
            if self.ctx.confirm(f"Clear all {len(can)} alerts?", ["Each comes back only if something changes."]):
                self.clear(can)
            return True
        if k == "r":
            self.show()
            return True
        return self.table.key(k)


class AlertDetail(DetailScreen):
    """One alert in full, with `c` to clear it."""

    def __init__(self, parent, name, a, lines):
        super().__init__(f"Alert {a['id']}", lines)
        self.parent, self.name, self.alert = parent, name, a

    def keys(self):
        return ([("c", "clear")] if self.parent.clearable(self.name, self.alert) else []) + super().keys()

    def key(self, k):
        if k == "c" and self.parent.clearable(self.name, self.alert):
            self.parent.clear([(self.name, self.alert)])
            if not self.parent.ctx.dry_run:
                self.parent.ctx.pop()
            return True
        return super().key(k)
