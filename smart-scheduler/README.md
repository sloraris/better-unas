# smart-scheduler

Scheduled extended SMART tests for a UniFi UNAS, run by UniFi Drive itself.
Part of [better-unas](../README.md).

UniFi Drive can run quick and extended SMART tests (Storage → Health Monitor →
a drive → Run Extended Test), but it has no schedule for them. This fills that
gap. Tests start through Drive's own local API, so they show up in Health
Monitor and UniFi's notifications exactly as if you had clicked the button.

It decides on its own when each drive is due, stays out of the way of scrubs,
rebuilds and busy drives, repairs its own triggers, and tells you when
something it depends on breaks.

> **Unofficial.** This uses UniFi Drive's undocumented local API. A Drive
> update could change it. The script checks its assumptions on every run and
> alerts you instead of guessing.

Tested on a UNAS Pro, UniFi OS 6.0.18, UniFi Drive 4.4.31.

## How it decides

Once an hour it reads everything from the NAS: drives, pools, scrub schedule,
SMART history and attributes. It keeps no list of drives, so added, removed
or moved drives are handled automatically.

| Drive | Next extended test |
|---|---|
| No extended test on record | Now (baseline) |
| Last test passed | 180 days later (`INTERVAL_DAYS`) |
| A watched attribute (S5/S187/S197/S198) rose since its last test | As soon as nothing is in the way |
| Last test failed, was stopped or was too short | 7 days later |

A count that stays where it is changes nothing: a drive with 14
offline-uncorrectable sectors that keeps passing its tests is on its normal
interval. Only a rise counts. If the counts rise again while the test runs,
the drive is due again. A rise is measured from the counts when this tool
started the last test. For a drive whose last test was started some other
way, it is measured from the counts at the first check without them. When several drives are due, one with a rise or a
UniFi warning goes first.

The most urgent due drive gets a test only when all of these hold:

- the time is inside `START_WINDOW` (00:00–05:00 by default), and tonight's test hasn't started yet
  (an urgent test skips this and the next rule, see below)
- no other SMART test is running
- no pool is degraded, rebuilding, resyncing or scrubbing. UniFi calls a whole pool "at risk"
  when it flags one drive; tests carry on then, as long as the kernel reports every data array
  complete and idle
- the test, at the drive's own estimated length × 1.5, would end at least 2 hours before the next scheduled scrub
- the test would stay clear of UniFi Drive's scheduled backup and replication tasks (see below)
- the drive isn't busy (more than 20 MB/s of reads and writes)
- the test would stay clear of other better-unas tools' jobs (the busy registry, below)

`python3 smart_scheduler.py status` shows each drive's last test, its next due
date and why, then the plan: the night each drive's next test will start,
assuming every test passes, and any night skipped because of a scrub or a
backup task, followed by the backup tasks it avoids. The plan
comes from `planner.py`, the same code the hourly run uses to decide whether to
start a test, so the two always agree as long as nothing on the NAS changes.

A long test that passes in under half the drive's own estimate can't have read
the whole drive. It doesn't count: it raises a warning, and the drive is
retried after `RETRY_FAILED_DAYS`, like a failed test.

Tests started outside UniFi Drive (with `smartctl` or another tool) come from
the drive's own log, for the last 60 days. The Drive page and the Calendar
show them as "outside UniFi", with a `~` because the log only gives the end to
within about an hour. One that passes in full counts like any other test, and
one that fails is reported and retried. One that was stopped or too short is
marked and changes nothing. Selective tests (`smartctl -t select`) are listed
too, and don't affect the schedule: the log doesn't say which part of the
drive they read.

### Urgent tests

A test is urgent when a watched SMART count rose since the drive's last test
(Why `warning signs`) or the last test failed and its retry is due (`retry`).
An urgent test starts on the next hourly run, day or night: it ignores
`START_WINDOW`, `MAX_STARTS_PER_NIGHT` (and doesn't use up the night's start)
and `MAX_CONCURRENT`. It still waits for a pool problem, a UniFi scrub or
backup, and `MAX_STARTS_PER_NIGHT=0` (paused). The plan books urgent tests
first, hour by hour from now.

### Other tools' jobs: the busy registry

