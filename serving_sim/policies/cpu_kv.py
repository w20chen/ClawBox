"""CPU-informed replacement of native evictable KV; no ownership reservations.

Only the free-list victim order changes. Native allocation, reference counts,
prefix matching, transfer accounting and request scheduling remain authoritative.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field

from serving_sim.policies.continuum_overlay import SAMPLING_KEY, metadata


@dataclass(slots=True)
class QueuedReturn:
    request_id: str
    expires: float
    block_hashes: list
    matching: set | None = None

    def matches(self, key):
        # Build at most once, and only when this prefix is an eviction candidate.
        if self.matching is None:
            self.matching = set(self.block_hashes)
        # vLLM 0.31 appends a four-byte group ID to the prompt's chain hash.
        # The original group and slot were both checked by protect().
        return key[:-4] in self.matching


@dataclass
class IdlePrefix:
    turn: int
    expected: Counter
    blocks: dict = field(default_factory=dict)
    tools: dict = field(default_factory=dict)
    handoff: tuple | None = None
    runtime_observed: float | None = None
    runtime_ready: bool = False
    queued: QueuedReturn | None = None


class CpuKVState:
    def __init__(self, scheduler, clock, config):
        self.scheduler, self.clock, self.config = scheduler, clock, config
        self.pool = scheduler.kv_cache_manager.block_pool
        self.programs = {}
        self.owners = {}
        self.counts = Counter()

    def discard(self, program):
        entry = self.programs.pop(program, None)
        if entry:
            for bid in entry.blocks:
                owners = self.owners.get(bid)
                if owners is not None:
                    owners.pop(program, None)
                    if not owners:
                        self.owners.pop(bid, None)

    def arrived(self, request, meta):
        program = meta['job_id']
        entry = self.programs.get(program)
        if entry is None:
            return
        # Until first allocation, the previous turn's cached blocks are still
        # evictable. Bound this preference from actual engine arrival, including
        # any inbox delay. Never extend it on a retry or an old CPU forecast.
        expires = request.arrival_time + self.config['horizon_s']
        if (not self.config['reorder_kv'] or entry.queued is not None
                or meta['step_index'] != entry.turn + 1 or not entry.blocks
                or not request.block_hashes or self.clock() >= expires):
            self.discard(program)
            return
        entry.queued = QueuedReturn(request.request_id, expires, request.block_hashes)
        self.counts['queued_returns'] += 1

    def leave_queue(self, request):
        program = request.sampling_params.extra_args[SAMPLING_KEY]['job_id']
        entry = self.programs.get(program)
        if entry and entry.queued and entry.queued.request_id == request.request_id:
            self.discard(program)

    def finished(self, request):
        meta = metadata(request.sampling_params.extra_args[SAMPLING_KEY])
        program = meta['job_id']
        self.discard(program)
        if (meta['is_last_step'] or not meta['this_func_calls']
                or request.num_computed_tokens < request.num_prompt_tokens):
            return
        entry = IdlePrefix(meta['step_index'], Counter(meta['this_func_calls']))
        manager = self.scheduler.kv_cache_manager
        groups = manager.get_blocks(request.request_id).blocks
        live_groups = len(groups)
        # Hybrid models can release their reusable state checkpoints before
        # the attention blocks. Query the native prefix index without changing
        # references, recording another hit, or reading the next turn.
        if (self.config['reorder_kv'] and len(groups) > 1
                and request.num_prompt_tokens > 1 and request.block_hashes
                and manager.prefix_cache_lookup_enabled(request)):
            cached, _, _ = manager.coordinator.find_longest_cache_hit(
                request.block_hashes, request.num_prompt_tokens - 1)
            groups = (*groups, *cached)
        extra = 0
        for index, group in enumerate(groups):
            for block in group:
                if (block.is_null or block.block_hash is None
                        or block.pool is not None and block.pool is not self.pool):
                    continue
                # Track identity as well as location: allocation can reuse a slot.
                if index >= live_groups:
                    if block.block_id in entry.blocks:
                        continue
                    extra += 1
                entry.blocks[block.block_id] = block.block_hash
                self.owners.setdefault(block.block_id, {})[program] = block.block_hash
        if extra:
            self.counts['hybrid_prefixes_extended'] += 1
            self.counts['hybrid_blocks_added'] += extra
        self.programs[program] = entry
        self.counts['finished_prefixes'] += 1

    def observe(self, event):
        entry = self.programs.get(event['program_id'])
        if entry is None or entry.queued is not None or entry.turn != event['turn_id']:
            self.counts['no_current_prefix'] += 1
            return False
        kind, observed = event['event'], event['observed_at']
        forecast = 'remaining_s' in event
        now = self.clock()
        if forecast and observed + event['valid_for_s'] <= now:
            self.counts['expired_signals'] += 1
            return False
        if kind in {'runtime.restore_eta', 'runtime.ready'}:
            if (not self.config['rank_native_pauses'] or entry.tools or entry.handoff
                    or entry.runtime_ready or not entry.expected
                    or (entry.runtime_observed is not None and observed < entry.runtime_observed)):
                return False
            entry.runtime_observed = observed
            if kind == 'runtime.ready':
                entry.runtime_ready = True
                return False  # Never infer that the tools have finished.
            if self.runtime_delay(event, now) is None:
                self.counts['runtime_no_far_window'] += 1
                return False
        elif 'tool_call_id' in event:
            names = event.get('tool_names', [])
            if len(names) != 1 or names[0] not in entry.expected:
                return False  # e.g. SSH maintenance is not a model-requested tool.
            key = event['tool_call_id']
            prior = entry.tools.get(key)
            if prior and (prior[1] > observed or prior[2] is None):
                return False  # completion cannot be replaced by an old forecast.
            if kind == 'tool.finished':
                value = (names[0], observed, None, float('inf'))
            elif forecast:
                value = (names[0], observed, observed + event['remaining_s'],
                         observed + event['valid_for_s'])
            else:
                return False
            entry.tools[key] = value
        elif kind == 'handoff.forecast' and forecast:
            if entry.handoff and entry.handoff[0] > observed:
                return False
            entry.handoff = (observed, observed + event['remaining_s'],
                             observed + event['valid_for_s'])
        else:
            return False  # runtime ready alone does not prove tools are done.
        self.counts['accepted_' + kind] += 1
        return True

    def runtime_delay(self, event, now):
        """Only lend during a fresh, distant Runtime wait. Tool work still follows."""
        observed = event['observed_at']
        due = observed + event['remaining_s']
        # Expire before the native router could turn this into a near return.
        # A faster-than-predicted resume can stale the hint for at most one grace period.
        expires = min(due - self.config['pause_horizon_s'],
                      observed + min(event['valid_for_s'], self.config['ready_grace_s']))
        return (due, expires) if expires > now else None

    def forecast(self, entry, now):
        grace = self.config['ready_grace_s']
        if entry.handoff and entry.handoff[2] > now:
            _, due, expires = entry.handoff
            return (due, expires) if due >= now - grace else None
        if Counter(value[0] for value in entry.tools.values()) != entry.expected:
            return None  # no early-ready inference from just one parallel tool.
        deadlines = []
        expiries = []
        for _, observed, due, expires in entry.tools.values():
            if due is None:
                deadlines.append(observed)
            elif expires > now:
                deadlines.append(due)
                expiries.append(expires)
            else:
                return None
        due = max(deadlines)
        expires = min(expiries) if expiries else due + grace
        return (due, expires) if expires > now and due >= now - grace else None

    def imminent(self, entry, now):
        if entry.queued is not None:
            return now < entry.queued.expires
        value = self.forecast(entry, now)
        return value is not None and value[0] <= now + self.config['horizon_s']

    def protect(self, block, now, ready, queued_candidates=None):
        if block.block_hash is None:
            return False
        for program, key in self.owners.get(block.block_id, {}).items():
            if key != block.block_hash:
                continue
            if program not in ready:
                ready[program] = self.imminent(self.programs[program], now)
            if ready[program]:
                queued = self.programs[program].queued
                if queued is not None:
                    if not queued.matches(key):
                        continue
                    if queued_candidates is not None:
                        queued_candidates.append(block.block_id)
                return True
        return False

    def before_allocate(self, n):
        if not self.config['reorder_kv']:
            return
        q = self.pool.free_block_queue
        if not n or not self.owners or n > q.num_free_blocks:
            return
        self.counts['allocation_checks'] += 1
        if n == q.num_free_blocks:
            return  # all blocks are needed, so there is no alternative victim
        now, ready = self.clock(), {}
        block = q.fake_free_list_head.next_free_block
        prefix, selected, queued = [], [], []
        budget = min(q.num_free_blocks, n + self.config['scan_blocks'])
        for i in range(budget):
            if i < n:
                prefix.append(block)
            if not self.protect(block, now, ready, queued):
                selected.append(block)
            block = block.next_free_block
            if len(selected) == n:
                if i + 1 == n:
                    return  # native first n are all eligible, no set construction
                break
        if len(selected) < n:
            used = {b.block_id for b in selected}
            selected.extend(b for b in prefix if b.block_id not in used)
        selected = selected[:n]
        spared = {b.block_id for b in prefix}
        spared.difference_update(b.block_id for b in selected)
        if not spared:
            return
        for b in selected:
            assert b.ref_cnt == 0 and not b.is_null
            q.remove(b)
        q.prepend_n(selected)
        self.counts['changed_allocations'] += 1
        self.counts['protected_blocks_bypassed'] += len(spared)
        if queued:
            self.counts['queued_blocks_bypassed'] += sum(bid in spared for bid in queued)


class CpuKV:
    clock_modules = ()

    def __init__(self, sim, ecfg):
        self.sim = sim
        self.config = ecfg['cpu_kv']

    def install(self, cls):
        original_init, original_add, original_free = cls.__init__, cls.add_request, cls._free_blocks
        clock, config = lambda: self.sim.t, self.config

        def init(scheduler, *args, **kwargs):
            original_init(scheduler, *args, **kwargs)
            state = scheduler._cpu_kv = CpuKVState(scheduler, clock, config)
            allocate = state.pool.get_new_blocks

            def get_new_blocks(n):
                state.before_allocate(n)
                return allocate(n)

            state.pool.get_new_blocks = get_new_blocks
            # Native vLLM calls this once the waiting request's allocation
            # succeeds, including async KV loads. A failed attempt leaves the
            # request in the queue. Do not wrap the per-decode allocator.
            if config['reorder_kv']:
                manager = scheduler.kv_cache_manager
                record = manager.record_prefix_cache_stats

                def record_prefix_cache_stats(request, *args, **kwargs):
                    state.leave_queue(request)
                    return record(request, *args, **kwargs)

                manager.record_prefix_cache_stats = record_prefix_cache_stats

        def add(scheduler, request):
            meta = metadata(request.sampling_params.extra_args[SAMPLING_KEY])
            result = original_add(scheduler, request)
            scheduler._cpu_kv.arrived(request, meta)
            return result

        def free(scheduler, request):
            if request.status.name == 'FINISHED_LENGTH_CAPPED':
                scheduler._cpu_kv.finished(request)
            else:
                scheduler._cpu_kv.leave_queue(request)
            return original_free(scheduler, request)

        cls.__init__, cls.add_request, cls._free_blocks = init, add, free

    def extra_args(self, call):
        return {SAMPLING_KEY: metadata(call.continuum)}

    def release(self, scheduler, program, completed, last_step):
        scheduler._cpu_kv.discard(program)

    def collaboration_signal(self, scheduler, event, config):
        return scheduler._cpu_kv.observe(event)

    @staticmethod
    def wake_at(scheduler, now):
        return None

    @staticmethod
    def stats(scheduler):
        state = scheduler._cpu_kv
        return dict(cpu_kv=dict(counts=dict(state.counts), live_prefixes=len(state.programs)))
