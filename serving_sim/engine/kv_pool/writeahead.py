"""A fixed free-queue head, with copy completion fenced before physical reuse."""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from typing import Callable, Sequence, TYPE_CHECKING

from vllm.v1.core.kv_cache_utils import KVCacheBlock
from serving_sim.engine.kv_pool.writeback import EvictedBlock, WriteBackScheduler

if TYPE_CHECKING:
    from serving_sim.engine.kv_pool.mooncake import MooncakeStore
    from vllm.v1.core.single_type_kv_cache_manager import SingleTypeKVCacheManager


def cleaning_window(tokens: int, running: int, gdn_blocks: int, block_size: int) -> int:
    """The user's per-step compute formula; external prefix allocations are excluded."""
    if block_size <= 0 or min(tokens, running, gdn_blocks) < 0:
        raise ValueError('invalid write-ahead compute schedule')
    return 2 * ((tokens + block_size - 1) // block_size + running + gdn_blocks)


@dataclass
class InFlightBlock:
    entry: EvictedBlock
    gpu_hit: bool = False
    reused: bool = False


class WriteAhead:
    def __init__(self, part: MooncakeStore, scheduler: WriteBackScheduler, block_size: int,
                 gdn_managers: Sequence[SingleTypeKVCacheManager] = ()) -> None:
        self.part, self.scheduler = part, scheduler
        self.gpu, self.worker = scheduler._gpu_block_pool, part.w
        self.block_size = block_size
        self.window = self.window_sum = 0
        self.counts = Counter(W_steps=0, W_max=0, cleaned_blocks=0, cleaned_blocks_gpu_hits=0,
                              synchronous_fallback_blocks=0, synchronous_fallback_stall_s=0.,
                              inflight_reuse_blocks=0, cleaning_failed_keys=0, cleaning_failed_bytes=0,
                              fallback_failed_keys=0, fallback_failed_bytes=0,
                              flush_failed_keys=0, flush_failed_bytes=0)
        self.inflight: dict[int, InFlightBlock] = {}
        self.pending_reuse: dict[int, EvictedBlock] = {}
        self.cleaned: Counter = Counter()
        self.fallback_inflight: dict[object, float] = {}
        self.gdn_allocations: dict[str, set[int]] = {}
        self.gdn_request: str | None = None
        self.pin = self.gpu.touch  # explicit resident flushes only; ahead cleaning never pins
        allocate = self.gpu.get_new_blocks

        def gpu_hit(blocks):
            for block in blocks:
                self.counts['cleaned_blocks_gpu_hits'] += self.cleaned.pop(block.block_id, 0)
                state = self.inflight.get(block.block_id)
                if state is not None and not state.reused:
                    state.gpu_hit = True
            self.pin(blocks)

        def get_new_blocks(number):
            blocks = allocate(number)
            if self.gdn_request is not None:
                self.gdn_allocations.setdefault(self.gdn_request, set()).update(b.block_id for b in blocks)
            for block in blocks:
                self.cleaned.pop(block.block_id, None)
                state = self.inflight.get(block.block_id)
                if state is not None:
                    state.reused = True
                    self.pending_reuse[block.block_id] = state.entry
            return blocks

        self.gpu.touch = gpu_hit
        self.gpu.get_new_blocks = get_new_blocks
        for manager in gdn_managers:
            if manager.block_pool is not self.gpu:
                raise ValueError('write_ahead requires GDN groups in the shared physical GPU pool')
            original = manager.allocate_new_blocks

            def compute_allocate(request_id, *args, _original=original, **kwargs):
                previous = self.gdn_request
                self.gdn_request = request_id
                try:
                    return _original(request_id, *args, **kwargs)
                finally:
                    self.gdn_request = previous

            manager.allocate_new_blocks = compute_allocate

    def after_schedule(self, scheduled_tokens: dict[str, int]) -> None:
        """Check exactly the first W free-queue positions, without touching their LRU order."""
        compute = {rid: n for rid, n in scheduled_tokens.items() if n > 0}
        gdn = sum(len(self.gdn_allocations.get(rid, ())) for rid in compute)
        self.gdn_allocations.clear()
        self.window = cleaning_window(sum(compute.values()), len(compute), gdn, self.block_size)
        self.window_sum += self.window
        self.counts['W_steps'] += 1
        self.counts['W_max'] = max(self.counts['W_max'], self.window)
        queue = self.gpu.free_block_queue
        block = queue.fake_free_list_head.next_free_block
        candidates = []
        for _ in range(self.window):
            if block is queue.fake_free_list_tail:
                break
            if block is None or block.ref_cnt != 0 or block.is_null:
                raise ValueError('invalid block in write-ahead free-queue head')
            if block.block_id not in self.inflight and (block.block_hash is not None or
                    self.gpu.cached_block_hashes_by_block.get(block.block_id)):
                entry = self.scheduler.block_snapshot(block)
                if entry is not None:
                    candidates.append(entry)
            block = block.next_free_block
        selected, missing = self.worker.missing_blocks_and_keys(candidates)
        if not selected:
            return
        source_by_key = {}
        states = {}
        for entry in selected:
            for put in self.worker.eviction_puts([entry]):
                source_by_key.setdefault(put[0], entry.block_id)
            states[entry.block_id] = InFlightBlock(entry)
        initially_missing = missing & source_by_key.keys()
        self.inflight.update(states)

        def completed(copied: set[str], failed: dict[str, int]):
            copied_blocks = {source_by_key[key] for key in copied}
            for bid, state in states.items():
                if self.inflight.pop(bid) is not state:
                    raise ValueError('write-ahead copy identity changed while in flight')
                if bid in copied_blocks:
                    self.counts['cleaned_blocks'] += 1
                    if state.gpu_hit:
                        self.counts['cleaned_blocks_gpu_hits'] += 1
                    elif not state.reused:
                        self.cleaned[bid] += 1
            # No refs are taken/released and no free-queue links are changed.
            if copied or initially_missing - failed.keys():
                self.part.e.completed()

        self.part.enqueue_write(selected, completed, self.part.pool.sim.t, kind='cleaning')

    def record_failures(self, kind: str, failed: dict[str, int]) -> None:
        if kind not in ('cleaning', 'fallback', 'flush'):
            raise ValueError(f'unknown pool-write kind {kind!r}')
        self.counts[kind + '_failed_keys'] += len(failed)
        self.counts[kind + '_failed_bytes'] += sum(failed.values())

    def fallback(self, evictions: list[EvictedBlock], ready: float,
                 done: Callable[[set[str]], None]) -> list[EvictedBlock]:
        # A copy may still be queued when the CPU allocator hands its block out.
        # Its enqueue event was created earlier, at t <= ready. This barrier is
        # therefore behind that copy in the SAME worker FIFO, even if exists()
        # already sees the in-progress object. It completes before any overwrite.
        reused, self.pending_reuse = self.pending_reuse, {}
        merged = {}
        for entry in [*evictions, *reused.values()]:
            hashes = merged.setdefault(entry.block_id, {})
            for value in entry.hashes:
                hashes.setdefault(value, None)
        entries = [EvictedBlock(bid, tuple(hashes)) for bid, hashes in merged.items()]
        missing = self.worker.missing_blocks(entries)
        affected = set(reused) | {entry.block_id for entry in missing}
        if not affected:
            return []
        selected = [entry for entry in entries if entry.block_id in affected]
        self.counts['synchronous_fallback_blocks'] += len(affected)
        self.counts['inflight_reuse_blocks'] += len(reused)
        token = object()
        self.fallback_inflight[token] = ready

        def completed(copied: set[str], failed: dict[str, int]):
            self.counts['synchronous_fallback_stall_s'] += max(0., self.part.pool.sim.t - ready)
            del self.fallback_inflight[token]
            done(copied)

        self.part.enqueue_write(selected, completed, ready, kind='fallback')
        return selected

    def stats(self) -> dict:
        result = dict(self.counts)
        result['W_mean'] = self.window_sum / result['W_steps'] if result['W_steps'] else 0.
        result['synchronous_fallback_stall_s'] += sum(
            max(0., self.part.pool.sim.t - ready) for ready in self.fallback_inflight.values())
        return result
