# Drive risk design

**Structure agreed. Build steps 1 and 2 are written; step 3 is not.** Adds a verdict per drive to health-monitor: is this drive at risk or not, and why. It replaces the separate SMART alerts with one alert per drive that can be acted on from a phone.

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
- UniFi flags the drive

**The same damage counts once.** A read error on a sector that was already pending adds nothing, whoever triggered the read. The size of an incident is the largest of: the rise in S5, S197 or S198, and the number of distinct failed sectors in the kernel log.

**Finding old damage isn't new damage.** Until the first long test after the incident finishes, more bad sectors belong to the same incident. If no test finishes within 7 days, later rises count as new.

### At risk

Any one of these:

- the incident reaches 10 bad sectors (`RISE_ERROR_JUMP`)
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

**Sent when:** an incident opens, the verdict changes, UniFi's verdict changes, a long test finishes, the incident clears. Everything else goes to the timeline only. The shared repeat setting still applies.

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

- **By itself:** nothing but read. smart-scheduler already starts a long test when a counter rises. Without smart-scheduler, the `Next step` line says to run one.
- **Through smart-scheduler, on by default:** a short selective test about 1 GiB either side of new failed sectors. health-monitor asks for it in `areas.json` and smart-scheduler answers in its own (`core/lib/areas.py`). It starts at least 15 minutes after the error, with no test, scrub, array check or backup running. It only reads.
  - Passes: the area can be read again. The verdict stays until a long test passes.
  - Fails: the message says what can repair it: a UniFi scrub for data, an array check for swap. The area is tested once more after that array is checked, then not again.
  - A test may stop at the first bad sector, so a failure doesn't say how many there are.
- **With your confirmation:** an md check of the swap array, offered when bad sectors are in swap or can't be placed. UniFi's scrubs don't cover swap. The confirmation says that it rewrites unreadable sectors from the other drives, and that UniFi may flag the drive for the read errors. It is refused while the array is degraded or busy.

## Stalled tests

A long test with no progress for 3 hours (longer on drives whose long test takes over 10 hours) gets its own warning, with the drive's I/O rate. It doesn't change the verdict: a busy drive can hold up a test.

## Screens

- **Home card:** the worst verdict and its drive.
- **Drive health** (new, opened from the card): each drive's verdict and reasons, its timeline, and the swap check.
- **Drives list** (smart-scheduler): At risk and Pre-fail markers, when health-monitor is installed.
- **CLI:** `better-unas health-monitor drive 7` and `better-unas health-monitor clear 7`.

## Drive 7, replayed

| What happened | Result |
|---|---|
| S197 0->8, S198 0->5 | Watch, message |
| Data array scrub finishes clean | Timeline only |
| Two long tests stop progressing | Stall warning each |
| 3 read errors in swap | Timeline only: the same sectors |
| Swap check, S197 8->2 | Timeline only |
| UniFi says at risk | Message: verdict unchanged |
| Long test passes | Message, then Clear after 7 quiet days |
| Or: long test ends in a read failure | Still Watch, retest. A second failure is At risk |

## Build order

1. **Fix: scrubs UniFi starts.** health-monitor only follows md's `check`. The kernel log shows UniFi's scrub as `requested-resync`, which is md's `repair`, so its mismatches are probably never reported.
2. **Timeline, incidents, verdicts and messages.** Tested by replaying Drive 7.
3. **Drive health screen, swap check, Drives marker and CLI.**

## To confirm on the NAS

- `sync_action` during a UniFi scrub
- what UniFi's API reports for a flagged drive
- that a selective test stays inside its areas and is logged with the failing sector
- that reading the drive's logs every 15 minutes doesn't disturb a running test