Each run publishes this tool's windows to `busy.json` in its folder: the
running test, the planned tests and, for the next 31 days, UniFi's scrubs and
backup windows as this tool reads them (labelled "UniFi ..."). It reads the
other tools' `busy.json` files the same way and plans around their windows
by tier (docs/plugin-contract.md section 11): a routine test avoids every
other job, an urgent one only urgent, manual and UniFi jobs. A night another
tool has booked shows as skipped with its reason (`would overlap
scrub-repair scrub`). Turning the tool off or uninstalling it withdraws its
windows.

When another tool's higher-tier job needs the disks while a test is
running (an urgent scrub during a routine test), the run stops the test with
`smartctl -X`, sends an info alert and plans it again. UniFi Drive's record of
the stopped test isn't counted as a failure. A test started in UniFi Drive or
with `run-now` counts as manual and is only stopped for UniFi's own jobs,
which never ask.

### Backups and replication

UniFi Drive's own backup tasks (UniFi Cloud backups, UNAS-to-UNAS replication,
local copies) are read from Drive's task list every run, and tests are kept
clear of them the same way as scrubs. Only enabled tasks count; a task's days,
first run time and repeat interval give its upcoming runs.

A run is taken to last as long as the longest of its last 10 successful or
partial runs, or 4 hours if it has no history.

A test may not start if it could still be running `BACKUP_MARGIN_HOURS` (1 h)
before a task starts, or before that margin has passed after its estimated end.
A run already going on blocks from its real start. A task that repeats every
hour or so leaves no gap long enough for an extended test; set
`BACKUP_AVOID=no` if you'd rather let tests overlap it.

Only the schedule and timing columns are read. The access keys, secrets,
usernames and addresses stored next to them are never selected. If Drive's
tables change shape, you get a warning and tests carry on without avoiding
backups until it is fixed.

### Drive actions

`run-now <drive|serial> [quick|extended]` starts a test straight away (extended
unless you say quick), as the same account the hourly run uses. It first lists
anything in the way. A busy drive, a scrub or UniFi backup the test would run
into, or being outside `START_WINDOW` stops it unless you add `--override`. A
test already running on any drive, a degraded or resyncing pool, a drive that
can't run SMART tests, or Drive refusing the account always stops it.

`exclude` / `include <drive|serial>` add or remove a drive in `EXCLUDE_SERIALS`,
and `interval <drive|serial> <days|default>` sets or clears its entry in
`INTERVAL_OVERRIDES`. They edit `config` in place, keeping your comments. All
of these take the run lock, and `--dry-run` changes nothing.

## Install

