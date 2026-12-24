# Drive risk design

**Built.** Adds a verdict per drive to health-monitor: is this drive at risk or not, and why. It replaces the separate SMART alerts with one alert per drive that can be acted on from a phone.

## Verdicts

| Verdict | Level | Meaning |
|---|---|---|
| OK | none | No open incident. |
| Watch | warning | One incident. No need to replace the drive. |
| At risk | error | The damage is continuing. Order a replacement and swap it in soon. |
| Pre-fail | error | SMART reports the drive as failing, or the array has dropped it. Replace it now. |

What the patterns mean:

| Pattern | Likely meaning | Verdict |
|---|---|---|
| A count rises once, then falls after a rewrite | Weak recording, now fixed | Watch, then Clear |
| A count rises once, then holds | A small bad spot that isn't spreading | Watch, then Clear |
| A count keeps rising after a full test | Something in the drive is getting worse | At risk |
| SMART fails, or the array drops the drive | The drive is failing, or has stopped responding properly | Pre-fail |

No verdict claims to know the cause. Clear means it looks like a one-off, not a guarantee.

## Incidents

The first sign of trouble on a drive opens an incident. Later signs join it.

**Signs:**

- a watched SMART counter rises
- the drive logs a new read error (refused commands only go to the timeline)
- the kernel reports a failed read or write
- a long test ends in a read failure
- md drops the drive
- UniFi flags the drive: a risk reason, or a state other than "optimal" or "initializing" (a new pool being built)

**The same damage counts once.** A read error on a sector that was already pending adds nothing, whoever triggered the read. The size of an incident is the largest of: the rise in S5, S197 or S198, and the number of distinct failed sectors in the kernel log.

**Finding old damage isn't new damage.** Until the first long test after the incident finishes, more bad sectors belong to the same incident. What a long test finds while it runs belongs to it too. Outside a test, a rise a day or more after the first counts as new.

### At risk

Any one of these:

- the drive has new bad sectors and 10 or more in total, old ones included (`RISE_ERROR_JUMP`)
- a count of bad sectors rises again a day or more after the incident opened, with no long test running
- a counter rises after the incident's long test finished, or within 90 days of the last incident clearing
- two long tests in a row end in a read failure

Where the bad sectors are (data, swap or system partition) is shown but doesn't change the verdict. Neither does load.

### Pre-fail

Either of these, at once and whatever the verdict was before:

- SMART's overall result is "failed"
- md drops the drive

A dropped drive can also be a loose connection, so that message says to reseat the drive first.

### Clearing

- **Watch** clears when a long test has passed since the last sign and nothing has risen for 7 days (`QUIET_DAYS`). A pass in under half the drive's own time estimate doesn't count, here or as a finished test: one drive logged a pass in under 2 hours against an estimate of 571 minutes.
- **At risk** and **Pre-fail** stay until the drive leaves the bay or they are cleared by hand.

## Messages

Plain words, easy to read on a phone, and never "you" or "I". The verdict and what it means come first, then one labelled fact per line. SMART codes stay in the timeline. Lines with nothing to say are left out.

When trouble starts:

```
Drive 7: Watch
No replacement needed at this point.

Problem: 8 new unreadable sectors
Drive health: SMART passed, no sectors replaced
Array: healthy, 2 more drives can fail safely
Activity: no jobs running, drive busy at 140 MB/s, 32 C
Next step: long test, as soon as possible
```

Follow-ups:

```
Drive 7: still Watch
UniFi reports it as at risk. No new damage.
```

```
Drive 7: still Watch
Long test passed. Clears 21 Dec if nothing new appears.
```

```
Drive 7: Clear
Long test passed. No new errors for 7 days.
```

When the damage continues:

```
Drive 7: At risk
Order a replacement.

Problem: 4 more unreadable sectors after a finished long test
Drive health: SMART passed, 4 sectors replaced
Array: healthy, 2 more drives can fail safely
Activity: no jobs running, drive mostly idle, 32 C
```

When the drive is failing, one of:

