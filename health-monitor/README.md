# health-monitor

Is a drive at risk, and is an error count going up? Every 15 minutes it reads
the signals below and keeps one verdict per drive. By default only Pre-fail
and At risk are sent to the webhook. It only reads: it never starts a test or a check. The
designs are in [docs/drive-risk-design.md](../docs/drive-risk-design.md) and
[docs/health-monitor-design.md](../docs/health-monitor-design.md).

The counters, btrfs and parity checks are tested on a UNAS Pro. The drive
verdicts are not yet: they are tested against one real drive's logs.

## Drive verdicts

| Verdict | When | Alert |
|---|---|---|
| Watch | First sign of trouble | warning |
| At risk | New bad sectors on a drive with 10 or more in total, more of them on another day, after a finished long test or within 90 days of the last time, or two failed long tests in a row | error: order a replacement |
| Pre-fail | SMART's overall result is "failed", or the array dropped the drive | error: replace it now |

Signs are a rise in a watched counter, a new read error in the drive's log, a
failed request in the kernel log, a failed long test, a drive dropped by its
array, and UniFi's own warning. Reading a sector already known to be bad
again adds nothing.

UniFi's warning is a risk reason or an unusual state, and the alert says which.
A drive is "initializing" while a new pool is built, and that raises nothing.

Bad sectors a drive already had at the first check say nothing by themselves,
but they count toward the 10 once new ones turn up. What a long test finds
while it runs isn't damage from another day: it reads the whole drive, so it
may find old spots. When the count goes up under the same verdict, the alert is
updated at most once a day, and one cleared in the Alerts tab comes back.

An alert says how many more drives the array can lose, counting only the ones
it has lost. It also names the other drives that are at risk, and says so when
losing those would leave the array without protection.

Watch clears after a passed long test and `QUIET_DAYS` (7) with no new errors.
A long test that passes in under half the time the drive says it needs doesn't
count. At risk and Pre-fail stay until the drive leaves its bay or the verdict is
cleared by hand. Each drive keeps a timeline of its last 500 events in
`history/`, with what was running at the time.

A long test that makes no progress for 3 hours gets its own warning.

## What gets sent

Pick what reaches the webhook in Settings › Notifications, under **Send alerts
for**. Pre-fail and At risk are ticked at first. The rest always shows in the
Alerts tab:

- **Pre-fail**, **At risk** and **Watch:** the verdicts above. At risk includes
  the close-to-failing warning at install, and Watch a stuck long test.
- **damaged files and data errors:** btrfs errors and parity mismatches.

## What it watches

| Signal | Alert |
|---|---|
| Watched SMART counters (S5, S187, S197, S198 by default; S199 offered), error log and self-tests of every drive in a bay, the kernel log, UniFi's own warning | One verdict per drive, above. |
| btrfs device error counters, per volume | A rise in corruption errors is an error; a rise in write, read, flush or generation errors is a warning. |
| md parity checks | A check that finishes with mismatches is a warning, once per check, whether UniFi, scrub-repair or a person started it. The next clean check clears it. Swap arrays don't count: mismatches are normal there. |

btrfs alerts clear after `QUIET_DAYS` (7) with no further rise. A later rise
opens them again.

Drives that are asleep are skipped, never woken (`smartctl -n standby`).
Drives get their bay number ("Drive 3") from UniFi Drive's local API; if that
can't be read, every SATA disk counts and is named by its serial.

### At install

The first check records every counter as it stands, without alerting, except
for drives that are already close to failing. Those get a warning at install
only. Close to failing means either:

- a normalized SMART value that has fallen below 100 to within
  `PREFAIL_MARGIN` (10) of the manufacturer's threshold, or
- a raw count at or above its limit: S5 100, S187 10, S197 10, S198 100.

A value still at 100 doesn't count, however close its threshold: Seagate
sets some thresholds just under the healthy value (IronWolf S10 at 97, S184
at 99), so one event fails them, and 100 means it has never happened.
Temperature attributes (S190, S194) don't count either.

Each check tests an open close-to-failing warning again and clears it once
the drive no longer meets the rule. Otherwise it clears after `QUIET_DAYS`.
A drive added later gets a quiet baseline.

### Not watched

UniFi's health score, drive temperatures (only noted beside a sign), and
system temperatures and fans, and arrays that degrade. UNAS covers these already.

## Settings

Set them in the app (Settings › health-monitor) or in `config` (see
[config.example](config.example)). Webhook and repeat settings are shared by
every tool, in Settings › Notifications.

## Commands

```
better-unas health-monitor status    # the last check and open alerts
better-unas health-monitor drive 7   # a drive's verdict and timeline
better-unas health-monitor clear 7   # clear its verdict by hand
better-unas health-monitor check     # self-check: files, timer, tools, drives, btrfs, arrays
better-unas health-monitor run --dry-run
```

Logs: `journalctl -t health-monitor`.

## On the NAS

| What | How |
|---|---|
| Timer | `health-monitor.timer` every 15 minutes, plus a cron line as backup; both restored by each run if removed or changed |
| SMART | `smartctl -j -n standby -H -A -c -l xerror,error -l xselftest,selftest /dev/sdX` |
| Kernel log | `journalctl -k -b -o json`, new lines only |
| Partitions and I/O | `/sys/block/sd*/{stat,sd*/start,sd*/size,sd*/holders}` |
| Bay numbers | `GET http://127.0.0.1:16080/api/v2/storage` (read only, no account) |
| btrfs | `btrfs device stats <mount>` for each btrfs filesystem in `/proc/mounts` |
| md arrays | `/sys/block/md*/md/{array_state,degraded,sync_action,mismatch_cnt,level,raid_disks,dev-*/state}`; an array with holders or a mount that isn't in `/proc/swaps` is a data array |

Nothing is installed on the NAS and nothing is written outside this folder,
the timer and the cron line.

## Tests

```
cd health-monitor && python3 -m unittest discover -s tests
```