No UniFi setup is needed. It runs as the console owner (see
[Which account it uses](#which-account-it-uses)).

Install it with [better-unas](../README.md#install): pick smart-scheduler in
the setup wizard, or later on its page in Settings or with
`better-unas install smart-scheduler`. That copies this folder to
`/persistent/better-unas/smart-scheduler/` and runs its `install.sh`, which
creates `config` from `config.example` if there's none, writes the manifest,
sets up the triggers and runs a self-check. `install.sh` is safe to re-run
at any time and never touches an existing `config`.

Then look at the Settings tab (or edit `config` by hand). Set at least a
webhook and a heartbeat URL in Settings › Notifications, where `t` tests
them. They're shared by every tool and saved in `better-unas.conf`.

## In the app

smart-scheduler adds two tabs to `better-unas` and fills in the others. The
screens read the NAS live and plan with the same code as the hourly run.
Every action takes the run lock, and with `--dry-run` nothing changes.

- **Home:** a card with tests running, the next planned test, the last
  result and the next scrub. Enter on the card opens the
  Calendar; the running test and the last result open that drive.
- **Calendar:** the core's month grid, filled from this tool's calendar
  hook (`calendar_data.py`). Each night shows the drive(s) tested or
  planned as a glyph and the drive number (`○6` planned, `✓6` passed, `✗6` failed,
  `▶6` running), `↻` marks a scrub and `⇡` a UniFi backup, with the legend
  in the grid's bottom border. Arrows move days, PgUp/PgDn months, `t`
  goes to today, `r` recalculates, and Enter explains a day: each test, why
  it's planned, and why a night was skipped. The plan runs forward until
  every drive has one test. ([capture](../docs/screens/calendar.txt))
- **Drives:** every drive's number, model, temperature, last and next test
  (✓ passed, ✗ failed, ▶ running, ○ planned, ! due now) and interval. Up to
  three markers at the far left say where a drive stands, worst first: `✗`
  its last test failed or its history can't be read, `▲` UniFi flags the
  drive itself (a risk reason, or a state other than optimal or
  initializing), `!` a watched
  SMART count rose with no clean test since, `◇` no extended test has passed
  yet (the next sets the baseline), `–` excluded. With
  the selected drive's serial and where it stands in a panel below. Enter
  opens one drive: a Schedule panel (last and next test, why: `baseline`,
  `retry`, `warning signs`, `excluded`, `default interval` or
  `drive interval`; the interval in days and its source: `default` or
  `drive`; and exclusion), a Health panel (temperature, power-on hours, attributes
  S5/S187/S197/S198/S199 with a rise since the last test marked `↑N`), and
  UniFi's test history with how long each test took.
  ([list](../docs/screens/drives.txt), [drive](../docs/screens/drive.txt))
  On the list or a drive:
  - `t` runs a test now (`e` extended, `k` quick). It shows what's in the
    way first; see [Drive actions](#drive-actions) for what can be
    overridden with a second confirm.
  - `x` excludes the drive, or includes it again.
  - `i` sets its interval in days; empty goes back to the normal rules.
- **Settings:** every setting from `settings.json`, in the same groups as
  `config`: General, intervals, when tests may start, and UniFi backups and
  replication. Values are checked as you type (including
  that the warning and old-drive intervals aren't longer than the healthy
  one), `s` saves, and `p` previews the calendar with your unsaved values.
- **Alerts:** active alerts and the last 20 resolved ones. `c` clears the
  selected alert and `C` all of them.

The setup wizard asks only for the essential settings: the three intervals
and `START_WINDOW`, after better-unas's own webhook URL and format.

`settings.json` is the settings schema: every key's type, default, allowed
values and help text. The Settings tab builds its forms from it, and
`smart_scheduler.py` reads its own defaults and rules from it too, through
better-unas's core library (`core/lib/`), never the TUI. See the
[plugin contract](../docs/plugin-contract.md).

## What it puts on the NAS

| Where | What |
|---|---|
| `/persistent/better-unas/smart-scheduler/` | the scripts, `config`, `settings.json` (every setting's default and allowed values), `state.json`, trigger templates, `manifest.sha256` |
| `/etc/systemd/system/smart-scheduler.{service,timer}` | main trigger: hourly, 10 min after boot, catches up on missed runs |
| `/etc/cron.d/smart-scheduler` | backup trigger |

Nothing else. It installs no packages and uses only what ships in the
firmware: Python 3 (a dependency of UniFi's own base packages), `smartctl`,
`psql` and systemd.

## Self-healing

- **Two triggers watch each other.** Each run checks the systemd timer and the
  cron line and restores whichever is missing or changed, from the templates in
  `/persistent`. If only one gets wiped, the other brings it back.
- **It repairs only what it owns.** It verifies its own files against
  `manifest.sha256` first. If they don't match, it doesn't self-heal; it alerts
  you until you re-run `install.sh` (or reinstall it with `i` on its page in Settings).
- **It reports what it doesn't own and never repairs it.** If `smartctl`,
  `psql`, the Drive API or the account it uses stops working, it alerts you and
  starts no tests.
- **Firmware updates are noticed.** When the firmware or Drive version changes,
  it runs a full self-check and tells you whether everything survived.
- **It respects deliberate shutdowns:**
  - If you set `DRIVE_USER` and later delete that account, that counts as "turned off on purpose": one notice, no tests, nothing recreated.
  - Turning Enabled off in Settings removes the timer and cron line when you save (it runs `install.sh`, which does that when `ENABLED=no`); turning it on puts them back. After a hand edit of `config`, the next run removes them, and `install.sh` puts them back.
  - Uninstalling (`x` on its page in Settings, or `better-unas uninstall smart-scheduler`) removes the triggers, and updates leave it off.

### What it can't heal

All triggers live in the writable `/etc` layer of the firmware. That layer has
survived firmware updates so far, but a factory reset (or an update that resets
it) would remove both triggers at once, and nothing on the NAS would ever run
the repair. **Set the heartbeat URL** (Settings › Notifications) to a dead-man's switch
([healthchecks.io](https://healthchecks.io), or an Uptime Kuma push monitor)
with a grace period of a few hours. If the pings stop for any reason, it alerts
you from outside. Recovery is then one command: `/persistent/better-unas/smart-scheduler/install.sh`
(or reinstall it with `i` on its page in Settings).

## Alerts

Set the webhook URL and format in Settings › Notifications (`text` for ntfy
and most receivers, or `json`, `slack`, `discord`, which sends embeds). These, `SEND_ALERTS`,
`ALERT_REPEAT_HOURS` and the heartbeat URLs are shared by every tool and live
in `/persistent/better-unas/better-unas.conf`; smart-scheduler reads them
from there, and from its own `config` for any key `better-unas.conf` doesn't
set.

By default nothing from smart-scheduler is sent. Tick a kind under **Send
alerts for** to get it:

- **failed or stopped SMART tests:** an extended test that failed, was stopped
  or was too short to count
- **better-unas needs attention:** the API, the account it uses, the timer or
  required tools going missing
- **good news and finished jobs:** passed tests, triggers it restored and
  firmware updates it noticed

The rest only shows in the Alerts tab and the log. An alert that was sent gets
a message when it clears by itself, not when it's cleared by hand.

An alert about a SMART test stays until a later test of that drive passes, or
until it's cleared with `c` in the Alerts tab. It starts with how the test
ended:

| Alert | What it means |
| --- | --- |
| test failed | The drive ended the test with an error. |
| test stopped | Someone or something ended it early. It says nothing about the drive's health. |
| test too short | It passed too soon to have read the whole drive, so it doesn't count. |

Alerts are deduplicated: a problem that persists repeats every 72 hours
(`ALERT_REPEAT_HOURS`), not every hour. If the webhook can't be reached, messages are kept and sent once it
is back. Everything also goes to the journal: `journalctl -t smart-scheduler`.

## Commands

Through better-unas (or `python3 smart_scheduler.py ...` in the tool folder):

```bash
better-unas smart-scheduler status            # per-drive schedule and reasons, then the plan
better-unas smart-scheduler run --dry-run     # what a run would do right now, changing nothing
better-unas smart-scheduler check             # self-check only
better-unas smart-scheduler heal              # restore triggers now
better-unas smart-scheduler run-now 3 quick   # add --override past a busy drive, scrub, backup or window
better-unas smart-scheduler exclude 3         # include 3 undoes it
better-unas smart-scheduler interval 3 30     # interval 3 default undoes it
better-unas uninstall smart-scheduler         # remove the triggers; --purge also deletes the folder
```

Tests run on any machine, no NAS needed: `python3 -m unittest discover -s tests`
in this folder.

## How it talks to UniFi Drive

| Purpose | Call (on `127.0.0.1:16080`, local only) |
|---|---|
| Drives, pools, scrub schedule | `GET /api/v2/storage` |
| SMART history | `GET /api/v2/storage/disks/{slot}/smart-tests?serial=…` with `X-UserId` |
| Start a test | `POST /api/v2/storage/disks/{slot}/smart-tests` `{"type":"extended"}` with `X-UserId` |
| Account ID | read-only lookup in UniFi OS's user database |
| Backup tasks and runs | read-only lookup of schedule and timing columns in Drive's `remote_backup_tasks` and `remote_backup_task_runs` |

These are the same calls the Drive web UI makes.

## Which account it uses

UniFi Drive runs every SMART call as a UniFi OS account, given in the
`X-UserId` header. Drive only accepts admins with Drive management rights;
anyone else gets `403 Forbidden`. A basic user won't work, and basic users
can't be local-only accounts anyway.

By default the scheduler uses the **console owner**, which always exists and
always has those rights. It reads the owner's ID from UniFi OS's own database
(read-only) on every run, so nothing needs to be created or kept in sync. The
owner's password is never read or used: as root on the NAS, the script talks to
Drive's local API directly.

To use a different admin instead (for example a local "custom administrator"
with Drive management, so you can turn the scheduler off by deleting it), set
`DRIVE_USER` to that account's username. `check` and every run confirm that
Drive accepts the account before starting anything.

UniFi doesn't record which account started a test, so tests look the same in
Health Monitor either way.
