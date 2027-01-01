# Working on Better UNAS

Small tools for UniFi's UNAS systems, run as root on people's NAS. The README explains what they do, and its "Shared
conventions" section is the rules every tool follows. This file covers how to change them.

## Start from an issue

Before changing anything, use the `plan-with-tickets` skill. Without that skill, find or open a GitHub issue for the change.
Link it in the pull request's description with `Closes #n`, or `Part of #n` if more is left to do. CI looks for the link.
Release pull requests, bots and outside contributors don't need one.

Plans, steps and status live in issues, not in this file. The [label doc](docs/agents/triage-labels.md) says what each
issue label means.

## Checks before every commit

```bash
ruff check                                        # pip install ruff==0.16.9
python3 -m unittest discover -s core/tests
for t in health-monitor scrub-repair site-sync smart-scheduler; do (cd $t && python3 -m unittest discover -s tests); done
```

- Use Python 3.13, which is what the UNAS ships. CI runs the same checks on every pull request,
  and site-sync's real syncs too, which the commands above skip.
- The tests fake the NAS, so passing them doesn't show that a change works on one. Say in the pull request whether it
  ran on a real UNAS.
- After changing a screen, regenerate the captures with `python3 docs/screens/make.py`.

## Rules

- **Python standard library and what the firmware ships.** No pip, no `apt`. The README's "Nothing to install" rule says
  when a tool may ship one self-contained program, and with what.
- **A tool's scheduled run and CLI never import the TUI, and no tool imports another.** Shared code goes in `core/lib/`. Read the
  [plugin contract](docs/plugin-contract.md) before changing how a tool and the core meet, and update it in the same
  change.
- **Fail safe.** A failed or interrupted step leaves the old files, config and state working, and says so. Test the
  failure as well as the success.
- **Only UniFi Drive's local API and read-only `psql`** for reading Drive. Never read a credential column.
- `main` is what the install command downloads and runs as root, so it must work at every commit.

## The repository is public

Nothing in it may come from a real lab: no serial numbers, addresses, host names, share paths, webhook URLs or people's
names, in code, fixtures, docs, commit messages or pull requests. Fixtures use `SERIAL1` and the like. Read the whole
diff for this before pushing.

## Branches and pull requests

- One branch per pull request, started from the latest `main`. Never push to `main`. The maintainer merges by
  squash, the only merge type the repository allows.
- The commit on `main` is the pull request's title alone, plus one co-author line GitHub adds for Claude. Don't paste commit
  messages or more co-author lines into it.
- Name a commit or pull request for the tool and what changed for its user:
  `scrub-repair: count mismatches found by UniFi's own scrubs`.

## Releases

One version covers the core and every tool, and a NAS updates only from releases.

1. Open a pull request titled `Release vX.Y.Z` that sets `VERSION` and adds the dated entry to `CHANGELOG.md`, in words
   for the person running it. Nothing else goes in it.
2. After it's merged, the maintainer publishes a GitHub release with the tag `vX.Y.Z` on `main`.
