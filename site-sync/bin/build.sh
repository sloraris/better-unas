#!/bin/sh
# Rebuild unison-arm64, the one program site-sync ships, from its source.
#
#   sh site-sync/bin/build.sh            builds it, says if it matches the shipped file
#   sh site-sync/bin/build.sh --replace  ...and puts it in place, with its SHA256SUMS
#   sh site-sync/bin/build.sh --host     builds one for this computer, for the tests
#
# Run it on Ubuntu 24.04 on a PC (x86-64), never on the NAS. It needs curl, make
# and, from Ubuntu's own packages, build-essential, gcc-aarch64-linux-gnu and
# libc6-dev-arm64-cross. It takes about five minutes.
#
# The sources are pinned by checksum and the work folder has a fixed name, so the
# same Ubuntu packages give the same file, byte for byte.
set -eu

UNISON=2.53.8
UNISON_SHA=d0d30ea63e09fc8edf10bd8cbab238fffc8ed510d27741d06b5caa816abd58b6
OCAML=5.4.0
OCAML_SHA=4ab55ac30d247e20f35df20a9f7596e5eb5f92fbbd0f8e3e54838bbc3edf931e

mode="${1:-}"
case "$mode" in ""|--replace|--host) ;; *) echo "Use: build.sh [--replace|--host]" >&2; exit 2 ;; esac
here="$(cd "$(dirname "$0")" && pwd)"
work=/tmp/better-unas-unison
target=aarch64-linux-gnu
jobs="$(nproc)"

if [ -e "$work" ]; then
    echo "$work already exists. Delete it first, so nothing old ends up in the build." >&2
    exit 1
fi
mkdir "$work"

fetch() {   # url, sha256, folder
    curl -fsSL -o "$work/$3.tar.gz" "$1"
    echo "$2  $work/$3.tar.gz" | sha256sum -c -
    mkdir "$work/$3"
    tar -xzf "$work/$3.tar.gz" -C "$work/$3" --strip-components=1
}
fetch "https://github.com/ocaml/ocaml/archive/refs/tags/$OCAML.tar.gz" "$OCAML_SHA" ocaml-src
fetch "https://github.com/bcpierce00/unison/archive/refs/tags/v$UNISON.tar.gz" "$UNISON_SHA" unison-src

# Unison is written in OCaml: first a compiler for this computer, then one that
# makes arm64 programs. Nothing is installed outside the work folder.
off="--disable-ocamldoc --disable-ocamltest --disable-debugger"
cd "$work/ocaml-src"
# shellcheck disable=SC2086
./configure --prefix="$work/native" $off >"$work/native.log" 2>&1
make -j"$jobs" >>"$work/native.log" 2>&1
make install >>"$work/native.log" 2>&1
PATH="$work/native/bin:$PATH"
export PATH

if [ "$mode" = --host ]; then
    cd "$work/unison-src/src"
    make tui NATIVE=true LDFLAGS=-static >"$work/unison.log" 2>&1
    echo "Built $work/unison-src/src/unison"
    exit 0
fi

mkdir "$work/cross-src"
tar -xzf "$work/ocaml-src.tar.gz" -C "$work/cross-src" --strip-components=1
cd "$work/cross-src"
# shellcheck disable=SC2086
./configure --prefix="$work/cross" --target="$target" $off TARGET_LIBDIR=/nonexistent >"$work/cross.log" 2>&1
make crossopt -j"$jobs" >>"$work/cross.log" 2>&1
make installcross >>"$work/cross.log" 2>&1

# -static: every library is inside the file, so the NAS needs none.
cd "$work/unison-src/src"
make tui NATIVE=true OCAMLOPT="$work/cross/bin/ocamlopt.opt" OCAMLC="$work/cross/bin/ocamlc.opt" \
    LDFLAGS=-static >"$work/unison.log" 2>&1
"$target-strip" -o "$work/unison-arm64" unison

if "$target-readelf" -ld "$work/unison-arm64" | grep -Eq 'INTERP|NEEDED'; then
    echo "The built file still wants a library from the system. Not using it." >&2
    exit 1
fi
if cmp -s "$work/unison-arm64" "$here/unison-arm64"; then
    echo "Same as the shipped unison-arm64."
elif [ "$mode" = --replace ]; then
    install -m 755 "$work/unison-arm64" "$here/unison-arm64"
    cp "$work/unison-src/LICENSE" "$here/LICENSE.unison"
    (cd "$here" && sha256sum unison-arm64 >SHA256SUMS)
    echo "Replaced unison-arm64: Unison $UNISON."
else
    echo "Different from the shipped unison-arm64. Compare the Ubuntu package versions in bin/README.md." >&2
    exit 1
fi
