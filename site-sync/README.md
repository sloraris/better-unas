# site-sync

Keeps folders on two UNAS systems the same, in the same layout: no "Backup
of" folders, no backup format, only the same files at both places. Copying
happens over SSH, through whatever link already joins your sites.

**Not yet run on a UNAS.** Try it on [throwaway folders](#try-it-on-throwaway-folders)
first. It copies nothing until you turn `MODE` to `sync`.

> **This isn't a backup.** A deletion on one side becomes a deletion on the
> other. Turn on UniFi Drive's snapshots for the shares you sync, on both
> sides, so a file deleted by mistake can be brought back.

## How each folder is synced

A folder gets one of three rules:

| Setting | Rule |
|---|---|
| `TWO_WAY` | Changes on either side go to the other: new files, edits and deletions. For folders people use at both sites. |
| `HOME_HERE` | This UNAS has the original, and the other side follows it. New files added on the other side are copied here, once. Edits and deletions made over there aren't. |
| `HOME_THERE` | The same with the sides swapped. |

**A file changed on both sides** since the last sync is kept twice. In a
two-way folder the newer version keeps the name; with a home side, the home
side's does. The other version stays beside it as `name
(conflict_on_2026-01-31).txt`, and is copied across at the next sync.

**A file deleted on one side and edited on the other** isn't lost either: the
edited version is kept, but under a `conflict` name, so rename it if you want
it back.

**The first sync only adds.** With no earlier sync to compare with, nothing
counts as deleted. Files that differ under the same name are kept twice, as
above. Files that are the same aren't copied again.

**What is copied:** content, names, dates, permissions and links. Extended
attributes and access lists are not.

**Who owns the copies:** a file that is copied, new or edited, belongs to root
and to the group the synced folder has on that side. A UniFi Drive share gives
its people access through that group. A file only its owner may open (mode 600)
can be opened only by root once it's copied. `COPY_OWNERS=yes` copies the owner
and group *numbers* instead; use that only if each person has the same number
on both sides. Choose before a folder's first sync: turned on later, it could
change who owns the originals, so the folder stops syncing until it's `no`
again.

## What keeps files safe

- **A preview first, every time.** Before each sync, the same comparison runs
  with every change forbidden on both sides. The counts in that list decide
  what happens next.
- **A limit.** If more than `MAX_CHANGES` files (50) would be deleted or
  replaced, nothing is changed and you get an alert. A deleted folder counts
  every file in it. `better-unas site-sync show FOLDER` lists the paths, and
  `better-unas site-sync approve FOLDER` allows it once.
- **An empty side stops it.** If a folder is missing or suddenly empty on one
  side, as when a volume isn't mounted, nothing is changed.
- **Whole files only.** A file is copied under a temporary name, checked, and
  renamed into place. A copy that is cut off leaves the old file as it was;
  the next sync starts that file again and keeps the finished ones.
- **It says when it stops working:** after 3 hours of failures a warning,
  after 3 days without a finished sync an error.

Files changed in the moments between the preview and the sync aren't in the
counts.

## The two sides

site-sync is installed on both. One UNAS **starts** every sync: it has the
folder settings and the SSH key. The other only **answers**: it has
`SERVE_FOLDERS` and `SERVE_KEY`, the first one's public key.

site-sync keeps that key on one line of its own in
`/root/.ssh/authorized_keys`, tied to site-sync. The line heals like the
timer: if a firmware update or an edit removes or changes it, the next check
puts it back. Every other line in the file is left as it is. To turn the other
UNAS away, clear `SERVE_KEY`; turning the tool off or uninstalling it takes the
line out too.

With that line, the key can't open a shell or run a command. It can ask which
folders are there, count files in them, and sync them. Syncing runs in a
private view of the system that holds only the folders in `SERVE_FOLDERS`,
so nothing else on that UNAS can be seen or changed with the key.

The comparing and copying is done by [Unison](bin/README.md), a program this
folder ships as one self-contained file. Nothing is installed.

## Setting it up

1. On both: turn on SSH (UniFi Drive Settings > Management > SSH) and install
   site-sync with better-unas. Both need the same better-unas version.
2. On the one that answers: set **Allow the other UNAS** to the folders'
   full paths.
3. On the one that starts: set the **Address** and the folders. Leave **Mode**
   on `preview`. If a folder's path isn't the same on both, write
   `/path/here=/path/there`.
4. On the one that starts, run `better-unas site-sync connect`. It prints its
   key. Set **The other UNAS's key** to that on the other, and run `connect`
   again. It shows the other side's host key so you can compare it.
5. Run `better-unas site-sync sync`. In preview mode this only compares. Look
   at the counts, and at `better-unas site-sync show FOLDER`.
6. Turn **Mode** to `sync`.

A share's files are in `/volume/<id>/.srv/.unifi-drive/<share>/.data`. The id
is different on each UNAS.

### Try it on throwaway folders

Make a folder on each side that holds nothing you need, for example
`/persistent/site-sync-try/a` on one and `/persistent/site-sync-try/b` on the
other, and go through the steps with only those, as
`TWO_WAY=/persistent/site-sync-try/a=/persistent/site-sync-try/b`. Then:

- add a file on each side and sync: both sides have both
- delete one and sync: it's gone on both
- change the same file on both and sync twice: both versions are on both
- set `MAX_CHANGES=0`, delete a file and sync: it's held back until you approve
- set `SPEED_LIMIT=20`, add a file of 100 MB and sync: it takes about 40 seconds
- on the one that answers, delete the `site-sync` line from
  `/root/.ssh/authorized_keys`: it's back within 15 minutes

Then make an empty share for testing in UniFi Drive on each side, sync that,
and open the copied files from a computer as a normal user, once with
`COPY_OWNERS=no` and once with `yes`. That shows which one your shares need.

When you're done, clear the settings and delete the test folders and shares.

## Commands

```
better-unas site-sync status             # each folder's last sync, open alerts
better-unas site-sync check              # self-check, the other UNAS included
better-unas site-sync connect            # set up or test the connection
better-unas site-sync sync [FOLDER]      # sync now, due or not
better-unas site-sync sync --dry-run     # only compare
better-unas site-sync show FOLDER        # the paths in the last list of changes
better-unas site-sync approve FOLDER     # let a held sync go ahead once
```

Logs: `journalctl -t site-sync`. They and the alerts name the folder and
counts, never a file.

## Settings

Set them in the app (Settings › site-sync) or in `config` (see
[config.example](config.example)). Webhook and repeat settings are shared by
every tool, in Settings › Notifications.

Two-way folders sync every `TWO_WAY_EVERY` hours, the others once a night in
`HOME_WINDOW`. One folder syncs at a time, for at most 12 hours. Syncs wait
for jobs that need the drives to themselves (scrubs, UniFi backups, rebuilds)
and for snoozed days, but not for a routine SMART test, which lasts most of a
day.

`SPEED_LIMIT` caps site-sync's traffic, in megabits a second for each
direction. Set it on the UNAS that starts; it covers both ways. 0, the
default, is no limit.

To stop syncing a folder, take it out of the settings. Both sides keep their
files. Turning the tool off on the side that answers turns the other away.

## What it changes on the NAS

| What | Where |
|---|---|
| Timer | `site-sync.timer` every 15 minutes, plus a cron line as backup; both restored by each run if removed or changed |
| The other UNAS's key | On the UNAS that answers: one line in `/root/.ssh/authorized_keys`, restored the same way, and removed with `SERVE_KEY`, `ENABLED=no` or an uninstall |
| Its folder | `config`, `state.json`, `busy.json`, and `data/`: the SSH key, Unison's records of the last sync and the last lists of changes. Only root can read `data/` |
| Your folders | Only those in the settings, and only with `MODE=sync` |

## Not yet checked on hardware

- That Unison starts on a UNAS. It was tested in an emulator with the same
  kind of processor.
- That the UNAS kernel allows the private view (`unshare`, `mount`) the
  answering side uses.
- That the UNAS's SSH server reads `/root/.ssh/authorized_keys`, and that the
  line comes back after a firmware update.
- Whether UniFi Drive needs more than the share's group on a file before people
  can open it, such as an access list.
- How long comparing a large share takes, and how much memory.

## Tests

```
cd site-sync && python3 -m unittest discover -s tests
```

`tests/test_real.py` runs real syncs between two copies of the suite on one
Linux machine, over SSH. It is skipped unless you give it a program to run;
the file says how.
