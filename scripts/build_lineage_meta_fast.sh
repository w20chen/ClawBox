#!/bin/sh
set -eu
cd "$(dirname "$0")/.."
export TMPDIR="$PWD/build"
mkdir -p "$TMPDIR"
out=$(mktemp "$TMPDIR/lineage.XXXXXX")
trap 'rm -f "$out"' EXIT
"${CC:-cc}" -O3 -std=c11 -Wall -Wextra -fPIC -shared native/lineage_meta_fast.c -o "$out"
chmod 755 "$out"
mv "$out" clawbox/cube/_lineage_meta_fast.so
