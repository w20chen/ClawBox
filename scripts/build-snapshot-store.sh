#!/usr/bin/env bash
set -euo pipefail
ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
OUTPUT=${1:-/usr/local/lib/clawbox}
flags=()
case "${2:-direct}" in
  direct) ;;
  buffered) flags+=(-DCB_BUFFERED_RAW_RESTORE) ;;
  *) echo 'expected direct or buffered' >&2; exit 2 ;;
esac
mkdir -p "$OUTPUT"
gcc -O2 -g -std=gnu11 -Wall -Wextra -Werror -fPIC -shared "${flags[@]}" \
  "$ROOT/native/snapshot_store.c" -pthread -Wl,-l:libzstd.so.1 -Wl,-l:libnuma.so.1 \
  -o "$OUTPUT/libclawbox-snapshot.so"
gcc -O2 -g -std=gnu11 -Wall -Wextra -Werror -DCB_STORE_MAIN \
  "$ROOT/native/snapshot_store.c" -pthread -Wl,-l:libzstd.so.1 -Wl,-l:libnuma.so.1 \
  -o "$OUTPUT/clawbox-snapshot-store"
if "$OUTPUT/clawbox-snapshot-store"; then
  echo 'helper unexpectedly accepted missing arguments' >&2
  exit 1
else
  test "$?" = 2
fi
printf '%s\n' "$OUTPUT/libclawbox-snapshot.so" "$OUTPUT/clawbox-snapshot-store"
