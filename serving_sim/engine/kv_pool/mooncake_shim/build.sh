#!/usr/bin/env bash
# Build the Mooncake master shim (shim.cpp) against Mooncake v0.3.13.post1 in the Dockerfile's Ubuntu 22.04 image,
# and put libmooncake_sim.so with the shared libraries it needs beyond the host's base system in lib/ (RUNPATH
# $ORIGIN), so the host loads it without Mooncake's build packages.
#   bash serving_sim/engine/kv_pool/mooncake_shim/build.sh            (docker; ~20 min the first time, then incremental)
# The source checkout: git clone --branch v0.3.13.post1 --recurse-submodules https://github.com/kvcache-ai/Mooncake.git
# into $MOONCAKE_SRC (default ~/.cache/agent-sched-bench/mooncake-v0.3.13.post1, commit 7197358).
set -euo pipefail
SHIM=$(cd "$(dirname "$0")" && pwd)
SRC=${MOONCAKE_SRC:-$HOME/.cache/agent-sched-bench/mooncake-v0.3.13.post1}
BUILD=${MOONCAKE_BUILD:-$SRC-build}
IMAGE=asb-mooncake-build:22.04
JOBS=${JOBS:-6}
[ "$(git -C "$SRC" rev-parse HEAD)" = 719735896c86b56fabec6cf3e825fb2ea640597a ] || { echo "not v0.3.13.post1: $SRC"; exit 1; }
if ! docker image inspect "$IMAGE" >/dev/null 2>&1; then
  if [ -n "${SIM_BUILD_CORES:-}" ]; then
    [[ "$SIM_BUILD_CORES" =~ ^[1-9][0-9]*$ ]] || { echo 'SIM_BUILD_CORES must be positive' >&2; exit 2; }
    build_help=$(docker build --help)
    if [[ "$build_help" == *--resource* ]]; then
      docker build --resource cpu-period=100000 --resource "cpu-quota=$((SIM_BUILD_CORES * 100000))" -t "$IMAGE" "$SHIM"
    else
      legacy_help=$(DOCKER_BUILDKIT=0 docker build --help)
      [[ "$legacy_help" == *--cpuset-cpus* && -n "${SIM_CPUSET:-}" ]] || { echo 'Docker cannot constrain the image build CPU budget' >&2; exit 2; }
      DOCKER_BUILDKIT=0 docker build --cpuset-cpus "$SIM_CPUSET" -t "$IMAGE" "$SHIM"
    fi
  else
    docker build -t "$IMAGE" "$SHIM"
  fi
fi
mkdir -p "$BUILD" "$SHIM/lib"
CPU_ARGS=()
if [ -n "${SIM_CPUSET:-}" ]; then CPU_ARGS=(--cpuset-cpus "$SIM_CPUSET"); fi
docker run --rm "${CPU_ARGS[@]}" --user "$(id -u):$(id -g)" -e HOME=/tmp -v "$SRC":/src:ro -v "$SHIM":/shim -v "$BUILD":/build \
  $IMAGE bash -c "
set -euo pipefail
cmake -S /src -B /build -G Ninja -DCMAKE_BUILD_TYPE=Release -DCMAKE_POSITION_INDEPENDENT_CODE=ON \
  -DCMAKE_PROJECT_mooncake_INCLUDE=/shim/shim.cmake \
  -DBUILD_UNIT_TESTS=OFF -DBUILD_EXAMPLES=OFF -DBUILD_BENCHMARK=OFF -DWITH_STORE_RUST=OFF -DWITH_P2P_STORE=OFF \
  -DWITH_EP=OFF -DSTORE_USE_ETCD=OFF -DSTORE_USE_REDIS=OFF -DENABLE_DEBUG_SYMBOLS=OFF
cmake --build /build --target mooncake_sim -j $JOBS
rm -f /shim/lib/*
cp /build/libmooncake_sim.so /shim/lib/
# every shared library it loads except the C/C++ runtime the host has (glibc, libstdc++, libgcc_s)
ldd /build/libmooncake_sim.so | awk '/=> \// {print \$3}' \
  | grep -v -E '/(libc|libm|libdl|librt|libpthread|libstdc\+\+|libgcc_s)\.so|/ld-linux-(x86-64|aarch64)\.so' \
  | xargs -r -I{} cp -L {} /shim/lib/
for f in /shim/lib/*.so*; do patchelf --set-rpath '\$ORIGIN' \"\$f\"; done
"
ls -la "$SHIM/lib"
