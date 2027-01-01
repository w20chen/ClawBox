"""Use CPU returns to guide prefill and eviction on the native scheduler.

The overlay never owns blocks. Native prefix matching, allocation, refcounts,
transfer accounting, decode and preemption remain authoritative.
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
    warm: bool = False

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
    awaiting_tool_until: float = 0.
    recent_until: float = 0.


class CpuKVState:
    def __init__(self, scheduler, clock, config):
        self.scheduler, self.clock, self.config = scheduler, clock, config
        self.pool = scheduler.kv_cache_manager.block_pool
        self.programs = {}
        self.owners = {}
        self.counts = Counter()
        self.active = {}
        self.boundaries = Counter()
        self.state_groups = ()
        self.native_watermark = None

    def track_active(self, request):
        # vLLM can retire a prompt checkpoint while the same turn is still
        # decoding. A forecast after tool launch cannot recover an evicted state.
        if (not self.state_groups or not request.block_hashes
                or not self.scheduler.kv_cache_manager.prefix_cache_lookup_enabled(request)):
            return
        n = request.num_prompt_tokens
        size = self.pool.hash_block_size
        # Both the full hash boundary and the last internal checkpoint can
        # exist. EAGLE moves the state boundary one hash unit earlier.
        keys = tuple(request.block_hashes[i - 1] + suffix
                     for suffix, drop in self.state_groups
                     for i in {n // size - drop, (n - 1) // size - drop} if i > 0)
        if keys:
            self.active[request.request_id] = keys
            self.boundaries.update(keys)

    def retire(self, request):
        for key in self.active.pop(request.request_id, ()):
            self.boundaries[key] -= 1
            if not self.boundaries[key]:
                del self.boundaries[key]

    def prioritize_return(self, request, queued):
        # Work only inside the ordinary FCFS queue. Never move a KV holder
        # or preempt a running request. Validate reuse against the native index.
        if not self.state_groups:
            return
        queue = self.scheduler.waiting
        if not queue or queue[-1] is not request or request.status.name != 'WAITING':
            return
        manager = self.scheduler.kv_cache_manager
        if request.num_prompt_tokens < 2 or not manager.prefix_cache_lookup_enabled(request):
            return
        _, hit, _ = manager.coordinator.find_longest_cache_hit(
            request.block_hashes, request.num_prompt_tokens - 1)
        self.counts['prefix_at_arrival_tokens'] += hit
        if 2 * hit < request.num_prompt_tokens:
            return
        queued.warm = True
        if len(queue) < 2:
            return
        oldest = self.clock() - 2 * self.config['pause_horizon_s']
        # Insert behind all older hot returns and any preempted or aged work.
        for i in range(len(queue) - 2, -1, -1):
            other = queue[i]
            if other.arrival_time <= oldest or other.status.name != 'WAITING':
                break
            job = other.sampling_params.extra_args[SAMPLING_KEY]['job_id']
            prior = self.programs.get(job)
            if prior and prior.queued and prior.queued.warm:
                break
        else:
            i = -1
        if i + 1 < len(queue) - 1:
            queue.pop()
            queue.insert(i + 1, request)
            self.counts['return_promotions'] += 1

    def install_prefill_reserve(self):
        # vLLM 0.31 drains KV holders before peeking at the regular queue.
        # Both queues can run in one step. Computing a reserve only at step
        # start misses new prefills in a step that began with a remote load.
        manager = self.scheduler.kv_cache_manager
        regular = self.scheduler.waiting
        peek = regular.peek_request
        # Leave at least two thirds of even a small pool for active work.
        # This is a prefill watermark, not a pin or an allocation.
        limit = min(self.config['scan_blocks'], len(self.pool.blocks) // 3)

        def peek_regular():
            head = peek()
            base = self.native_watermark
            if base is not None:
                reserve = base
                if (self.active and head.status.name == 'WAITING' and limit > base
                        and self.pool.get_num_free_blocks() <= 2 * limit):
                    reserve = limit
                    self.counts['regular_head_checks'] += 1
                manager.watermark_blocks = reserve
            return head

        regular.peek_request = peek_regular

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
        self.track_active(request)
        program = meta['job_id']
        entry = self.programs.get(program)
        if entry is None:
            return
        # Until first allocation, the previous turn's cached blocks are still
        # evictable. Bound the initial hint from actual engine arrival, including
        # any inbox delay. Only a verified local hit can outlast this hint.
        expires = request.arrival_time + self.config['horizon_s']
        if (not self.config['reorder_kv'] or entry.queued is not None
                or meta['step_index'] != entry.turn + 1 or not entry.blocks
                or not request.block_hashes or self.clock() >= expires):
            self.discard(program)
            return
        entry.queued = QueuedReturn(request.request_id, expires, request.block_hashes)
        self.counts['queued_returns'] += 1
        self.prioritize_return(request, entry.queued)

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
        if self.state_groups:
            now = self.clock()
            entry.awaiting_tool_until = now + self.config['horizon_s']
            # A restore or a slow Tool dispatch can outlive the short
            # pre-tool preference. Keep recency separate from a ready ETA.
            entry.recent_until = now + 2 * self.config['pause_horizon_s']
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
                if self.state_groups:
                    entry.recent_until = observed + self.config['pause_horizon_s']
                return False  # Never infer that the tools have finished.
            if self.runtime_delay(event, now) is None:
                self.counts['runtime_no_far_window'] += 1
                return False
            entry.recent_until = 0.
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
            if self.state_groups and kind == 'tool.finished':
                entry.recent_until = max(entry.recent_until, observed + self.config['pause_horizon_s'])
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
            return entry.queued.warm or now < entry.queued.expires
        if (now < entry.awaiting_tool_until and not entry.tools and not entry.handoff
                and entry.runtime_observed is None):
            return True
        value = self.forecast(entry, now)
        return value is not None and value[0] <= now + self.config['horizon_s']

    def _recent_handoff(self, entry, now):
        # A fresh forecast or a pending tool in a parallel batch takes
        # precedence. Never extend queued protection past its own deadline.
        if entry.queued is not None or now >= entry.recent_until:
            return False
        if entry.handoff and entry.handoff[2] > now:
            return False
        if not entry.tools:
            return True
        return (len(entry.tools) == entry.expected.total()
                and all(tool[2] is None for tool in entry.tools.values()))

    def protect(self, block, now, ready, queued_candidates=None, recent=None):
        if block.block_hash is None:
            return False
        if self.boundaries and block.block_hash in self.boundaries:
            return True
        second_choice = False
        for program, key in self.owners.get(block.block_id, {}).items():
            if key != block.block_hash:
                continue
            if program not in ready:
                entry = self.programs[program]
                ready[program] = (2 if self.imminent(entry, now) else
                                  1 if self._recent_handoff(entry, now) else 0)
            if ready[program] == 1:
                second_choice = True
            elif ready[program] == 2:
                queued = self.programs[program].queued
                if queued is not None:
                    if not queued.matches(key):
                        continue
                    if queued_candidates is not None:
                        queued_candidates.append(block.block_id)
                return True
        if second_choice and recent is not None:
            recent.append(block)
            return True
        return False

    def before_allocate(self, n):
        if not self.config['reorder_kv']:
            return
        q = self.pool.free_block_queue
        if not n or not (self.owners or self.boundaries) or n > q.num_free_blocks:
            return
        self.counts['allocation_checks'] += 1
        if n == q.num_free_blocks:
            return  # all blocks are needed, so there is no alternative victim
        now, ready = self.clock(), {}
        block = q.fake_free_list_head.next_free_block
        prefix, selected, queued, recent = [], [], [], []
        budget = min(q.num_free_blocks, n + self.config['scan_blocks'])
        for i in range(budget):
            if i < n:
                prefix.append(block)
            if not self.protect(block, now, ready, queued, recent):
                selected.append(block)
            block = block.next_free_block
            if len(selected) == n:
                if i + 1 == n:
                    return  # native first n are all eligible, no set construction
                break
        # Native capacity wins. Spend the weaker handoff preference before
        # taking a decode boundary or a matching imminent return.
        if recent and len(selected) < n:
            selected.extend(recent[:n-len(selected)])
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
        if recent:
            self.counts['recent_handoff_blocks_bypassed'] += sum(
                b.block_id in spared for b in recent)
        if self.boundaries:
            self.counts['decode_boundaries_bypassed'] += sum(
                b.block_id in spared and b.block_hash in self.boundaries for b in prefix)
        if queued:
            self.counts['queued_blocks_bypassed'] += sum(bid in spared for bid in queued)


class CpuKV:
    clock_modules = ()

    def __init__(self, sim, ecfg):
        self.sim = sim
        self.config = ecfg['cpu_kv']
        self.hybrid = ecfg.get('cache_layout') == 'hybrid' and self.config['reorder_kv']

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
                if self.hybrid:
                    state.state_groups = tuple(
                        (group.kv_cache_group_id.to_bytes(4, 'big'), group.drop_eagle_checkpoint_block)
                        for group in manager.coordinator.single_type_managers
                        if getattr(group, 'mamba_cache_mode', None) == 'align'
                        and group.block_pool is state.pool)
                    if state.state_groups:
                        state.install_prefill_reserve()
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
            scheduler._cpu_kv.retire(request)
            if request.status.name == 'FINISHED_LENGTH_CAPPED':
                scheduler._cpu_kv.finished(request)
            else:
                scheduler._cpu_kv.leave_queue(request)
            return original_free(scheduler, request)

        cls.__init__, cls.add_request, cls._free_blocks = init, add, free
        if self.hybrid:
            schedule = cls.schedule

            def schedule_returns(scheduler, *args, **kwargs):
                state = scheduler._cpu_kv
                manager = scheduler.kv_cache_manager
                if not state.state_groups:
                    return schedule(scheduler, *args, **kwargs)
                previous = manager.watermark_blocks
                state.native_watermark = previous
                try:
                    return schedule(scheduler, *args, **kwargs)
                finally:
                    if manager.watermark_blocks > previous:
                        state.counts['return_watermark_steps'] += 1
                        state.counts['return_watermark_blocks'] += manager.watermark_blocks
                    manager.watermark_blocks = previous
                    state.native_watermark = None

            cls.schedule = schedule_returns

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
