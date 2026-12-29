#!/usr/bin/env bash
set -euo pipefail

# Prepare an official CubeSandbox v0.7.0 source checkout with the small,
# reviewable semantic TCP endpoint API used by ClawBox.  The endpoint patch is
# kept in ClawBox because commit 64102d9 is a local development commit and is
# not present in the public v0.7.0 tag.

CUBE_SOURCE_URL=${CUBE_SOURCE_URL:-https://github.com/TencentCloud/CubeSandbox.git}
CUBE_SOURCE_TAG=${CUBE_SOURCE_TAG:-v0.7.0}
SCRIPT_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
PATCH_FILE=${CUBE_ENDPOINT_PATCH:-$SCRIPT_DIR/semantic-tcp-endpoint.patch}
HAIRPIN_PATCH_FILE=${CUBE_HAIRPIN_PATCH:-$SCRIPT_DIR/hostport-hairpin.patch}
PROVENANCE_PATCH_FILE=${CUBE_PROVENANCE_PATCH:-$SCRIPT_DIR/template-image-provenance.patch}
TIER_API_PATCH_FILE=$SCRIPT_DIR/tiered-memory-api.patch
TIER_ISOLATION_PATCH_FILE=$SCRIPT_DIR/tiered-memory-isolation.patch
TIMING_PATCH_FILE=$SCRIPT_DIR/checkpoint-phase-timing.patch
CLEANUP_TIMING_PATCH_FILE=$SCRIPT_DIR/cleanup-previous-timing.patch
LINEAGE_METRICS_PATCH_FILE=$SCRIPT_DIR/lineage-phase-timing.patch
LINEAR_LINEAGE_PATCH_FILE=$SCRIPT_DIR/linear-lineage.patch
SPARSE_RECLAIM_PATCH_FILE=$SCRIPT_DIR/sparse-private-reclaim.patch
LOCAL_RETIRE_PATCH_FILE=$SCRIPT_DIR/private-layer-retirement.patch
BOUNDED_RECLAIM_PATCH_FILE=$SCRIPT_DIR/bounded-page-reclaim.patch
STARTUP_NETWORK_PATCH_FILE=$SCRIPT_DIR/startup-network-recovery.patch
DIRECT_CHECKPOINT_PATCH_FILE=$SCRIPT_DIR/cold-checkpoint-direct-write.patch
COALESCE_RECLAIM_PATCH_FILE=$SCRIPT_DIR/coalesce-bounded-page-reclaim.patch
REUSE_NO_RECLAIM_PATCH_FILE=$SCRIPT_DIR/reuse-without-forced-reclaim.patch
PRIVATE_DESTROY_PATCH_FILE=$SCRIPT_DIR/private-destroy.patch
TRACKED_LINEAGE_PATCH_FILE=$SCRIPT_DIR/tracked-lineage-reclaim.patch
TRACKED_RECLAIM_PATCH_FILE=$SCRIPT_DIR/tracked-private-reclaim.patch
ASYNC_PREFETCH_PATCH_FILE=$SCRIPT_DIR/async-uffd-prefetch.patch
KVM_COW_WRITE_PATCH_FILE=$SCRIPT_DIR/kvm-cow-write-slim.patch
ASYNC_PRIVATE_PATCH_FILE=$SCRIPT_DIR/bounded-async-private-reclaim.patch
DEVICE_PROXY_PATCH_FILE=$SCRIPT_DIR/device-restore-and-proxy-hardening.patch
LOCAL_COMPACTION_PATCH_FILE=$SCRIPT_DIR/lineage-local-compaction.patch
GUEST_ZERO_PATCH_FILE=$SCRIPT_DIR/guest-free-page-zero-override.patch
STREAM_SYNC_PATCH_FILE=$SCRIPT_DIR/snapshot-stream-sync.patch
CGROUP_TIMING_PATCH_FILE=$SCRIPT_DIR/cgroup-destroy-timing.patch
CGROUP_DRAIN_PATCH_FILE=$SCRIPT_DIR/cgroup-drain-before-reuse.patch
INCREMENTAL_PATCH_FILE=$SCRIPT_DIR/incremental-cow-snapshot.patch
PAGEMAP_FIX_REVISION_FILE=$SCRIPT_DIR/upstream-pagemap-bit61.revision
TEMPLATE_BASE_PATCH_FILE=$SCRIPT_DIR/template-base-lineage.patch
PRIORITY_PATCH_FILE=$SCRIPT_DIR/agentcgroup-priority.patch
VGIC_STATE_PATCH_FILE=$SCRIPT_DIR/vgic-state-save.patch
NETWORK_PATCH_FILE=$SCRIPT_DIR/build-network.patch
RUSTUP_URL_PATCH_FILE=$SCRIPT_DIR/builder-rustup-url.patch
BASE_REUSE_PATCH_FILE=$SCRIPT_DIR/cold-base-reuse.patch
CONTROL_TIMEOUT_PATCH_FILE=$SCRIPT_DIR/sdk-control-timeouts.patch
LIFECYCLE_TIMEOUT_PATCH_FILE=$SCRIPT_DIR/sdk-lifecycle-timeouts.patch
FILESYSTEM_TIMEOUT_PATCH_FILE=$SCRIPT_DIR/sdk-filesystem-timeouts.patch
FILESYSTEM_WATCH_PATCH_FILE=$SCRIPT_DIR/sdk-filesystem-watch-timeouts.patch
EGRESS_STARTUP_PATCH_FILE=$SCRIPT_DIR/egress-before-cubelet.patch
CREATE_TIMEOUT_PATCH_FILE=$SCRIPT_DIR/cube-api-create-timeout.patch
ENVD_INIT_RETRY_PATCH_FILE=$SCRIPT_DIR/envd-init-retry.patch
GUEST_RECONNECT_PATCH_FILE=$SCRIPT_DIR/guest-agent-reconnect.patch
GUEST_HANDSHAKE_PATCH_FILE=$SCRIPT_DIR/guest-agent-handshake-timeout.patch
GUEST_RESTORE_DEADLINE_PATCH_FILE=$SCRIPT_DIR/guest-agent-restore-deadline.patch
NUMA_MIGRATION_PATCH_FILE=$SCRIPT_DIR/numa-migration-pause.patch
CGROUP_RECLAIM_PATCH_FILE=$SCRIPT_DIR/cgroup-reuse-reclaim.patch
NETWORK_ASYNC_GC_PATCH_FILE=$SCRIPT_DIR/network-startup-async-gc.patch
IRQ_ROUTING_PATCH_FILE=$SCRIPT_DIR/irq-routing-batch.patch
IRQ_ACTIVE_PATCH_FILE=$SCRIPT_DIR/irq-routing-active-legacy.patch
NUMA_CLEAN_FILE_PATCH_FILE=$SCRIPT_DIR/numa-clean-file-and-checkpoint-summary.patch
CGROUP_BIRTH_PATCH_FILE=$SCRIPT_DIR/cgroup-birth.patch
COLD_STREAM_PATCH_FILE=$SCRIPT_DIR/cold-snapshot-streaming.patch
MEMORY_RECLAIM_PATCH_FILE=$SCRIPT_DIR/memory-snapshot-reclaim.patch
PAUSE_RECONCILE_PATCH_FILE=$SCRIPT_DIR/pause-timeout-reconciliation.patch
BASE_CACHE_PATCH_FILE=$SCRIPT_DIR/base-template-warm-cache.patch
PEER_DOMAIN_PATCH_FILE=$SCRIPT_DIR/peer-local-storage-domain.patch
CROSS_TIER_PATCH_FILE=$SCRIPT_DIR/cross-tier-managed-lineage.patch
LIFECYCLE_IDENTITY_PATCH_FILE=$SCRIPT_DIR/lifecycle-identity-query.patch
BIDIRECTIONAL_RELOCATION_PATCH_FILE=$SCRIPT_DIR/bidirectional-snapshot-relocation.patch
PAUSED_DISPATCH_PATCH_FILE=$SCRIPT_DIR/paused-snapshot-dispatch.patch
COMPRESSED_RELOCATION_PATCH_FILE=$SCRIPT_DIR/compressed-cold-relocation.patch
WARM_BLOCKS_PATCH_FILE=$SCRIPT_DIR/warm-block-cache.patch
RESTORE_RPC_PATCH_FILE=$SCRIPT_DIR/snapshot-restore-rpc-deadline.patch
PRIVATE_PAGES_PATCH_FILE=$SCRIPT_DIR/private-page-reclaim.patch
UNIFIED_PATCH_FILE=$SCRIPT_DIR/unified-snapshot.patch
UNIFIED_RAW_DIRECT_PATCH_FILE=$SCRIPT_DIR/unified-snapshot-raw-direct.patch
UNIFIED_SOURCE_FILE=$SCRIPT_DIR/unified_snapshot.rs
SOURCE_DIR=${CUBE_SOURCE_DIR:-$SCRIPT_DIR/../../.cubesandbox}
PATCHSET_STAMP=$SOURCE_DIR/.clawbox-patchset.sha256
PATCHSET_PENDING=$SOURCE_DIR/.clawbox-patchset.pending

require() {
  command -v "$1" >/dev/null || { echo "missing command: $1" >&2; exit 1; }
}

require git
require sha256sum
require awk

if [[ ${1:-} == --unified-snapshot-only && $# == 1 ]]; then
  [[ -d "$SOURCE_DIR/.git" ]] || { echo 'existing prepared CubeSandbox source required' >&2; exit 1; }
  if git -C "$SOURCE_DIR" apply --reverse --check "$ASYNC_PREFETCH_PATCH_FILE" >/dev/null 2>&1; then
    exit 0
  fi
  if ! git -C "$SOURCE_DIR" apply --reverse --check "$UNIFIED_PATCH_FILE" >/dev/null 2>&1; then
    git -C "$SOURCE_DIR" apply --check "$UNIFIED_PATCH_FILE"
    git -C "$SOURCE_DIR" apply "$UNIFIED_PATCH_FILE"
  fi
  if ! git -C "$SOURCE_DIR" apply --reverse --check "$UNIFIED_RAW_DIRECT_PATCH_FILE" >/dev/null 2>&1; then
    git -C "$SOURCE_DIR" apply --check "$UNIFIED_RAW_DIRECT_PATCH_FILE"
    git -C "$SOURCE_DIR" apply "$UNIFIED_RAW_DIRECT_PATCH_FILE"
  fi
  cp "$UNIFIED_SOURCE_FILE" "$SOURCE_DIR/hypervisor/vmm/src/unified_snapshot.rs"
  git -C "$SOURCE_DIR" apply "$ASYNC_PREFETCH_PATCH_FILE"
  git -C "$SOURCE_DIR" diff --check
  echo "unified snapshot backend prepared: $SOURCE_DIR"
  exit 0
fi

# Apply just this host fix to a selected experiment baseline. Do not upgrade
# unrelated native mechanisms or relabel its full patch-set stamp.
if [[ ${1:-} == --guest-handshake-only && $# == 1 ]]; then
  [[ -d "$SOURCE_DIR/.git" ]] || { echo "existing CubeSandbox source required: $SOURCE_DIR" >&2; exit 1; }
  if ! git -C "$SOURCE_DIR" apply --reverse --check "$GUEST_HANDSHAKE_PATCH_FILE" >/dev/null 2>&1; then
    git -C "$SOURCE_DIR" apply --reverse --check "$GUEST_RECONNECT_PATCH_FILE"
    git -C "$SOURCE_DIR" apply --check "$GUEST_HANDSHAKE_PATCH_FILE"
    git -C "$SOURCE_DIR" apply "$GUEST_HANDSHAKE_PATCH_FILE"
  fi
  if ! git -C "$SOURCE_DIR" apply --reverse --check "$GUEST_RESTORE_DEADLINE_PATCH_FILE" >/dev/null 2>&1; then
    git -C "$SOURCE_DIR" apply --check "$GUEST_RESTORE_DEADLINE_PATCH_FILE"
    git -C "$SOURCE_DIR" apply "$GUEST_RESTORE_DEADLINE_PATCH_FILE"
  fi
  git -C "$SOURCE_DIR" diff --check
  echo "guest CONNECT handshake fix prepared; other source patches retained: $SOURCE_DIR"
  exit 0
fi
(( $# == 0 )) || { echo "usage: CUBE_SOURCE_DIR=DIR bash $0 [--guest-handshake-only|--unified-snapshot-only]" >&2; exit 2; }

PRE_DESTROY_PATCH_FILES=(
  "$PATCH_FILE" "$HAIRPIN_PATCH_FILE" "$PROVENANCE_PATCH_FILE"
  "$TIER_API_PATCH_FILE" "$TIER_ISOLATION_PATCH_FILE" "$TIMING_PATCH_FILE"
  "$INCREMENTAL_PATCH_FILE" "$PAGEMAP_FIX_REVISION_FILE" "$TEMPLATE_BASE_PATCH_FILE"
  "$PRIORITY_PATCH_FILE" "$VGIC_STATE_PATCH_FILE" "$NETWORK_PATCH_FILE" "$RUSTUP_URL_PATCH_FILE"
  "$BASE_REUSE_PATCH_FILE"
  "$CONTROL_TIMEOUT_PATCH_FILE" "$LIFECYCLE_TIMEOUT_PATCH_FILE"
  "$FILESYSTEM_TIMEOUT_PATCH_FILE" "$FILESYSTEM_WATCH_PATCH_FILE"
  "$EGRESS_STARTUP_PATCH_FILE" "$CREATE_TIMEOUT_PATCH_FILE"
  "$ENVD_INIT_RETRY_PATCH_FILE"
  "$GUEST_RECONNECT_PATCH_FILE"
  "$NUMA_MIGRATION_PATCH_FILE"
  "$CGROUP_RECLAIM_PATCH_FILE"
  "$NETWORK_ASYNC_GC_PATCH_FILE"
  "$IRQ_ROUTING_PATCH_FILE"
  "$IRQ_ACTIVE_PATCH_FILE"
  "$NUMA_CLEAN_FILE_PATCH_FILE"
  "$CGROUP_BIRTH_PATCH_FILE"
  "$COLD_STREAM_PATCH_FILE"
  "$MEMORY_RECLAIM_PATCH_FILE"
  "$PAUSE_RECONCILE_PATCH_FILE"
  "$BASE_CACHE_PATCH_FILE"
  "$PEER_DOMAIN_PATCH_FILE"
  "$CROSS_TIER_PATCH_FILE"
  "$LIFECYCLE_IDENTITY_PATCH_FILE"
  "$BIDIRECTIONAL_RELOCATION_PATCH_FILE"
  "$PAUSED_DISPATCH_PATCH_FILE"
  "$COMPRESSED_RELOCATION_PATCH_FILE"
  "$WARM_BLOCKS_PATCH_FILE"
  "$RESTORE_RPC_PATCH_FILE"
  "$PRIVATE_PAGES_PATCH_FILE"
  "$GUEST_HANDSHAKE_PATCH_FILE"
  "$GUEST_RESTORE_DEADLINE_PATCH_FILE"
  "$UNIFIED_PATCH_FILE" "$UNIFIED_RAW_DIRECT_PATCH_FILE" "$UNIFIED_SOURCE_FILE"
  "$CLEANUP_TIMING_PATCH_FILE" "$STREAM_SYNC_PATCH_FILE" "$CGROUP_TIMING_PATCH_FILE"
  "$LINEAGE_METRICS_PATCH_FILE"
  "$CGROUP_DRAIN_PATCH_FILE"
  "$LINEAR_LINEAGE_PATCH_FILE"
  "$SPARSE_RECLAIM_PATCH_FILE" "$LOCAL_RETIRE_PATCH_FILE"
  "$BOUNDED_RECLAIM_PATCH_FILE" "$STARTUP_NETWORK_PATCH_FILE"
  "$DIRECT_CHECKPOINT_PATCH_FILE"
  "$COALESCE_RECLAIM_PATCH_FILE"
  "$REUSE_NO_RECLAIM_PATCH_FILE"
)
PRE_TRACKED_PATCH_FILES=("${PRE_DESTROY_PATCH_FILES[@]}" "$PRIVATE_DESTROY_PATCH_FILE")
PRE_ASYNC_PATCH_FILES=("${PRE_TRACKED_PATCH_FILES[@]}" "$TRACKED_LINEAGE_PATCH_FILE" "$TRACKED_RECLAIM_PATCH_FILE")
PRE_SLIM_PATCH_FILES=("${PRE_ASYNC_PATCH_FILES[@]}" "$ASYNC_PREFETCH_PATCH_FILE")
PRE_PRIVATE_ASYNC_PATCH_FILES=("${PRE_SLIM_PATCH_FILES[@]}" "$KVM_COW_WRITE_PATCH_FILE")
PRE_DEVICE_PROXY_PATCH_FILES=("${PRE_PRIVATE_ASYNC_PATCH_FILES[@]}" "$ASYNC_PRIVATE_PATCH_FILE")
PRE_COMPACTION_PATCH_FILES=("${PRE_DEVICE_PROXY_PATCH_FILES[@]}" "$DEVICE_PROXY_PATCH_FILE")
PRE_GUEST_ZERO_PATCH_FILES=("${PRE_COMPACTION_PATCH_FILES[@]}" "$LOCAL_COMPACTION_PATCH_FILE")
PATCH_FILES=("${PRE_GUEST_ZERO_PATCH_FILES[@]}" "$GUEST_ZERO_PATCH_FILE")
for patch_file in "${PATCH_FILES[@]}"; do
  [[ -f "$patch_file" ]] || { echo "missing CubeSandbox patch: $patch_file" >&2; exit 1; }
done
PATCHSET_DIGEST=$(
  for patch_file in "${PATCH_FILES[@]}"; do
    sha256sum "$patch_file" | awk '{print $1}'
  done | sha256sum | awk '{print $1}'
)
PATCHSET_ID="$CUBE_SOURCE_TAG $PATCHSET_DIGEST"

previous_compaction_patchset() {
  local digest
  digest=$(sha256sum "${PRE_GUEST_ZERO_PATCH_FILES[@]}" | awk '{print $1}' | sha256sum | awk '{print $1}')
  [[ "$(cat "$PATCHSET_STAMP")" == "$CUBE_SOURCE_TAG $digest" ]] && {
    git -C "$SOURCE_DIR" apply --reverse --check "$LOCAL_COMPACTION_PATCH_FILE" >/dev/null 2>&1 ||
    git -C "$SOURCE_DIR" apply --reverse --check "$GUEST_ZERO_PATCH_FILE" >/dev/null 2>&1
  }
}

previous_device_proxy_patchset() {
  local digest
  digest=$(sha256sum "${PRE_COMPACTION_PATCH_FILES[@]}" | awk '{print $1}' | sha256sum | awk '{print $1}')
  [[ "$(cat "$PATCHSET_STAMP")" == "$CUBE_SOURCE_TAG $digest" ]] &&
    git -C "$SOURCE_DIR" apply --reverse --check "$DEVICE_PROXY_PATCH_FILE" >/dev/null 2>&1
}

previous_private_async_patchset() {
  local digest
  digest=$(sha256sum "${PRE_DEVICE_PROXY_PATCH_FILES[@]}" | awk '{print $1}' | sha256sum | awk '{print $1}')
  [[ "$(cat "$PATCHSET_STAMP")" == "$CUBE_SOURCE_TAG $digest" ]] &&
    git -C "$SOURCE_DIR" apply --reverse --check "$ASYNC_PRIVATE_PATCH_FILE" >/dev/null 2>&1
}

previous_slim_patchset() {
  local digest
  digest=$(sha256sum "${PRE_PRIVATE_ASYNC_PATCH_FILES[@]}" | awk '{print $1}' | sha256sum | awk '{print $1}')
  [[ "$(cat "$PATCHSET_STAMP")" == "$CUBE_SOURCE_TAG $digest" ]] &&
    git -C "$SOURCE_DIR" apply --reverse --check "$KVM_COW_WRITE_PATCH_FILE" >/dev/null 2>&1
}

previous_async_patchset() {
  local digest
  digest=$(sha256sum "${PRE_SLIM_PATCH_FILES[@]}" | awk '{print $1}' | sha256sum | awk '{print $1}')
  [[ "$(cat "$PATCHSET_STAMP")" == "$CUBE_SOURCE_TAG $digest" ]] &&
    git -C "$SOURCE_DIR" apply --reverse --check "$ASYNC_PREFETCH_PATCH_FILE" >/dev/null 2>&1
}

previous_sync_patchset() {
  local digest
  digest=$(sha256sum "${PRE_ASYNC_PATCH_FILES[@]}" | awk '{print $1}' | sha256sum | awk '{print $1}')
  [[ "$(cat "$PATCHSET_STAMP")" == "$CUBE_SOURCE_TAG $digest" ]] &&
    cmp -s "$UNIFIED_SOURCE_FILE" "$SOURCE_DIR/hypervisor/vmm/src/unified_snapshot.rs"
}

# Upgrade earlier builds only if the installed
# restore source still matches its recorded digest. Keep unrelated edits.
previous_snapshot_patchset() {
  local installed="$SOURCE_DIR/hypervisor/vmm/src/unified_snapshot.rs" patch_file digest
  [[ -f "$installed" ]] || return 1
  digest=$(
    for patch_file in "${PRE_DESTROY_PATCH_FILES[@]}"; do
      [[ "$patch_file" == "$REUSE_NO_RECLAIM_PATCH_FILE" ]] && continue
      [[ "$patch_file" == "$COALESCE_RECLAIM_PATCH_FILE" ]] && continue
      [[ "$patch_file" == "$DIRECT_CHECKPOINT_PATCH_FILE" ]] && continue
      [[ "$patch_file" == "$BOUNDED_RECLAIM_PATCH_FILE" || "$patch_file" == "$STARTUP_NETWORK_PATCH_FILE" ]] && continue
      [[ "$patch_file" == "$SPARSE_RECLAIM_PATCH_FILE" || "$patch_file" == "$LOCAL_RETIRE_PATCH_FILE" ]] && continue
      [[ "$1" != linear && "$patch_file" == "$LINEAR_LINEAGE_PATCH_FILE" ]] && continue
      [[ "$1" != linear && "$1" != drain && "$patch_file" == "$CGROUP_DRAIN_PATCH_FILE" ]] && continue
      if [[ "$1" != linear && "$1" != drain && "$1" != lineage ]]; then
        [[ "$patch_file" == "$LINEAGE_METRICS_PATCH_FILE" ]] && continue
        [[ "$1" != timing ]] && [[ "$patch_file" == "$STREAM_SYNC_PATCH_FILE" || "$patch_file" == "$CGROUP_TIMING_PATCH_FILE" ]] && continue
        [[ "$1" == baseline && "$patch_file" == "$CLEANUP_TIMING_PATCH_FILE" ]] && continue
      fi
      [[ "$patch_file" == "$UNIFIED_SOURCE_FILE" ]] && patch_file="$installed"
      sha256sum "$patch_file" | awk '{print $1}'
    done | sha256sum | awk '{print $1}'
  )
  [[ "$(cat "$PATCHSET_STAMP")" == "$CUBE_SOURCE_TAG $digest" ]]
}

previous_unbounded_patchset() {
  local digest patch_file
  digest=$(
    for patch_file in "${PRE_DESTROY_PATCH_FILES[@]}"; do
      [[ "$patch_file" == "$REUSE_NO_RECLAIM_PATCH_FILE" ]] && continue
      [[ "$patch_file" == "$COALESCE_RECLAIM_PATCH_FILE" ]] && continue
      [[ "$patch_file" == "$DIRECT_CHECKPOINT_PATCH_FILE" ]] && continue
      [[ "$patch_file" == "$BOUNDED_RECLAIM_PATCH_FILE" || "$patch_file" == "$STARTUP_NETWORK_PATCH_FILE" ]] && continue
      sha256sum "$patch_file" | awk '{print $1}'
    done | sha256sum | awk '{print $1}'
  )
  [[ "$(cat "$PATCHSET_STAMP")" == "$CUBE_SOURCE_TAG $digest" ]]
}

previous_buffered_checkpoint_patchset() {
  local digest patch_file
  digest=$(
    for patch_file in "${PRE_DESTROY_PATCH_FILES[@]}"; do
      [[ "$patch_file" == "$REUSE_NO_RECLAIM_PATCH_FILE" ]] && continue
      [[ "$patch_file" == "$COALESCE_RECLAIM_PATCH_FILE" ]] && continue
      [[ "$patch_file" == "$DIRECT_CHECKPOINT_PATCH_FILE" ]] && continue
      sha256sum "$patch_file" | awk '{print $1}'
    done | sha256sum | awk '{print $1}'
  )
  [[ "$(cat "$PATCHSET_STAMP")" == "$CUBE_SOURCE_TAG $digest" ]]
}

previous_uncoalesced_patchset() {
  local digest patch_file
  digest=$(
    for patch_file in "${PRE_DESTROY_PATCH_FILES[@]}"; do
      [[ "$patch_file" == "$REUSE_NO_RECLAIM_PATCH_FILE" ]] && continue
      [[ "$patch_file" == "$COALESCE_RECLAIM_PATCH_FILE" ]] && continue
      sha256sum "$patch_file" | awk '{print $1}'
    done | sha256sum | awk '{print $1}'
  )
  [[ "$(cat "$PATCHSET_STAMP")" == "$CUBE_SOURCE_TAG $digest" ]]
}

previous_destroy_patchset() {
  local digest patch_file
  digest=$(
    for patch_file in "${PRE_TRACKED_PATCH_FILES[@]}"; do
      [[ "$1" != destroy && "$patch_file" == "$PRIVATE_DESTROY_PATCH_FILE" ]] && continue
      [[ "$1" == forced && "$patch_file" == "$REUSE_NO_RECLAIM_PATCH_FILE" ]] && continue
      sha256sum "$patch_file" | awk '{print $1}'
    done | sha256sum | awk '{print $1}'
  )
  [[ "$(cat "$PATCHSET_STAMP")" == "$CUBE_SOURCE_TAG $digest" ]]
}

# In a complete checkout the two unified restore patches overlap the warm
# cache patch. Check the stack in reverse order without touching user files.
check_restore_stack() (
  local scratch
  scratch=$(mktemp -d)
  trap 'rm -f "$scratch/index" "$scratch/index.lock"; rmdir "$scratch"' EXIT
  export GIT_INDEX_FILE="$scratch/index"
  git -C "$SOURCE_DIR" add -- hypervisor/vmm/src/{memory_manager,lib,warm_blocks,seccomp_filters}.rs
  if [[ -f "$SOURCE_DIR/hypervisor/vmm/src/cold_snapshot_write.rs" ]]; then
    git -C "$SOURCE_DIR" add -- hypervisor/vmm/src/cold_snapshot_write.rs
  fi
  git -C "$SOURCE_DIR" add -- hypervisor/vmm/src/{snapshot_lineage,vm,unified_snapshot}.rs
  if git -C "$SOURCE_DIR" apply --reverse --check "$GUEST_ZERO_PATCH_FILE" >/dev/null 2>&1; then
    git -C "$SOURCE_DIR" add -- agent/src/rpc.rs hypervisor/virtio-devices/src/{balloon,seccomp_filters}.rs \
      hypervisor/vmm/src/{device_manager.rs,snapshot_lineage}
    git -C "$SOURCE_DIR" apply --cached --reverse "$GUEST_ZERO_PATCH_FILE"
    git -C "$SOURCE_DIR" apply --cached --reverse --check --include=hypervisor/vmm/src/memory_manager.rs "$PRIVATE_PAGES_PATCH_FILE"
    git -C "$SOURCE_DIR" apply --reverse --check --exclude=hypervisor/vmm/src/memory_manager.rs "$PRIVATE_PAGES_PATCH_FILE"
    git -C "$SOURCE_DIR" apply --cached --reverse "$LOCAL_COMPACTION_PATCH_FILE"
  else
    git -C "$SOURCE_DIR" apply --reverse --check "$PRIVATE_PAGES_PATCH_FILE"
    if git -C "$SOURCE_DIR" apply --reverse --check "$LOCAL_COMPACTION_PATCH_FILE" >/dev/null 2>&1; then
      git -C "$SOURCE_DIR" add -- hypervisor/vmm/src/snapshot_lineage
      git -C "$SOURCE_DIR" apply --cached --reverse "$LOCAL_COMPACTION_PATCH_FILE"
    fi
  fi
  if git -C "$SOURCE_DIR" apply --cached --reverse --check "$KVM_COW_WRITE_PATCH_FILE" >/dev/null 2>&1; then
    git -C "$SOURCE_DIR" apply --cached --reverse "$KVM_COW_WRITE_PATCH_FILE"
  fi
  if git -C "$SOURCE_DIR" apply --cached --reverse --check "$ASYNC_PREFETCH_PATCH_FILE" >/dev/null 2>&1; then
    git -C "$SOURCE_DIR" apply --cached --reverse "$ASYNC_PREFETCH_PATCH_FILE"
  fi
  if git -C "$SOURCE_DIR" apply --cached --reverse --check "$DIRECT_CHECKPOINT_PATCH_FILE" >/dev/null 2>&1; then
    git -C "$SOURCE_DIR" apply --cached --reverse "$DIRECT_CHECKPOINT_PATCH_FILE"
  fi
  git -C "$SOURCE_DIR" apply --cached --reverse "$UNIFIED_RAW_DIRECT_PATCH_FILE"
  git -C "$SOURCE_DIR" apply --cached --reverse "$UNIFIED_PATCH_FILE"
  git -C "$SOURCE_DIR" apply --cached --reverse --check "$WARM_BLOCKS_PATCH_FILE"
)

apply_write_stack() {
  if ! git -C "$SOURCE_DIR" apply --reverse --check "$LOCAL_COMPACTION_PATCH_FILE" >/dev/null 2>&1 &&
     ! git -C "$SOURCE_DIR" apply --reverse --check "$KVM_COW_WRITE_PATCH_FILE" >/dev/null 2>&1; then
    git -C "$SOURCE_DIR" apply --check "$KVM_COW_WRITE_PATCH_FILE"
    git -C "$SOURCE_DIR" apply "$KVM_COW_WRITE_PATCH_FILE"
  fi
  if ! git -C "$SOURCE_DIR" apply --reverse --check "$ASYNC_PRIVATE_PATCH_FILE" >/dev/null 2>&1; then
    git -C "$SOURCE_DIR" apply --check "$ASYNC_PRIVATE_PATCH_FILE"
    git -C "$SOURCE_DIR" apply "$ASYNC_PRIVATE_PATCH_FILE"
  fi
  if ! git -C "$SOURCE_DIR" apply --reverse --check "$DEVICE_PROXY_PATCH_FILE" >/dev/null 2>&1; then
    git -C "$SOURCE_DIR" apply --check "$DEVICE_PROXY_PATCH_FILE"
    git -C "$SOURCE_DIR" apply "$DEVICE_PROXY_PATCH_FILE"
  fi
  if ! git -C "$SOURCE_DIR" apply --reverse --check "$LOCAL_COMPACTION_PATCH_FILE" >/dev/null 2>&1; then
    git -C "$SOURCE_DIR" apply --check "$LOCAL_COMPACTION_PATCH_FILE"
    git -C "$SOURCE_DIR" apply "$LOCAL_COMPACTION_PATCH_FILE"
  fi
  git -C "$SOURCE_DIR" apply --check "$GUEST_ZERO_PATCH_FILE"
  git -C "$SOURCE_DIR" apply "$GUEST_ZERO_PATCH_FILE"
}

finish_write_patch() {
  if ! git -C "$SOURCE_DIR" apply --reverse --check "$GUEST_ZERO_PATCH_FILE" >/dev/null 2>&1; then
    apply_write_stack
  fi
  git -C "$SOURCE_DIR" diff --check
  printf '%s\n' "$PATCHSET_ID" > "$PATCHSET_STAMP"
  rm -f "$PATCHSET_PENDING"
}

finish_patchset() {
  local patch_file
  if git -C "$SOURCE_DIR" apply --reverse --check "$GUEST_ZERO_PATCH_FILE" >/dev/null 2>&1 ||
     git -C "$SOURCE_DIR" apply --reverse --check "$LOCAL_COMPACTION_PATCH_FILE" >/dev/null 2>&1 ||
     git -C "$SOURCE_DIR" apply --reverse --check "$ASYNC_PREFETCH_PATCH_FILE" >/dev/null 2>&1; then
    finish_write_patch
    return
  fi
  for patch_file in "$STREAM_SYNC_PATCH_FILE" "$CGROUP_TIMING_PATCH_FILE" "$CGROUP_DRAIN_PATCH_FILE" "$CLEANUP_TIMING_PATCH_FILE" "$LINEAGE_METRICS_PATCH_FILE" "$LINEAR_LINEAGE_PATCH_FILE" "$SPARSE_RECLAIM_PATCH_FILE" "$LOCAL_RETIRE_PATCH_FILE" "$BOUNDED_RECLAIM_PATCH_FILE" "$STARTUP_NETWORK_PATCH_FILE" "$DIRECT_CHECKPOINT_PATCH_FILE" "$COALESCE_RECLAIM_PATCH_FILE" "$REUSE_NO_RECLAIM_PATCH_FILE" "$PRIVATE_DESTROY_PATCH_FILE"; do
    if [[ "$patch_file" == "$LINEAR_LINEAGE_PATCH_FILE" ]] &&
       git -C "$SOURCE_DIR" apply --reverse --check "$TRACKED_LINEAGE_PATCH_FILE" >/dev/null 2>&1; then
      continue
    fi
    if [[ "$patch_file" == "$SPARSE_RECLAIM_PATCH_FILE" ]] &&
       git -C "$SOURCE_DIR" apply --reverse --check "$TRACKED_RECLAIM_PATCH_FILE" >/dev/null 2>&1; then
      continue
    fi
    # Final destroy extends the private ownership and cleanup timing checks.
    if [[ "$patch_file" == "$CLEANUP_TIMING_PATCH_FILE" || "$patch_file" == "$LOCAL_RETIRE_PATCH_FILE" ]] &&
       git -C "$SOURCE_DIR" apply --reverse --check "$PRIVATE_DESTROY_PATCH_FILE" >/dev/null 2>&1; then
      continue
    fi
    # The final reuse change removes the synchronous cache-reclaim stage but
    # preserves process draining and limit reset. Earlier timing checks overlap.
    if [[ "$patch_file" == "$CGROUP_TIMING_PATCH_FILE" || "$patch_file" == "$CGROUP_DRAIN_PATCH_FILE" ]] &&
       git -C "$SOURCE_DIR" apply --reverse --check "$REUSE_NO_RECLAIM_PATCH_FILE" >/dev/null 2>&1; then
      continue
    fi
    # The coalescing correction extends the bounded-reclaim patch. Its
    # reverse check covers the final code, including the older cgroup hunks.
    if [[ "$patch_file" == "$BOUNDED_RECLAIM_PATCH_FILE" || "$patch_file" == "$CGROUP_TIMING_PATCH_FILE" || "$patch_file" == "$CGROUP_DRAIN_PATCH_FILE" ]] &&
       git -C "$SOURCE_DIR" apply --reverse --check "$COALESCE_RECLAIM_PATCH_FILE" >/dev/null 2>&1; then
      continue
    fi
    # Private retirement extends the cleanup timing hunks in template_ops.go.
    if [[ "$patch_file" == "$CLEANUP_TIMING_PATCH_FILE" ]] &&
       git -C "$SOURCE_DIR" apply --reverse --check "$LOCAL_RETIRE_PATCH_FILE" >/dev/null 2>&1; then
      continue
    fi
    # Bounded cache reclamation extends the drain test's memory.stat fixture.
    if [[ "$patch_file" == "$CGROUP_TIMING_PATCH_FILE" || "$patch_file" == "$CGROUP_DRAIN_PATCH_FILE" ]] &&
       git -C "$SOURCE_DIR" apply --reverse --check "$BOUNDED_RECLAIM_PATCH_FILE" >/dev/null 2>&1; then
      continue
    fi
    # Waiting for exit extends the cgroup timing code and its test fixture.
    if [[ "$patch_file" == "$CGROUP_TIMING_PATCH_FILE" ]] &&
       git -C "$SOURCE_DIR" apply --reverse --check "$CGROUP_DRAIN_PATCH_FILE" >/dev/null 2>&1; then
      continue
    fi
    if ! git -C "$SOURCE_DIR" apply --reverse --check "$patch_file" >/dev/null 2>&1; then
      git -C "$SOURCE_DIR" apply --check "$patch_file"
      git -C "$SOURCE_DIR" apply "$patch_file"
    fi
  done
  if ! git -C "$SOURCE_DIR" apply --reverse --check "$GUEST_HANDSHAKE_PATCH_FILE" >/dev/null 2>&1; then
    git -C "$SOURCE_DIR" apply --check "$GUEST_HANDSHAKE_PATCH_FILE"
    git -C "$SOURCE_DIR" apply "$GUEST_HANDSHAKE_PATCH_FILE"
  fi
  if ! git -C "$SOURCE_DIR" apply --reverse --check "$GUEST_RESTORE_DEADLINE_PATCH_FILE" >/dev/null 2>&1; then
    git -C "$SOURCE_DIR" apply --check "$GUEST_RESTORE_DEADLINE_PATCH_FILE"
    git -C "$SOURCE_DIR" apply "$GUEST_RESTORE_DEADLINE_PATCH_FILE"
  fi
  if [[ ${1:-} != restore-checked ]] && ! git -C "$SOURCE_DIR" apply --reverse --check "$UNIFIED_PATCH_FILE" >/dev/null 2>&1; then
    git -C "$SOURCE_DIR" apply --check "$UNIFIED_PATCH_FILE"
    git -C "$SOURCE_DIR" apply "$UNIFIED_PATCH_FILE"
  fi
  if ! git -C "$SOURCE_DIR" apply --reverse --check "$UNIFIED_RAW_DIRECT_PATCH_FILE" >/dev/null 2>&1; then
    git -C "$SOURCE_DIR" apply --check "$UNIFIED_RAW_DIRECT_PATCH_FILE"
    git -C "$SOURCE_DIR" apply "$UNIFIED_RAW_DIRECT_PATCH_FILE"
  fi
  cp "$UNIFIED_SOURCE_FILE" "$SOURCE_DIR/hypervisor/vmm/src/unified_snapshot.rs"
  for patch_file in "$TRACKED_LINEAGE_PATCH_FILE" "$TRACKED_RECLAIM_PATCH_FILE"; do
    if ! git -C "$SOURCE_DIR" apply --reverse --check "$patch_file" >/dev/null 2>&1; then
      git -C "$SOURCE_DIR" apply --check "$patch_file"
      git -C "$SOURCE_DIR" apply "$patch_file"
    fi
  done
  git -C "$SOURCE_DIR" apply --check "$ASYNC_PREFETCH_PATCH_FILE"
  git -C "$SOURCE_DIR" apply "$ASYNC_PREFETCH_PATCH_FILE"
  finish_write_patch
}

require_current_patchset() {
  local marker=$1
  local state=$2
  if [[ ! -f "$marker" || "$(cat "$marker")" != "$PATCHSET_ID" ]]; then
    echo "CubeSandbox source contains a different or unrecorded ClawBox patch set: $SOURCE_DIR" >&2
    echo "Refusing to reuse overlapping patched sources. Preserve this checkout and rerun with --source pointing to a new empty directory." >&2
    echo "Expected patch set: $PATCHSET_ID ($state marker: $marker)" >&2
    exit 1
  fi
}

# Cross-tier changes overlap several files touched by the peer/base-cache
# patches, so their reverse checks are not reliable once the final patch is
# present. The patchset stamp is authoritative: a complete stamp means every
# listed patch was applied, while a matching pending stamp plus a reversible
# cross-tier patch means the final patch landed before the process was
# interrupted.
if [[ -d "$SOURCE_DIR/.git" ]]; then
  if [[ -f "$PATCHSET_STAMP" ]] && {
    [[ "$(cat "$PATCHSET_STAMP")" == "$PATCHSET_ID" ]] ||
    previous_compaction_patchset || previous_device_proxy_patchset || previous_private_async_patchset || previous_slim_patchset || previous_async_patchset || previous_sync_patchset ||
    previous_destroy_patchset destroy || previous_destroy_patchset reuse || previous_destroy_patchset forced ||
    previous_uncoalesced_patchset || previous_buffered_checkpoint_patchset || previous_unbounded_patchset || previous_snapshot_patchset linear || previous_snapshot_patchset drain ||
    previous_snapshot_patchset lineage || previous_snapshot_patchset timing ||
    previous_snapshot_patchset baseline || previous_snapshot_patchset cleanup;
  }; then
    # The final compression patch overlaps cross-tier/bidirectional relocation.
    # The matching complete stamp plus final reverse check owns that sequence.
    git -C "$SOURCE_DIR" apply --reverse --check "$COMPRESSED_RELOCATION_PATCH_FILE"
    check_restore_stack
    git -C "$SOURCE_DIR" apply --reverse --check "$RESTORE_RPC_PATCH_FILE"
    git -C "$SOURCE_DIR" apply --reverse --check "$LIFECYCLE_IDENTITY_PATCH_FILE"
    git -C "$SOURCE_DIR" apply --reverse --check "$PAUSED_DISPATCH_PATCH_FILE"
    git -C "$SOURCE_DIR" diff --check
    finish_patchset restore-checked
    echo "standalone patch set already prepared: $SOURCE_DIR"
    exit 0
  fi
  if [[ -f "$PATCHSET_PENDING" ]] && [[ "$(cat "$PATCHSET_PENDING")" == "$PATCHSET_ID" ]] &&
    git -C "$SOURCE_DIR" apply --reverse --check "$CROSS_TIER_PATCH_FILE" >/dev/null 2>&1; then
    if ! git -C "$SOURCE_DIR" apply --reverse --check "$LIFECYCLE_IDENTITY_PATCH_FILE" >/dev/null 2>&1; then
      git -C "$SOURCE_DIR" apply --check "$LIFECYCLE_IDENTITY_PATCH_FILE"
      git -C "$SOURCE_DIR" apply "$LIFECYCLE_IDENTITY_PATCH_FILE"
    fi
    if ! git -C "$SOURCE_DIR" apply --reverse --check "$PAUSED_DISPATCH_PATCH_FILE" >/dev/null 2>&1; then
      git -C "$SOURCE_DIR" apply --check "$PAUSED_DISPATCH_PATCH_FILE"
      git -C "$SOURCE_DIR" apply "$PAUSED_DISPATCH_PATCH_FILE"
    fi
    if ! git -C "$SOURCE_DIR" apply --reverse --check "$COMPRESSED_RELOCATION_PATCH_FILE" >/dev/null 2>&1; then
      git -C "$SOURCE_DIR" apply --check "$COMPRESSED_RELOCATION_PATCH_FILE"
      git -C "$SOURCE_DIR" apply "$COMPRESSED_RELOCATION_PATCH_FILE"
    fi
    if ! git -C "$SOURCE_DIR" apply --reverse --check "$WARM_BLOCKS_PATCH_FILE" >/dev/null 2>&1; then
      git -C "$SOURCE_DIR" apply --check "$WARM_BLOCKS_PATCH_FILE"
      git -C "$SOURCE_DIR" apply "$WARM_BLOCKS_PATCH_FILE"
    fi
    if ! git -C "$SOURCE_DIR" apply --reverse --check "$RESTORE_RPC_PATCH_FILE" >/dev/null 2>&1; then
      git -C "$SOURCE_DIR" apply --check "$RESTORE_RPC_PATCH_FILE"
      git -C "$SOURCE_DIR" apply "$RESTORE_RPC_PATCH_FILE"
    fi
    if ! git -C "$SOURCE_DIR" apply --reverse --check "$PRIVATE_PAGES_PATCH_FILE" >/dev/null 2>&1; then
      git -C "$SOURCE_DIR" apply --check "$PRIVATE_PAGES_PATCH_FILE"
      git -C "$SOURCE_DIR" apply "$PRIVATE_PAGES_PATCH_FILE"
    fi
    git -C "$SOURCE_DIR" diff --check
    finish_patchset
    echo "standalone patch set recovered after cross-tier final patch: $SOURCE_DIR"
    exit 0
  fi
fi

apply_upstream_pagemap_fix() {
  local base_revision tip_revision fetched_tip
  local -a overlapping_files=(
    hypervisor/docs/snapshot_restore.md
    hypervisor/vm-migration/src/lib.rs
    hypervisor/vmm/src/memory_manager.rs
    hypervisor/vmm/src/pagemap_anon.rs
    hypervisor/vmm/src/soft_dirty.rs
  )
  read -r base_revision tip_revision < "$PAGEMAP_FIX_REVISION_FILE"
  [[ "$base_revision" =~ ^[0-9a-f]{40}$ && "$tip_revision" =~ ^[0-9a-f]{40}$ ]] || {
    echo "invalid upstream pagemap revision pin: $PAGEMAP_FIX_REVISION_FILE" >&2
    exit 1
  }
  if grep -q 'const PAGEMAP_FILE_BIT: u64 = 1 << 61;' \
      "$SOURCE_DIR/hypervisor/vmm/src/pagemap_anon.rs" && \
      ! grep -q 'PAGEMAP_PFN_MASK' "$SOURCE_DIR/hypervisor/vmm/src/pagemap_anon.rs"; then
    echo "upstream pagemap bit-61 fix already applied: $SOURCE_DIR"
    return
  fi

  # PR #1343 was merged after v0.7.0. Fetch its immutable merged head, verify
  # the pin, and use a three-way merge because ClawBox's earlier incremental
  # snapshot patch changes the same file on the supported v0.7.0 base.
  if git -C "$SOURCE_DIR" cat-file -e "$tip_revision^{commit}" 2>/dev/null &&
     git -C "$SOURCE_DIR" cat-file -e "$base_revision^{commit}" 2>/dev/null; then
    fetched_tip=$(git -C "$SOURCE_DIR" rev-parse "$tip_revision^{commit}")
  else
    git -C "$SOURCE_DIR" fetch --no-tags --depth=50 \
      "$CUBE_SOURCE_URL" refs/pull/1343/head
    fetched_tip=$(git -C "$SOURCE_DIR" rev-parse FETCH_HEAD)
  fi
  [[ "$fetched_tip" == "$tip_revision" ]] || {
    echo "CubeSandbox PR #1343 moved: expected $tip_revision, fetched $fetched_tip" >&2
    exit 1
  }
  git -C "$SOURCE_DIR" cat-file -e "$base_revision^{commit}"
  # Three-way apply uses the index as "ours". The preceding ClawBox patches
  # are intentionally uncommitted, so stage only the overlapping paths first.
  git -C "$SOURCE_DIR" add -- "${overlapping_files[@]}"
  git -C "$SOURCE_DIR" diff --binary --diff-filter=a "$base_revision".."$tip_revision" | \
    git -C "$SOURCE_DIR" apply --3way -
  git -C "$SOURCE_DIR" reset -- "${overlapping_files[@]}"
  git -C "$SOURCE_DIR" diff --binary --diff-filter=A "$base_revision".."$tip_revision" | \
    git -C "$SOURCE_DIR" apply -
  echo "applied upstream CubeSandbox PR #1343 pagemap bit-61 fix: $SOURCE_DIR"
}

apply_final_placement_patches() {
  local patch_file
  for patch_file in "$NUMA_CLEAN_FILE_PATCH_FILE" "$CGROUP_BIRTH_PATCH_FILE"; do
    if ! git -C "$SOURCE_DIR" apply --reverse --check "$patch_file" >/dev/null 2>&1; then
      git -C "$SOURCE_DIR" apply --check "$patch_file"
      git -C "$SOURCE_DIR" apply "$patch_file"
    fi
  done
}

apply_cold_stream_patch() {
  if ! git -C "$SOURCE_DIR" apply --reverse --check "$COLD_STREAM_PATCH_FILE" >/dev/null 2>&1; then
    git -C "$SOURCE_DIR" apply --check "$COLD_STREAM_PATCH_FILE"
    git -C "$SOURCE_DIR" apply "$COLD_STREAM_PATCH_FILE"
  fi
}

apply_memory_reclaim_patch() {
  if ! git -C "$SOURCE_DIR" apply --reverse --check "$MEMORY_RECLAIM_PATCH_FILE" >/dev/null 2>&1; then
    git -C "$SOURCE_DIR" apply --check "$MEMORY_RECLAIM_PATCH_FILE"
    git -C "$SOURCE_DIR" apply "$MEMORY_RECLAIM_PATCH_FILE"
  fi
}

apply_peer_domain_patch() {
  if ! git -C "$SOURCE_DIR" apply --reverse --check "$PEER_DOMAIN_PATCH_FILE" >/dev/null 2>&1; then
    git -C "$SOURCE_DIR" apply --check "$PEER_DOMAIN_PATCH_FILE"
    git -C "$SOURCE_DIR" apply "$PEER_DOMAIN_PATCH_FILE"
  fi
}

apply_cross_tier_patch() {
  if ! git -C "$SOURCE_DIR" apply --reverse --check "$CROSS_TIER_PATCH_FILE" >/dev/null 2>&1; then
    git -C "$SOURCE_DIR" apply --check "$CROSS_TIER_PATCH_FILE"
    git -C "$SOURCE_DIR" apply "$CROSS_TIER_PATCH_FILE"
  fi
  if ! git -C "$SOURCE_DIR" apply --reverse --check "$LIFECYCLE_IDENTITY_PATCH_FILE" >/dev/null 2>&1; then
    git -C "$SOURCE_DIR" apply --check "$LIFECYCLE_IDENTITY_PATCH_FILE"
    git -C "$SOURCE_DIR" apply "$LIFECYCLE_IDENTITY_PATCH_FILE"
  fi
  if ! git -C "$SOURCE_DIR" apply --reverse --check "$BIDIRECTIONAL_RELOCATION_PATCH_FILE" >/dev/null 2>&1; then
    git -C "$SOURCE_DIR" apply --check "$BIDIRECTIONAL_RELOCATION_PATCH_FILE"
    git -C "$SOURCE_DIR" apply "$BIDIRECTIONAL_RELOCATION_PATCH_FILE"
  fi
  if ! git -C "$SOURCE_DIR" apply --reverse --check "$PAUSED_DISPATCH_PATCH_FILE" >/dev/null 2>&1; then
    git -C "$SOURCE_DIR" apply --check "$PAUSED_DISPATCH_PATCH_FILE"
    git -C "$SOURCE_DIR" apply "$PAUSED_DISPATCH_PATCH_FILE"
  fi
  if ! git -C "$SOURCE_DIR" apply --reverse --check "$COMPRESSED_RELOCATION_PATCH_FILE" >/dev/null 2>&1; then
    git -C "$SOURCE_DIR" apply --check "$COMPRESSED_RELOCATION_PATCH_FILE"
    git -C "$SOURCE_DIR" apply "$COMPRESSED_RELOCATION_PATCH_FILE"
  fi
  if ! git -C "$SOURCE_DIR" apply --reverse --check "$WARM_BLOCKS_PATCH_FILE" >/dev/null 2>&1; then
    git -C "$SOURCE_DIR" apply --check "$WARM_BLOCKS_PATCH_FILE"
    git -C "$SOURCE_DIR" apply "$WARM_BLOCKS_PATCH_FILE"
  fi
  if ! git -C "$SOURCE_DIR" apply --reverse --check "$RESTORE_RPC_PATCH_FILE" >/dev/null 2>&1; then
    git -C "$SOURCE_DIR" apply --check "$RESTORE_RPC_PATCH_FILE"
    git -C "$SOURCE_DIR" apply "$RESTORE_RPC_PATCH_FILE"
  fi
  if ! git -C "$SOURCE_DIR" apply --reverse --check "$PRIVATE_PAGES_PATCH_FILE" >/dev/null 2>&1; then
    git -C "$SOURCE_DIR" apply --check "$PRIVATE_PAGES_PATCH_FILE"
    git -C "$SOURCE_DIR" apply "$PRIVATE_PAGES_PATCH_FILE"
  fi
}

if [[ -d "$SOURCE_DIR/.git" ]] && git -C "$SOURCE_DIR" apply --reverse --check "$PEER_DOMAIN_PATCH_FILE" >/dev/null 2>&1; then
  if [[ -f "$PATCHSET_STAMP" ]]; then
    require_current_patchset "$PATCHSET_STAMP" complete
  else
    require_current_patchset "$PATCHSET_PENDING" interrupted
  fi
  apply_cross_tier_patch
  git -C "$SOURCE_DIR" diff --check
  finish_patchset
  echo "standalone peer-domain patch set already prepared: $SOURCE_DIR"
  exit 0
fi

apply_base_cache_patch() {
  if ! git -C "$SOURCE_DIR" apply --reverse --check "$BASE_CACHE_PATCH_FILE" >/dev/null 2>&1; then
    git -C "$SOURCE_DIR" apply --check "$BASE_CACHE_PATCH_FILE"
    git -C "$SOURCE_DIR" apply "$BASE_CACHE_PATCH_FILE"
  fi
}

# This final patch changes mmap/read hunks in memory-reclaim. Check it before
# trying to reverse-check earlier, superseded contexts on a repeated build.
if [[ -d "$SOURCE_DIR/.git" ]] && git -C "$SOURCE_DIR" apply --reverse --check "$BASE_CACHE_PATCH_FILE" >/dev/null 2>&1; then
  if [[ -f "$PATCHSET_STAMP" ]]; then
    require_current_patchset "$PATCHSET_STAMP" complete
  else
    require_current_patchset "$PATCHSET_PENDING" interrupted
  fi
  git -C "$SOURCE_DIR" diff --check
  apply_peer_domain_patch
  apply_cross_tier_patch
  finish_patchset
  echo "standalone patch set already prepared: $SOURCE_DIR"
  exit 0
fi

# The final birth patch supersedes the priority patch's attachment hunk.
if [[ -d "$SOURCE_DIR/.git" ]] && git -C "$SOURCE_DIR" apply --reverse --check "$CGROUP_BIRTH_PATCH_FILE" >/dev/null 2>&1; then
  if [[ -f "$PATCHSET_STAMP" ]]; then
    require_current_patchset "$PATCHSET_STAMP" complete
  else
    require_current_patchset "$PATCHSET_PENDING" interrupted
  fi
  apply_upstream_pagemap_fix
  apply_cold_stream_patch
  apply_memory_reclaim_patch
  apply_base_cache_patch
  git -C "$SOURCE_DIR" diff --check
  apply_peer_domain_patch
  apply_cross_tier_patch
  finish_patchset
  echo "standalone patch set already prepared: $SOURCE_DIR"
  exit 0
fi

# The priority patch supersedes hunks in incremental/tier-isolation patches.
if [[ -d "$SOURCE_DIR/.git" ]] && git -C "$SOURCE_DIR" apply --reverse --check "$PRIORITY_PATCH_FILE" >/dev/null 2>&1; then
  if [[ -f "$PATCHSET_STAMP" ]]; then
    require_current_patchset "$PATCHSET_STAMP" complete
  else
    require_current_patchset "$PATCHSET_PENDING" interrupted
  fi
  if ! git -C "$SOURCE_DIR" apply --reverse --check "$VGIC_STATE_PATCH_FILE" >/dev/null 2>&1; then
    git -C "$SOURCE_DIR" apply --check "$VGIC_STATE_PATCH_FILE"
    git -C "$SOURCE_DIR" apply "$VGIC_STATE_PATCH_FILE"
  fi
  if ! git -C "$SOURCE_DIR" apply --reverse --check "$NETWORK_PATCH_FILE" >/dev/null 2>&1; then
    git -C "$SOURCE_DIR" apply --check "$NETWORK_PATCH_FILE"
    git -C "$SOURCE_DIR" apply "$NETWORK_PATCH_FILE"
  fi
  if ! git -C "$SOURCE_DIR" apply --reverse --check "$RUSTUP_URL_PATCH_FILE" >/dev/null 2>&1; then
    git -C "$SOURCE_DIR" apply --check "$RUSTUP_URL_PATCH_FILE"
    git -C "$SOURCE_DIR" apply "$RUSTUP_URL_PATCH_FILE"
  fi
  if ! git -C "$SOURCE_DIR" apply --reverse --check "$ENVD_INIT_RETRY_PATCH_FILE" >/dev/null 2>&1; then
    git -C "$SOURCE_DIR" apply --check "$ENVD_INIT_RETRY_PATCH_FILE"
    git -C "$SOURCE_DIR" apply "$ENVD_INIT_RETRY_PATCH_FILE"
  fi
  if ! git -C "$SOURCE_DIR" apply --reverse --check "$BASE_REUSE_PATCH_FILE" >/dev/null 2>&1; then
    git -C "$SOURCE_DIR" apply --check "$BASE_REUSE_PATCH_FILE"
    git -C "$SOURCE_DIR" apply "$BASE_REUSE_PATCH_FILE"
  fi
  if ! git -C "$SOURCE_DIR" apply --reverse --check "$CONTROL_TIMEOUT_PATCH_FILE" >/dev/null 2>&1; then
    git -C "$SOURCE_DIR" apply --check "$CONTROL_TIMEOUT_PATCH_FILE"
    git -C "$SOURCE_DIR" apply "$CONTROL_TIMEOUT_PATCH_FILE"
  fi
  if ! git -C "$SOURCE_DIR" apply --reverse --check "$LIFECYCLE_TIMEOUT_PATCH_FILE" >/dev/null 2>&1; then
    git -C "$SOURCE_DIR" apply --check "$LIFECYCLE_TIMEOUT_PATCH_FILE"
    git -C "$SOURCE_DIR" apply "$LIFECYCLE_TIMEOUT_PATCH_FILE"
  fi
  if ! git -C "$SOURCE_DIR" apply --reverse --check "$FILESYSTEM_TIMEOUT_PATCH_FILE" >/dev/null 2>&1; then
    git -C "$SOURCE_DIR" apply --check "$FILESYSTEM_TIMEOUT_PATCH_FILE"
    git -C "$SOURCE_DIR" apply "$FILESYSTEM_TIMEOUT_PATCH_FILE"
  fi
  if ! git -C "$SOURCE_DIR" apply --reverse --check "$FILESYSTEM_WATCH_PATCH_FILE" >/dev/null 2>&1; then
    git -C "$SOURCE_DIR" apply --check "$FILESYSTEM_WATCH_PATCH_FILE"
    git -C "$SOURCE_DIR" apply "$FILESYSTEM_WATCH_PATCH_FILE"
  fi
  if ! git -C "$SOURCE_DIR" apply --reverse --check "$EGRESS_STARTUP_PATCH_FILE" >/dev/null 2>&1; then
    git -C "$SOURCE_DIR" apply --check "$EGRESS_STARTUP_PATCH_FILE"
    git -C "$SOURCE_DIR" apply "$EGRESS_STARTUP_PATCH_FILE"
  fi
  if ! git -C "$SOURCE_DIR" apply --reverse --check "$CREATE_TIMEOUT_PATCH_FILE" >/dev/null 2>&1; then
    git -C "$SOURCE_DIR" apply --check "$CREATE_TIMEOUT_PATCH_FILE"
    git -C "$SOURCE_DIR" apply "$CREATE_TIMEOUT_PATCH_FILE"
  fi
  if ! git -C "$SOURCE_DIR" apply --reverse --check "$GUEST_RECONNECT_PATCH_FILE" >/dev/null 2>&1; then
    git -C "$SOURCE_DIR" apply --check "$GUEST_RECONNECT_PATCH_FILE"
    git -C "$SOURCE_DIR" apply "$GUEST_RECONNECT_PATCH_FILE"
  fi
  git -C "$SOURCE_DIR" diff --check
  if ! git -C "$SOURCE_DIR" apply --reverse --check "$NUMA_MIGRATION_PATCH_FILE" >/dev/null 2>&1; then
    git -C "$SOURCE_DIR" apply --check "$NUMA_MIGRATION_PATCH_FILE"
    git -C "$SOURCE_DIR" apply "$NUMA_MIGRATION_PATCH_FILE"
  fi
  if ! git -C "$SOURCE_DIR" apply --reverse --check "$CGROUP_RECLAIM_PATCH_FILE" >/dev/null 2>&1; then
    git -C "$SOURCE_DIR" apply --check "$CGROUP_RECLAIM_PATCH_FILE"
    git -C "$SOURCE_DIR" apply "$CGROUP_RECLAIM_PATCH_FILE"
  fi
  if ! git -C "$SOURCE_DIR" apply --reverse --check "$NETWORK_ASYNC_GC_PATCH_FILE" >/dev/null 2>&1; then
    git -C "$SOURCE_DIR" apply --check "$NETWORK_ASYNC_GC_PATCH_FILE"
    git -C "$SOURCE_DIR" apply "$NETWORK_ASYNC_GC_PATCH_FILE"
  fi
  if ! git -C "$SOURCE_DIR" apply --reverse --check "$IRQ_ROUTING_PATCH_FILE" >/dev/null 2>&1; then
    git -C "$SOURCE_DIR" apply --check "$IRQ_ROUTING_PATCH_FILE"
    git -C "$SOURCE_DIR" apply "$IRQ_ROUTING_PATCH_FILE"
  fi
  if ! git -C "$SOURCE_DIR" apply --reverse --check "$IRQ_ACTIVE_PATCH_FILE" >/dev/null 2>&1; then
    git -C "$SOURCE_DIR" apply --check "$IRQ_ACTIVE_PATCH_FILE"
    git -C "$SOURCE_DIR" apply "$IRQ_ACTIVE_PATCH_FILE"
  fi
  apply_final_placement_patches
  apply_upstream_pagemap_fix
  apply_cold_stream_patch
  apply_memory_reclaim_patch
  apply_base_cache_patch
  apply_peer_domain_patch
  apply_cross_tier_patch
  finish_patchset
  echo "standalone priority patch set already prepared: $SOURCE_DIR"
  exit 0
fi

[[ -f "$PATCH_FILE" ]] || { echo "missing endpoint patch: $PATCH_FILE" >&2; exit 1; }
[[ -f "$HAIRPIN_PATCH_FILE" ]] || { echo "missing hairpin patch: $HAIRPIN_PATCH_FILE" >&2; exit 1; }
[[ -f "$PROVENANCE_PATCH_FILE" ]] || { echo "missing provenance patch: $PROVENANCE_PATCH_FILE" >&2; exit 1; }
[[ -f "$TIER_API_PATCH_FILE" && -f "$TIER_ISOLATION_PATCH_FILE" ]] || { echo "missing tiered memory patches" >&2; exit 1; }
[[ -f "$TIMING_PATCH_FILE" ]] || { echo "missing checkpoint timing patch" >&2; exit 1; }
[[ -f "$INCREMENTAL_PATCH_FILE" ]] || { echo "missing incremental CoW patch" >&2; exit 1; }
[[ -f "$TEMPLATE_BASE_PATCH_FILE" ]] || { echo "missing template base lineage patch" >&2; exit 1; }

# Later patches change some endpoint hunks, so the first patch alone cannot
# recognize a fully prepared checkout. The final patch is applied last.
if [[ -d "$SOURCE_DIR/.git" ]] && { git -C "$SOURCE_DIR" apply --reverse --check "$TIMING_PATCH_FILE" >/dev/null 2>&1 || git -C "$SOURCE_DIR" apply --reverse --check "$TIER_ISOLATION_PATCH_FILE" >/dev/null 2>&1; }; then
  require_current_patchset "$PATCHSET_PENDING" interrupted
  if ! git -C "$SOURCE_DIR" apply --reverse --check "$TIMING_PATCH_FILE" >/dev/null 2>&1; then
    git -C "$SOURCE_DIR" apply --check "$TIMING_PATCH_FILE"
    git -C "$SOURCE_DIR" apply "$TIMING_PATCH_FILE"
  fi
  if ! git -C "$SOURCE_DIR" apply --reverse --check "$INCREMENTAL_PATCH_FILE" >/dev/null 2>&1; then
    git -C "$SOURCE_DIR" apply --check "$INCREMENTAL_PATCH_FILE"
    git -C "$SOURCE_DIR" apply "$INCREMENTAL_PATCH_FILE"
  fi
  if ! git -C "$SOURCE_DIR" apply --reverse --check "$TEMPLATE_BASE_PATCH_FILE" >/dev/null 2>&1; then
    git -C "$SOURCE_DIR" apply --check "$TEMPLATE_BASE_PATCH_FILE"
    git -C "$SOURCE_DIR" apply "$TEMPLATE_BASE_PATCH_FILE"
  fi
  git -C "$SOURCE_DIR" diff --check
  if ! git -C "$SOURCE_DIR" apply --reverse --check "$PRIORITY_PATCH_FILE" >/dev/null 2>&1; then
    git -C "$SOURCE_DIR" apply --check "$PRIORITY_PATCH_FILE"
    git -C "$SOURCE_DIR" apply "$PRIORITY_PATCH_FILE"
  fi
  if ! git -C "$SOURCE_DIR" apply --reverse --check "$VGIC_STATE_PATCH_FILE" >/dev/null 2>&1; then
    git -C "$SOURCE_DIR" apply --check "$VGIC_STATE_PATCH_FILE"
    git -C "$SOURCE_DIR" apply "$VGIC_STATE_PATCH_FILE"
  fi
  if ! git -C "$SOURCE_DIR" apply --reverse --check "$NETWORK_PATCH_FILE" >/dev/null 2>&1; then
    git -C "$SOURCE_DIR" apply --check "$NETWORK_PATCH_FILE"
    git -C "$SOURCE_DIR" apply "$NETWORK_PATCH_FILE"
  fi
  if ! git -C "$SOURCE_DIR" apply --reverse --check "$RUSTUP_URL_PATCH_FILE" >/dev/null 2>&1; then
    git -C "$SOURCE_DIR" apply --check "$RUSTUP_URL_PATCH_FILE"
    git -C "$SOURCE_DIR" apply "$RUSTUP_URL_PATCH_FILE"
  fi
  if ! git -C "$SOURCE_DIR" apply --reverse --check "$ENVD_INIT_RETRY_PATCH_FILE" >/dev/null 2>&1; then
    git -C "$SOURCE_DIR" apply --check "$ENVD_INIT_RETRY_PATCH_FILE"
    git -C "$SOURCE_DIR" apply "$ENVD_INIT_RETRY_PATCH_FILE"
  fi
  if ! git -C "$SOURCE_DIR" apply --reverse --check "$BASE_REUSE_PATCH_FILE" >/dev/null 2>&1; then
    git -C "$SOURCE_DIR" apply --check "$BASE_REUSE_PATCH_FILE"
    git -C "$SOURCE_DIR" apply "$BASE_REUSE_PATCH_FILE"
  fi
  if ! git -C "$SOURCE_DIR" apply --reverse --check "$CONTROL_TIMEOUT_PATCH_FILE" >/dev/null 2>&1; then
    git -C "$SOURCE_DIR" apply --check "$CONTROL_TIMEOUT_PATCH_FILE"
    git -C "$SOURCE_DIR" apply "$CONTROL_TIMEOUT_PATCH_FILE"
  fi
  if ! git -C "$SOURCE_DIR" apply --reverse --check "$LIFECYCLE_TIMEOUT_PATCH_FILE" >/dev/null 2>&1; then
    git -C "$SOURCE_DIR" apply --check "$LIFECYCLE_TIMEOUT_PATCH_FILE"
    git -C "$SOURCE_DIR" apply "$LIFECYCLE_TIMEOUT_PATCH_FILE"
  fi
  if ! git -C "$SOURCE_DIR" apply --reverse --check "$FILESYSTEM_TIMEOUT_PATCH_FILE" >/dev/null 2>&1; then
    git -C "$SOURCE_DIR" apply --check "$FILESYSTEM_TIMEOUT_PATCH_FILE"
    git -C "$SOURCE_DIR" apply "$FILESYSTEM_TIMEOUT_PATCH_FILE"
  fi
  if ! git -C "$SOURCE_DIR" apply --reverse --check "$FILESYSTEM_WATCH_PATCH_FILE" >/dev/null 2>&1; then
    git -C "$SOURCE_DIR" apply --check "$FILESYSTEM_WATCH_PATCH_FILE"
    git -C "$SOURCE_DIR" apply "$FILESYSTEM_WATCH_PATCH_FILE"
  fi
  if ! git -C "$SOURCE_DIR" apply --reverse --check "$EGRESS_STARTUP_PATCH_FILE" >/dev/null 2>&1; then
    git -C "$SOURCE_DIR" apply --check "$EGRESS_STARTUP_PATCH_FILE"
    git -C "$SOURCE_DIR" apply "$EGRESS_STARTUP_PATCH_FILE"
  fi
  if ! git -C "$SOURCE_DIR" apply --reverse --check "$CREATE_TIMEOUT_PATCH_FILE" >/dev/null 2>&1; then
    git -C "$SOURCE_DIR" apply --check "$CREATE_TIMEOUT_PATCH_FILE"
    git -C "$SOURCE_DIR" apply "$CREATE_TIMEOUT_PATCH_FILE"
  fi
  if ! git -C "$SOURCE_DIR" apply --reverse --check "$GUEST_RECONNECT_PATCH_FILE" >/dev/null 2>&1; then
    git -C "$SOURCE_DIR" apply --check "$GUEST_RECONNECT_PATCH_FILE"
    git -C "$SOURCE_DIR" apply "$GUEST_RECONNECT_PATCH_FILE"
  fi
  if ! git -C "$SOURCE_DIR" apply --reverse --check "$NUMA_MIGRATION_PATCH_FILE" >/dev/null 2>&1; then
    git -C "$SOURCE_DIR" apply --check "$NUMA_MIGRATION_PATCH_FILE"
    git -C "$SOURCE_DIR" apply "$NUMA_MIGRATION_PATCH_FILE"
  fi
  if ! git -C "$SOURCE_DIR" apply --reverse --check "$CGROUP_RECLAIM_PATCH_FILE" >/dev/null 2>&1; then
    git -C "$SOURCE_DIR" apply --check "$CGROUP_RECLAIM_PATCH_FILE"
    git -C "$SOURCE_DIR" apply "$CGROUP_RECLAIM_PATCH_FILE"
  fi
  if ! git -C "$SOURCE_DIR" apply --reverse --check "$NETWORK_ASYNC_GC_PATCH_FILE" >/dev/null 2>&1; then
    git -C "$SOURCE_DIR" apply --check "$NETWORK_ASYNC_GC_PATCH_FILE"
    git -C "$SOURCE_DIR" apply "$NETWORK_ASYNC_GC_PATCH_FILE"
  fi
  if ! git -C "$SOURCE_DIR" apply --reverse --check "$IRQ_ROUTING_PATCH_FILE" >/dev/null 2>&1; then
    git -C "$SOURCE_DIR" apply --check "$IRQ_ROUTING_PATCH_FILE"
    git -C "$SOURCE_DIR" apply "$IRQ_ROUTING_PATCH_FILE"
  fi
  if ! git -C "$SOURCE_DIR" apply --reverse --check "$IRQ_ACTIVE_PATCH_FILE" >/dev/null 2>&1; then
    git -C "$SOURCE_DIR" apply --check "$IRQ_ACTIVE_PATCH_FILE"
    git -C "$SOURCE_DIR" apply "$IRQ_ACTIVE_PATCH_FILE"
  fi
  apply_final_placement_patches
  apply_upstream_pagemap_fix
  apply_cold_stream_patch
  apply_memory_reclaim_patch
  apply_base_cache_patch
  apply_peer_domain_patch
  apply_cross_tier_patch
  finish_patchset
  echo "standalone patch set already prepared: $SOURCE_DIR"
  exit 0
fi

if [[ ! -d "$SOURCE_DIR/.git" ]]; then
  mkdir -p "$(dirname "$SOURCE_DIR")"
  git clone --branch "$CUBE_SOURCE_TAG" --depth 1 "$CUBE_SOURCE_URL" "$SOURCE_DIR"
else
  if git -C "$SOURCE_DIR" apply --reverse --check "$PATCH_FILE" >/dev/null 2>&1; then
    require_current_patchset "$PATCHSET_PENDING" interrupted
  else
    [[ -z "$(git -C "$SOURCE_DIR" status --porcelain)" ]] || {
      echo "CubeSandbox source has local changes; refusing to overwrite: $SOURCE_DIR" >&2
      exit 1
    }
    if ! git -C "$SOURCE_DIR" rev-parse --verify --quiet "refs/tags/$CUBE_SOURCE_TAG^{commit}" >/dev/null; then
      git -C "$SOURCE_DIR" fetch --depth 1 origin "refs/tags/$CUBE_SOURCE_TAG:refs/tags/$CUBE_SOURCE_TAG"
    fi
    git -C "$SOURCE_DIR" checkout --detach "$CUBE_SOURCE_TAG"
  fi
fi

printf '%s\n' "$PATCHSET_ID" > "$PATCHSET_PENDING"

apply_once() {
  local patch_file=$1
  local label=$2
  if git -C "$SOURCE_DIR" apply --reverse --check "$patch_file" >/dev/null 2>&1; then
    echo "$label patch already applied: $SOURCE_DIR"
  elif git -C "$SOURCE_DIR" apply --check "$patch_file" >/dev/null 2>&1; then
    git -C "$SOURCE_DIR" apply "$patch_file"
    echo "applied $label patch: $SOURCE_DIR"
  else
    echo "$label patch does not apply cleanly to $CUBE_SOURCE_TAG" >&2
    exit 1
  fi
}

apply_once "$PATCH_FILE" "semantic endpoint"
apply_once "$HAIRPIN_PATCH_FILE" "same-node HostPort hairpin"
apply_once "$PROVENANCE_PATCH_FILE" "template image provenance"
apply_once "$TIER_API_PATCH_FILE" "tiered snapshot API and lifecycle timing"
apply_once "$TIER_ISOLATION_PATCH_FILE" "physical memory tier isolation"
apply_once "$TIMING_PATCH_FILE" "checkpoint phase timing"
apply_once "$INCREMENTAL_PATCH_FILE" "incremental CoW RAM snapshots"
apply_once "$TEMPLATE_BASE_PATCH_FILE" "template RAM external base lineage"
apply_once "$PRIORITY_PATCH_FILE" "stable AgentCgroup priority domains"
apply_once "$VGIC_STATE_PATCH_FILE" "upstream ARM VGIC state save"
apply_once "$NETWORK_PATCH_FILE" "configurable Go build module proxy"
apply_once "$RUSTUP_URL_PATCH_FILE" "configurable rustup bootstrap URL"
apply_once "$BASE_REUSE_PATCH_FILE" "owned COLD template base references"
apply_once "$CONTROL_TIMEOUT_PATCH_FILE" "bounded SDK control RPCs"
apply_once "$LIFECYCLE_TIMEOUT_PATCH_FILE" "bounded SDK pause and resume RPCs"
apply_once "$FILESYSTEM_TIMEOUT_PATCH_FILE" "bounded native filesystem polling"
apply_once "$FILESYSTEM_WATCH_PATCH_FILE" "bounded native filesystem notifications"
apply_once "$EGRESS_STARTUP_PATCH_FILE" "egress-before-Cubelet startup ordering"
apply_once "$CREATE_TIMEOUT_PATCH_FILE" "bounded CubeAPI create request"
apply_once "$ENVD_INIT_RETRY_PATCH_FILE" "bounded guest envd initialization under load"
apply_once "$GUEST_RECONNECT_PATCH_FILE" "upstream bounded guest-agent reconnect"
apply_once "$NUMA_MIGRATION_PATCH_FILE" "paused NUMA migration with retained checkpoint dirty bits"
apply_once "$CGROUP_RECLAIM_PATCH_FILE" "reclaim file cache when returning native cgroups to Cube's reuse pool"
apply_once "$NETWORK_ASYNC_GC_PATCH_FILE" "run stale network-policy GC outside Cubelet readiness"
apply_once "$IRQ_ROUTING_PATCH_FILE" "batched and deferred interrupt routing"
apply_once "$IRQ_ACTIVE_PATCH_FILE" "activate only attached legacy IRQ routes"
apply_upstream_pagemap_fix
apply_once "$NUMA_CLEAN_FILE_PATCH_FILE" "retain shared file backing during NUMA migration and summarize checkpoint timings"
apply_once "$CGROUP_BIRTH_PATCH_FILE" "start shims in their assigned cgroup without migrating shared mappings"
apply_cold_stream_patch
apply_memory_reclaim_patch
apply_once "$BASE_CACHE_PATCH_FILE" "fixed shared-DRAM base mappings and buffered lineage reads"

apply_peer_domain_patch
apply_cross_tier_patch
apply_once "$PAUSE_RECONCILE_PATCH_FILE" "retain in-flight snapshots across control timeouts"
git -C "$SOURCE_DIR" diff --check
finish_patchset
printf '%s\n' "$SOURCE_DIR"
