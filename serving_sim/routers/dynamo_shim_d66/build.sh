#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"
revision=d66ae1a4372f1cb4ecc0a696488c2a5b139ffb94
if [ ! -d .upstream/dynamo ]; then
  mkdir -p .upstream/dynamo
  git -C .upstream/dynamo init -q
  git -C .upstream/dynamo remote add origin https://github.com/ai-dynamo/dynamo.git
  git -C .upstream/dynamo fetch --depth 1 origin "$revision"
  git -C .upstream/dynamo checkout --detach FETCH_HEAD
fi
if [ "$(git -C .upstream/dynamo rev-parse HEAD)" != "$revision" ]; then
  echo 'Dynamo source revision differs from the pinned router' >&2
  exit 1
fi
patch_file="$(pwd)/patches/0001-inline-indexer.patch"
if git -C .upstream/dynamo apply --reverse --check "$patch_file" 2>/dev/null; then
  echo 'Inline indexer patch already applied'
else
  git -C .upstream/dynamo apply --check "$patch_file"
  git -C .upstream/dynamo apply "$patch_file"
fi
cargo build --release --locked -j "${BUILD_JOBS:-8}"
