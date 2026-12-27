# The program in this folder

`unison-arm64` is [Unison](https://github.com/bcpierce00/unison) 2.53.8, the
file synchronizer site-sync runs. It is here because the firmware has nothing
that can sync a folder changed on both sides without losing one of the
changes.

It is one self-contained file. Every library it needs is inside it, so it
runs on the UNAS's own kernel and uses nothing else on the system. It is
never copied out of this folder.

| File | What it is |
|---|---|
| `unison-arm64` | The program, for 64-bit ARM Linux |
| `SHA256SUMS` | Its checksum. site-sync compares it on every check and won't sync if it differs |
| `build.sh` | Builds it again from source |
| `LICENSE.unison` | Unison's license (GPL version 3) |

## Checking it

You don't have to trust the file. On a PC with Ubuntu 24.04:

```bash
sh site-sync/bin/build.sh
```

This downloads the two sources below, checks them against the checksums in
the script, builds the program and says whether it is the same as the one
here, byte for byte. That holds with these Ubuntu packages; other versions can
give a different file that works the same.

| Package | Version |
|---|---|
| `gcc-aarch64-linux-gnu` | 13.3.0 (`13.3.0-6ubuntu2~24.04.2`) |
| `libc6-dev-arm64-cross` | 2.39 (`2.39-0ubuntu8cross1`) |

## What is inside, and its licenses

| Part | Source | License |
|---|---|---|
| Unison 2.53.8, unchanged | [source](https://github.com/bcpierce00/unison/archive/refs/tags/v2.53.8.tar.gz) | GPL version 3 |
| OCaml 5.4.0 runtime, unchanged | [source](https://github.com/ocaml/ocaml/archive/refs/tags/5.4.0.tar.gz) | LGPL 2.1 with a linking exception |
| glibc 2.39, from Ubuntu | [source](https://launchpad.net/ubuntu/+source/glibc) | LGPL 2.1 |

site-sync starts Unison as a separate program and shares no code with it.

## Updating it

Change the version and checksum at the top of `build.sh`, run
`sh site-sync/bin/build.sh --replace`, update this page, and run the tests
with the new file (`tests/test_real.py`). Both UNAS systems need the same
version; site-sync checks that before every sync.