```
Drive 7: Pre-fail
Replace this drive now.

Problem: SMART reports the drive as failing
Drive health: SMART failed, no sectors replaced
Array: healthy, 2 more drives can fail safely
```

```
Drive 7: Pre-fail
The array has stopped using this drive. Reseat it; if it drops out again, replace it.

Drive health: SMART passed, no sectors replaced
Array: degraded, 6 of 7 drives working, 1 more drive can fail safely
```

When another drive in the array is at risk too:

```
Array: healthy, 2 more drives can fail safely. Drive 7 is also at risk
Replace soon: if both fail, the array has no protection left
```

A drive at risk still works, so it isn't taken off the number that can fail safely. The second line shows when the weak drives are as many as that number or more. Both lines follow the array in alerts that are already open, without sending them again.

**Sent when:** an incident opens, the verdict changes, the number of bad sectors has gone up since the last message (at most once a day), UniFi's verdict changes, a long test finishes, the incident clears. Everything else goes to the timeline only. The shared repeat setting still applies.

## Context

Saved with each sign, and shown on the `Activity` line:

- jobs running (SMART test, scrub, backup), from the busy registry and md
- the drive's read and write rate since the last check
- its temperature, and whether other drives had signs too
- a restart since the last check
- any maintenance window and its note

This is what was happening when the sign was *noticed*, to within 15 minutes, or longer if the drive was asleep.

Signs on several drives in the same check, or a rise in S199, add "possible shared cause" or "possible connection fault". They don't lower the verdict. Connection errors alone stay at Watch however many there are, and clear after 7 quiet days without a long test.

## Timeline

One file per drive in health-monitor's folder, by serial: signs, test results, scrubs, verdicts and messages, each with its time and context. The newest 500 entries are kept. Updates and a plain uninstall leave it in place.

## What it reads

All read-only, every 15 minutes. Sleeping drives are skipped.

| Source | Used for |
|---|---|
| `smartctl -n standby` | counters, overall result, error log, self-test log and progress |
| Kernel log, this boot | time and sector of failed reads and writes |
| `/sys/block` | which partition and array a sector is in, array state, I/O rate |
| UniFi Drive's local API | bay numbers, UniFi's own verdict |

## What it does

Nothing but read. smart-scheduler already starts a long test when a counter rises. Without smart-scheduler, the `Next step` line says to run one.

A swap check, a Drive health screen and markers on the Drives list were planned and dropped: UniFi covers enough of this, and the aim is fewer things to watch.

## What gets sent

Pre-fail and At risk, unless changed in Settings › Notifications. Watch shows in the Alerts tab and in `better-unas health-monitor drive <n>`.

## Stalled tests

A long test with no progress for 3 hours (longer on drives whose long test takes over 10 hours) gets its own warning, with the drive's I/O rate. It doesn't change the verdict: a busy drive can hold up a test.

## Screens

- **Home card:** the worst verdict and its drive.
- **CLI:** `better-unas health-monitor drive 7` and `better-unas health-monitor clear 7`.

## Drive 7, replayed

| What happened | Result |
|---|---|
| S197 0->8, S198 0->5 | Watch, message |
| Data array scrub finishes clean | Timeline only |
| Two long tests stop progressing | Stall warning each |
| 3 read errors in swap | Timeline only: the same sectors |
| UniFi says at risk | Message: verdict unchanged |
| Long test passes | Message, then Clear after 7 quiet days |
| Or: long test ends in a read failure | Still Watch, retest. A second failure is At risk |

## Build order

1. **Fix: scrubs UniFi starts.** health-monitor only follows md's `check`. The kernel log shows UniFi's scrub as `requested-resync`, which is md's `repair`, so its mismatches are probably never reported.
2. **Timeline, incidents, verdicts and messages.** Tested by replaying Drive 7.

## To confirm on the NAS

- `sync_action` during a UniFi scrub
- what UniFi's API reports for a flagged drive
- that reading the drive's logs every 15 minutes doesn't disturb a running test
