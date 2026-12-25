"""CPU-informed replacement of native evictable KV; no ownership reservations.

Only the free-list victim order changes. Native allocation, reference counts,
prefix matching, transfer accounting and request scheduling remain authoritative.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field

from serving_sim.policies.continuum_overlay import SAMPLING_KEY, metadata


@dataclass
class IdlePrefix:
    turn: int
    expected: Counter
    blocks: dict = field(default_factory=dict)
    tools: dict = field(default_factory=dict)
    handoff: tuple | None = None
    runtime_observed: float | None = None
    runtime_ready: bool = False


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

    def finished(self, request):
        meta = metadata(request.sampling_params.extra_args[SAMPLING_KEY])
        program = meta['job_id']
        self.discard(program)
        if (meta['is_last_step'] or not meta['this_func_calls']
                or request.num_computed_tokens < request.num_prompt_tokens):
            return
        entry = IdlePrefix(meta['step_index'], Counter(meta['this_func_calls']))
        groups = self.scheduler.kv_cache_manager.get_blocks(request.request_id).blocks
        for group in groups:
            for block in group:
                if (block.is_null or block.block_hash is None
                        or block.pool is not None and block.pool is not self.pool):
                    continue
                # Track identity as well as location: allocation can reuse a slot.
                entry.blocks[block.block_id] = block.block_hash
                self.owners.setdefault(block.block_id, {})[program] = block.block_hash
        self.programs[program] = entry
        self.counts['finished_prefixes'] += 1

    def observe(self, event):
        entry = self.programs.get(event['program_id'])
        if entry is None or entry.turn != event['turn_id']:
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
        value = self.forecast(entry, now)
        return value is not None and value[0] <= now + self.config['horizon_s']

    def protect(self, block, now, ready):
        if block.block_hash is None:
            return False
        for program, key in self.owners.get(block.block_id, {}).items():
            if key != block.block_hash:
                continue
            if program not in ready:
                ready[program] = self.imminent(self.programs[program], now)
            if ready[program]:
                return True
        return False

    def before_allocate(self, n):
        if not self.config['reorder_kv']:
            return
        q = self.pool.free_block_queue
        if not n or not self.owners or n > q.num_free_blocks:
            return
        now, ready = self.clock(), {}
        block = q.fake_free_list_head.next_free_block
        prefix, selected = [], []
        budget = min(q.num_free_blocks, n + self.config['scan_blocks'])
        for i in range(budget):
            if i < n:
                prefix.append(block)
            if not self.protect(block, now, ready):
                selected.append(block)
            block = block.next_free_block
            if i + 1 >= n and len(selected) >= n:
                break
        self.counts['allocation_checks'] += 1
        if len(selected) < n:
            used = {b.block_id for b in selected}
            selected.extend(b for b in prefix if b.block_id not in used)
        selected = selected[:n]
        old = {b.block_id for b in prefix}
        displaced = sum(b.block_id not in old for b in selected)
        if not displaced:
            return
        for b in selected:
            assert b.ref_cnt == 0 and not b.is_null
            q.remove(b)
        q.prepend_n(selected)
        self.counts['changed_allocations'] += 1
        self.counts['protected_blocks_bypassed'] += displaced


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

        def add(scheduler, request):
            meta = metadata(request.sampling_params.extra_args[SAMPLING_KEY])
            scheduler._cpu_kv.discard(meta['job_id'])
            return original_add(scheduler, request)

        def free(scheduler, request):
            if request.status.name == 'FINISHED_LENGTH_CAPPED':
                scheduler._cpu_kv.finished(request)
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
