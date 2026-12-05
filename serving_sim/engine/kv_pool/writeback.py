"""Eviction-synchronous Mooncake Store policy, using vLLM's native pool keys."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import torch
from vllm.config import VllmConfig
from vllm.distributed.kv_transfer.kv_connector.factory import KVConnectorFactory
from vllm.distributed.kv_transfer.kv_connector.v1.base import KVConnectorBase_V1, KVConnectorRole
from vllm.distributed.kv_transfer.kv_connector.v1.mooncake.store.connector import MooncakeStoreConnector
from vllm.distributed.kv_transfer.kv_connector.v1.mooncake.store.data import (
    MooncakeStoreConnectorMetadata, RankLocalStoreLayout,
)
from vllm.distributed.kv_transfer.kv_connector.v1.mooncake.store.scheduler import MooncakeStoreScheduler
from vllm.distributed.kv_transfer.kv_connector.v1.mooncake.store.worker import (
    MooncakeStoreWorker, _make_mooncake_group_id, MOONCAKE_NO_AVAILABLE_HANDLE,
)
from vllm.v1.core.block_pool import BlockPool
from vllm.v1.core.sched.output import SchedulerOutput
from vllm.v1.core.kv_cache_utils import get_block_hash, get_group_id
from vllm.v1.kv_cache_interface import KVCacheConfig
from vllm.v1.request import Request

Put = tuple[str, list[int], list[int], Any]


@dataclass(frozen=True)
class EvictedBlock:
    block_id: int
    # Store group (not scheduler group) and its exact prefix-chain hash.
    hashes: tuple[tuple[int, bytes], ...]


class WriteBackMetadata(MooncakeStoreConnectorMetadata):
    def __init__(self, meta: MooncakeStoreConnectorMetadata, evictions: list[EvictedBlock],
                 scheduled_tokens: dict[str, int] | None = None) -> None:
        super().__init__(meta.unfinished_request_ids, meta.preempted_req_ids)
        self.requests = meta.requests
        self.evictions = evictions
        self.scheduled_tokens = dict(scheduled_tokens or {})


class WriteBackScheduler(MooncakeStoreScheduler):
    def bind_gpu_block_pool(self, gpu_block_pool: BlockPool) -> None:
        super().bind_gpu_block_pool(gpu_block_pool)
        self._evictions: list[EvictedBlock] = []
        self._snapshot_cache: dict = {}           # one exact metadata fingerprint per physical block
        evict = gpu_block_pool._maybe_evict_cached_block
        reset = gpu_block_pool.reset_prefix_cache

        def record(block):
            snapshot = self.block_snapshot(block)
            if snapshot is not None:
                self._evictions.append(snapshot)

        def on_evict(block):
            record(block)
            return evict(block)

        def on_reset():
            # Mirror the native reset's success condition; a rejected reset evicts nothing.
            if gpu_block_pool.num_gpu_blocks - gpu_block_pool.get_num_free_blocks() == 1:
                for block in gpu_block_pool.blocks:
                    record(block)
            return reset()

        # Instance-local hooks cover allocation, explicit evict_blocks, and reset.
        gpu_block_pool._maybe_evict_cached_block = on_evict
        gpu_block_pool.reset_prefix_cache = on_reset

    def block_snapshot(self, block) -> EvictedBlock | None:
        """Every hash currently owned by a physical GPU block, in store-group space."""
        aliases = frozenset(self._gpu_block_pool.cached_block_hashes_by_block.get(block.block_id, ()))
        state = (block.block_hash, aliases)
        cached = self._snapshot_cache.get(block.block_id)
        if cached is not None and cached[0] == state:
            return cached[1]
        hashes = set(aliases)
        if block.block_hash is not None:
            hashes.add(block.block_hash)
        entries = []
        for h in sorted(hashes):
            if not isinstance(h, bytes) or len(h) <= 4:
                raise ValueError(f"write-back: malformed group hash: {h!r}")
            group = self._store_group_id_by_kv_cache_group_id.get(get_group_id(h))
            if group is None:
                raise ValueError(f"write-back: hash without a store group: {h!r}")
            entries.append((group, bytes(get_block_hash(h))))
        snapshot = EvictedBlock(block.block_id, tuple(entries)) if entries else None
        self._snapshot_cache[block.block_id] = (state, snapshot)
        return snapshot

    def _handle_boundary_state_offloads(self, offloads: dict, meta: MooncakeStoreConnectorMetadata) -> None:
        pass

    def register_finished_partial_tail(self, request: Request, block_ids: tuple[list[int], ...],
                                       partial_tail_offloads: list[tuple[int, int, int]]) -> bool:
        return False

    def _reference_save_blocks(self, meta: MooncakeStoreConnectorMetadata) -> None:
        # Keep native admission/load bookkeeping, but emit no request-driven saves or pins.
        meta.requests = [r for r in meta.requests if r.load_spec is not None and r.load_spec.can_load]
        for request in meta.requests:
            request.can_save = False

    def build_connector_meta(self, scheduler_output: SchedulerOutput) -> WriteBackMetadata:
        meta = super().build_connector_meta(scheduler_output)
        evictions, self._evictions = self._evictions, []
        return WriteBackMetadata(meta, evictions, scheduler_output.num_scheduled_tokens)

    def has_pending_push_work(self) -> bool:
        return bool(self._evictions)


class WriteBackWorker(MooncakeStoreWorker):
    def eviction_key(self, group: int, block_hash: bytes) -> str:
        """The one native key path for eviction, cleaning and pool existence checks."""
        if not 0 <= group < len(self.token_dbs):
            raise ValueError(f"write-back: unknown store group {group}")
        db = self.token_dbs[group]
        if not isinstance(db.store_layout, RankLocalStoreLayout):
            raise ValueError("write-back requires the rank-local store layout")
        return db.key_for(block_hash)

    def eviction_puts(self, evictions: list[EvictedBlock]) -> list[Put]:
        """Use the same DB key and physical-block descriptor as all native save paths."""
        puts = {}
        for block in evictions:
            for group, block_hash in block.hashes:
                key = self.eviction_key(group, block_hash)
                db = self.token_dbs[group]
                if key not in puts:
                    addr, size = db.prepare_value_for_block(block.block_id)
                    puts[key] = (key, addr, size, db.metadata)
        return list(puts.values())

    def _missing_keys(self, keys: list[str]) -> set[str]:
        if not keys:
            return set()
        exists = self.store.batch_is_exist(keys)
        if len(exists) != len(keys) or any(e not in (0, 1) for e in exists):
            raise RuntimeError(f"write-back: invalid exists result {exists!r}")
        return {k for k, e in zip(keys, exists, strict=True) if e == 0}

    def missing_puts(self, evictions: list[EvictedBlock]) -> list[Put]:
        """Native write-back descriptors missing from the pool, in stable order."""
        puts = self.eviction_puts(evictions)
        missing = self._missing_keys([p[0] for p in puts])
        return [p for p in puts if p[0] in missing]

    def missing_blocks(self, evictions: list[EvictedBlock]) -> list[EvictedBlock]:
        return self.missing_blocks_and_keys(evictions)[0]

    def missing_blocks_and_keys(self, evictions: list[EvictedBlock]) -> tuple[list[EvictedBlock], set[str]]:
        """Preserve the initial missing-key set for completion/data-progress decisions."""
        if not hasattr(self, '_block_key_cache'):
            self._block_key_cache: dict = {}       # bounded by physical GPU block IDs
        block_keys = []
        for block in evictions:
            cached = self._block_key_cache.get(block.block_id)
            if cached is None or cached[0] != block.hashes:
                cached = (block.hashes, tuple(self.eviction_key(g, h) for g, h in block.hashes))
                self._block_key_cache[block.block_id] = cached
            block_keys.append(cached[1])
        # Preserve exactly eviction_puts' first-occurrence key order, without
        # building DMA addresses/sizes for the overwhelmingly common clean keys.
        keys = list(dict.fromkeys(k for group in block_keys for k in group))
        missing = self._missing_keys(keys)
        blocks = [b for b, group in zip(evictions, block_keys, strict=True) if any(k in missing for k in group)]
        return blocks, missing

    def handle_evictions(self, meta: WriteBackMetadata) -> dict[str, int]:
        """Return key/byte counts for known pool-full failures; other errors are fatal."""
        puts = self.eviction_puts(meta.evictions)
        if not puts:
            return {}
        failed = {}
        # Fence earlier producing forwards before reading blocks; this hook runs before reuse.
        event = torch.cuda.Event()
        event.record()
        event.synchronize()
        missing = self.missing_puts(meta.evictions)
        # The simulator's binding (like the native sender) batches equal-sized objects.
        for size in sorted({sum(p[2]) for p in missing}):
            batch = [p for p in missing if sum(p[2]) == size]
            config = self.store_replicate_config
            if self.enable_group_semantics:
                if not self._supports_group_ids:
                    raise ValueError("write-back: store does not support group IDs")
                config.group_ids = [_make_mooncake_group_id(p[3], p[0].rsplit("@", 1)[-1]) for p in batch]
            result = self.store.batch_put_from_multi_buffers(
                [p[0] for p in batch], [p[1] for p in batch], [p[2] for p in batch], config,
            )
            if len(result) != len(batch) or any(r < 0 and r != MOONCAKE_NO_AVAILABLE_HANDLE for r in result):
                raise RuntimeError(f"write-back: eviction put failed: {result!r}")
            for put, code in zip(batch, result, strict=True):
                if code == MOONCAKE_NO_AVAILABLE_HANDLE:
                    failed[put[0]] = sum(put[2])
        return failed

    def wait_for_save(self, metadata: MooncakeStoreConnectorMetadata) -> None:
        if any(r.can_save for r in metadata.requests):
            raise ValueError("write-back received a compute-time save")


class WriteBackMooncakeStoreConnector(MooncakeStoreConnector):
    def __init__(self, vllm_config: VllmConfig, role: KVConnectorRole,
                 kv_cache_config: KVCacheConfig | None = None) -> None:
        # Parent hard-codes its scheduler/worker types. Initialize the shared base,
        # then substitute only these two policy implementations (no duplicate workers).
        KVConnectorBase_V1.__init__(self, vllm_config, role, kv_cache_config)
        pc = vllm_config.parallel_config
        if pc.world_size != 1 or vllm_config.kv_transfer_config.kv_role != "kv_both":
            raise ValueError("write-back currently supports world_size=1, kv_both only")
        self._validate_kv_cache_config(vllm_config, kv_cache_config)
        self.kv_role = "kv_both"
        self._capacity_only = False
        self._kv_cache_config = kv_cache_config
        self._kv_cache_events = None
        self.connector_scheduler = (WriteBackScheduler(vllm_config, kv_cache_config)
                                    if role == KVConnectorRole.SCHEDULER else None)
        self.connector_worker = (WriteBackWorker(vllm_config, kv_cache_config)
                                 if role == KVConnectorRole.WORKER else None)

    def handle_preemptions(self, kv_connector_metadata: WriteBackMetadata) -> None:
        if not isinstance(kv_connector_metadata, WriteBackMetadata):
            raise TypeError("write-back requires eviction metadata")
        self.connector_worker.handle_evictions(kv_connector_metadata)


KVConnectorFactory.register_connector(
    "WriteBackMooncakeStoreConnector", __name__, "WriteBackMooncakeStoreConnector",
)
