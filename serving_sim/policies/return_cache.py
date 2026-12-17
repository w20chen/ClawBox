"""Bounded worker-local DRAM partition for long single-exec turns.

Like the simulator's Mooncake worker, keep page identities, not tensor data.
Only a completed copy can publish native prefix hashes. The next request still
has to match them through vLLM's hybrid prefix lookup.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass

from serving_sim.engine.links import xfer


@dataclass(frozen=True)
class Page:
    keys: tuple[bytes, ...]
    tokens: int | None
    size: int


@dataclass
class Entry:
    turn: int
    start: float
    hashes: list
    prompt: int
    expires: float
    prompt_keys: list
    ready: bool = False
    pages: tuple[Page, ...] = ()
    prefix: int = 0
    size: int = 0
    busy: bool = False
    restored: int = 0


class ReturnCache:
    def __init__(self, engine, config):
        self.sim, self.card = engine.sim, engine.card
        scheduler = engine.v.sched
        self.manager = scheduler.kv_cache_manager
        self.pool = self.manager.block_pool
        self.profile = scheduler._continuum.estimator._cache_miss_profile()
        self.mooncake = self.card.parts[0].w
        self.config = config
        self.limit = config['budget_mib'] << 20
        self.used = 0
        self.entries: dict[str, Entry] = {}
        self.counts = Counter()

    def stats(self):
        return dict(counts=dict(self.counts), live=len(self.entries),
                    reserved_bytes=self.limit, used_bytes=self.used)

    def _free(self, entry):
        self.used -= entry.size
        entry.size = 0
        entry.pages = ()

    def discard(self, job):
        entry = self.entries.pop(job, None)
        if entry and not entry.busy:
            self._free(entry)

    def arrive(self, request):
        job = request.job_id
        entry = self.entries.get(job)
        if entry and request.continuum_step_index > entry.turn:
            if entry.busy:
                self.counts['late_copies'] += 1
            if entry.restored and request.continuum_step_index == entry.turn + 1:
                # Recheck the actual next prompt. This is overlap, not causal savings.
                _, hit, _ = self.manager.coordinator.find_longest_cache_hit(
                    request.block_hashes, request.num_tokens - 1)
                self.counts['returns_after_load'] += 1
                self.counts['matched_prefix_tokens'] += min(hit, entry.restored)
            self.discard(job)

    def finished(self, request):
        if (request.this_func_calls != ['exec'] or request.num_prompt_tokens < self.config['min_tokens']
                or request.num_computed_tokens < request.num_prompt_tokens):
            return
        job, turn = request.job_id, request.continuum_step_index
        self.discard(job)
        now = self.sim.t
        protect = now + self.config['protect_after_seconds']
        end = protect + self.config['ttl_seconds']
        n = request.num_prompt_tokens // self.pool.hash_block_size
        keys = []
        if self.config['trigger'] == 'demand':
            keys = self.card.engine.reqs[request.request_id].keys(self.pool.hash_block_size)[:n]
        self.entries[job] = Entry(turn, now, list(request.block_hashes[:n]), request.num_prompt_tokens, end, keys)
        self.counts['candidates'] += 1
        # Timers capture only the small identity, never the request or its prefix.
        self.sim.push(protect, 'call', lambda: self._protect(job, turn))
        self.sim.push(end, 'call', lambda: self._expire(job, turn))

    def _expire(self, job, turn):
        entry = self.entries.get(job)
        if entry and entry.turn == turn:
            self.counts['expired'] += 1
            self.discard(job)

    def tool_finished(self, event):
        job = event['program_id']
        entry = self.entries.get(job)
        if (entry is None or entry.turn != event['turn_id'] or event.get('tool_names') != ['exec']
                or event['observed_at'] < entry.start or entry.ready):
            return
        entry.ready = True
        if self.config['trigger'] == 'tool-finished' and self.sim.t >= self._gate(entry):
            self._prefetch(job, entry.turn)

    def _gate(self, entry):
        return entry.start + self.config['prefetch_after_seconds']

    def on_demand(self, call):
        """Protection-only control. Check the real prefix before charging arrival-time DMA."""
        entry = self.entries.get(call.job)
        if (self.config['trigger'] != 'demand' or entry is None or self.sim.t < self._gate(entry)
                or call.continuum['step_index'] != entry.turn + 1 or not entry.pages):
            return None
        n = entry.prefix // self.pool.hash_block_size
        keys = call.keys(self.pool.hash_block_size)
        if len(keys) < n or keys[n - 1] != entry.prompt_keys[n - 1]:
            return None
        return self._prefetch(call.job, entry.turn)

    def _lookup(self, entry):
        return self.manager.coordinator.find_longest_cache_hit(entry.hashes, entry.prompt)

    def _snapshot(self, groups):
        """Take only the native reconciled attention and recurrent pages, once per physical block."""
        pages = {}
        for gid, (blocks, group) in enumerate(zip(groups, self.manager.kv_cache_config.kv_cache_groups,
                                                   strict=True)):
            spec = group.kv_cache_spec
            size = spec.page_size_bytes * len(group.layer_names)
            for b in blocks:
                if b.is_null:
                    continue
                keys = (b.block_hash, *sorted(self.pool.cached_block_hashes_by_block.get(b.block_id, ())))
                if b.block_hash is None or any(int.from_bytes(k[-4:], 'big') != gid for k in keys):
                    raise RuntimeError('return_cache: inconsistent native KV group')
                pages[b.block_id] = Page(keys, b.block_hash_num_tokens, size)
        return pages

    def _seconds(self, direction, size):
        c = self.card.mooncake_consts
        return max(0., c[direction + '_lat_s']) + size / c[direction + '_rate']

    def _protect(self, job, turn):
        entry = self.entries.get(job)
        if entry is None or entry.turn != turn:
            return
        if entry.ready and self.sim.t < self._gate(entry):
            self.counts['early_completion'] += 1
            self.discard(job)
            return
        # Native free lists put unused pages ahead of reusable cached pages.
        # With ample unused HBM, skip even the outbound copy.
        head = self.pool.free_block_queue.fake_free_list_head.next_free_block
        for _ in range(max(1, self.pool.num_gpu_blocks // 8)):
            if head.block_id < 0 or head.block_hash is not None:
                break
            head = head.next_free_block
        else:
            self.counts['low_pressure'] += 1
            self.discard(job)
            return
        groups, prefix, _ = self._lookup(entry)
        if prefix < self.config['min_tokens'] or self.card.egress_free > self.sim.t:
            self.counts['unavailable'] += 1
            self.discard(job)
            return
        entry.prefix = prefix
        sources = self._snapshot(groups)
        size = sum(p.size for p in sources.values())
        cost = self._seconds('put', size) + self._seconds('get', size)
        if (not size or self.used + size > self.limit or self.sim.t + cost >= entry.expires
                or self.profile.estimate_seconds(prefix) <= cost):
            self.counts['store_skipped'] += 1
            self.discard(job)
            return
        self.used += size
        entry.size, entry.busy = size, True
        self.counts['peak_bytes'] = max(self.used, self.counts['peak_bytes'])
        self.counts['store_bytes'] += size
        # Never pin the source for a speculative write. Reuse during DMA
        # invalidates this snapshot; link time and DRAM still count.
        def saved():
            entry.busy = False
            if self.entries.get(job) is not entry:
                self._free(entry)
                return
            index = self.pool.cached_block_hash_to_block
            if any(not index.contain(key, bid) for bid, page in sources.items() for key in page.keys):
                self.counts['source_evicted'] += 1
                self.discard(job)
                return
            entry.pages = tuple(sources.values())
            self.counts['protected'] += 1
            if self.config['trigger'] != 'demand':
                self.sim.push(max(self.sim.t, self._gate(entry)), 'call', lambda: self._prefetch(job, turn))
        self._transfer('put', size, saved)

    def _transfer(self, direction, size, callback):
        c = self.card.mooncake_consts
        src, dst = (self.card, None) if direction == 'put' else (None, self.card)
        return xfer(self.sim, src, dst, size, c[direction + '_rate'], max(0., c[direction + '_lat_s']), callback)

    def _prefetch(self, job, turn):
        entry = self.entries.get(job)
        if (entry is None or entry.turn != turn or entry.busy or not entry.pages
                or (self.config['trigger'] == 'tool-finished' and not entry.ready)):
            return
        _, hit, _ = self._lookup(entry)
        if hit >= entry.prefix:
            self.counts['still_local'] += 1
            self.discard(job)
            return
        resident, missing = {}, []
        index = self.pool.cached_block_hash_to_block
        for page in entry.pages:
            block = index.get_one_block(page.keys[0])
            if block is not None and all(index.contain(k, block.block_id) for k in page.keys):
                resident[block.block_id] = block
            else:
                missing.append(page)
        size = sum(p.size for p in missing)
        margin = self.pool.get_num_free_blocks() - len(missing) - sum(b.ref_cnt == 0 for b in resident.values())
        cost = self._seconds('get', size)
        if (not missing or margin < self.pool.num_gpu_blocks // 8 or self.card.ingress_free > self.sim.t
                or self.sim.t + cost >= entry.expires):
            self.counts['load_skipped'] += 1
            self.discard(job)
            return
        # Compare against the normal path, including the shared store.
        # Use the prior prompt only. Charge both transfers and give no credit
        # for hiding Mooncake lookup/load latency or for concurrent execution.
        external = self.mooncake.lookup(entry.prompt, entry.hashes).hit_length
        covered = max(hit, external)
        saved = self.profile.estimate_seconds(entry.prefix)
        if covered:
            saved -= self.profile.estimate_seconds(covered)
        if saved <= cost + self._seconds('put', entry.size):
            self.counts['insufficient_savings'] += 1
            self.discard(job)
            return
        # Protect surviving pages during allocation so the prefetch cannot
        # evict its own prefix. The native pool accounts for all evictions.
        kept = list(resident.values())
        self.pool.touch(kept)
        targets = self.pool.get_new_blocks(len(missing))
        entry.busy = True
        self.counts['load_bytes'] += size
        self.counts['estimated_extra_prefix_tokens'] += entry.prefix - covered

        def loaded():
            entry.busy = False
            try:
                if self.entries.get(job) is entry:
                    for page, block in zip(missing, targets, strict=True):
                        for key in page.keys:
                            self.pool._insert_block_hash(key, block, page.tokens)
                    _, entry.restored, _ = self._lookup(entry)
                    self.counts['loads'] += 1
                    self.counts['recovered_local_tokens'] += max(0, entry.restored - hit)
            finally:
                self.pool.free_blocks(kept + targets)
                self._free(entry)
        return self._transfer('get', size, loaded)
