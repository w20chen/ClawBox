from collections import Counter
import sys
from types import SimpleNamespace as NS

import pytest

from clawbox.integrations.cpu_kv import CpuKVSpec
from serving_sim.policies.cpu_kv import CpuKV, CpuKVState, IdlePrefix, SAMPLING_KEY
from serving_sim.policies.collaboration import CollaborationPolicy, configure_collaboration


def state():
    now = [10.]
    pool = NS()
    s = CpuKVState(NS(kv_cache_manager=NS(block_pool=pool)), lambda: now[0],
                   CpuKVSpec().model_dump())
    s.programs['p'] = IdlePrefix(1, Counter(['exec', 'exec']))
    return s, now


def signal(s, tool, kind='handoff.forecast', **kwargs):
    return s.observe(dict(program_id='p', turn_id=1, tool_call_id=tool,
                         tool_names=['exec'], observed_at=s.clock(), event=kind, **kwargs))


def test_parallel_tools_require_all_results_and_expiry_is_obeyed():
    s, now = state()
    signal(s, 1, remaining_s=.5, valid_for_s=2.)
    assert not s.imminent(s.programs['p'], now[0])
    signal(s, 2, remaining_s=30., valid_for_s=30.)
    assert not s.imminent(s.programs['p'], now[0])
    signal(s, 2, 'tool.progress', remaining_s=1., valid_for_s=2.)
    assert s.imminent(s.programs['p'], now[0])
    now[0] += 2.1
    assert not s.imminent(s.programs['p'], now[0])
    signal(s, 1, 'tool.finished')
    assert not s.imminent(s.programs['p'], now[0])
    signal(s, 2, 'tool.finished')
    assert s.imminent(s.programs['p'], now[0])
    assert not signal(s, 2, remaining_s=40., valid_for_s=40.)
    now[0] += 1.1
    assert not s.imminent(s.programs['p'], now[0])


def test_reused_slot_and_unrelated_tool_never_protect_another_prefix():
    s, now = state()
    e = s.programs['p']
    e.blocks[1] = b'old'
    s.owners[1] = {'p': b'old'}
    signal(s, 1, 'tool.finished')
    signal(s, 2, 'tool.finished')
    assert s.protect(NS(block_id=1, block_hash=b'old'), now[0], {})
    assert not s.protect(NS(block_id=1, block_hash=b'new'), now[0], {})
    assert not s.observe(dict(program_id='p', turn_id=1, tool_call_id=3,
                             tool_names=['ssh_backend_maintenance'], observed_at=now[0],
                             event='tool.finished'))
    s.discard('p')
    assert not s.owners


def test_cpu_mode_does_not_install_continuum_or_reserve_return_cache():
    cfg = dict(scheduling_policy='thunderagent', layout=[dict(overlays=[])],
               validity={}, policy={})
    configure_collaboration(cfg, 'cpu-kv')
    assert cfg['layout'][0]['overlays'] == ['cpu-kv']
    assert 'return_cache' not in cfg['collaboration']


def test_runtime_wait_is_never_a_tool_completion_or_a_kv_pin():
    s, now = state()
    eta = dict(program_id='p', turn_id=1, observed_at=10., event='runtime.restore_eta',
               remaining_s=9., valid_for_s=9.)
    assert not s.observe(eta)
    s.config['rank_native_pauses'] = True
    assert not s.observe(dict(eta, turn_id=2))
    assert not s.observe(dict(eta, remaining_s=5.))
    assert not s.observe(dict(eta, observed_at=9.9))
    assert s.observe(eta)
    assert s.runtime_delay(eta, 10.) == (19., 11.)
    assert s.runtime_delay(dict(eta, remaining_s=5.25), 10.) == (15.25, 10.25)
    assert s.runtime_delay(dict(eta, valid_for_s=.125), 10.) == (19., 10.125)
    assert not s.forecast(s.programs['p'], now[0])
    now[0] += 1.
    assert not s.observe(eta)
    assert not s.observe(dict(eta, observed_at=11., event='runtime.ready'))
    assert not s.observe(dict(eta, observed_at=11.))
    assert not s.imminent(s.programs['p'], now[0])
    s.programs['p'] = IdlePrefix(1, Counter(['exec', 'exec']))
    assert signal(s, 1, 'tool.finished')
    assert not s.observe(dict(eta, observed_at=11.))
    assert not s.forecast(s.programs['p'], now[0])


@pytest.mark.skipif(sys.platform != 'linux', reason='native simulator engine')
def test_router_reads_the_accepted_update_on_the_engine_tick():
    from serving_sim.engine.engine_real import RealEngine
    s, now = state()
    s.config.update(rank_native_pauses=True, lend_native_reservations=True)
    calls = []
    engine = object.__new__(RealEngine)
    engine.engine_busy = True
    engine.collaboration_signals = []
    engine.v = NS(sched=NS(_cpu_kv=s), overlays=[NS(collaboration_signal=True)],
                  collaboration_signal=lambda event, config: s.observe(event))
    front = NS(engine={0: engine}, program_worker={'p': 0}, _now=s.clock,
               agg=NS(set_cpu_return=lambda *args: calls.append(args) or True))
    sim = NS(front=front, t=now[0])
    policy = CollaborationPolicy(sim, dict(mode='cpu-kv', cpu_kv=s.config))
    eta = dict(program_id='p', turn_id=1, observed_at=10., event='runtime.restore_eta',
               remaining_s=8., valid_for_s=8.)
    policy.observe(eta)
    assert not calls
    sim.t = now[0] = 10.25
    engine._read_collaboration_signals()
    assert calls == [(10.25, 'p', 7.75, .75, 5., True)]
    tool = dict(program_id='p', turn_id=1, observed_at=10.25, tool_names=['exec'],
                event='tool.finished', tool_call_id=1)
    policy.observe(tool)
    policy.observe(dict(tool, tool_call_id=2))
    assert len(calls) == 1
    engine._read_collaboration_signals()
    assert calls[1:] == [(10.25, 'p', 0., 1., 5., True)]
    assert policy.counts['native_tool_return_applied'] == 1
    assert policy.counts['native_runtime_delay_applied'] == 1
    policy.observe(dict(tool, turn_id=2))
    policy.observe(eta)
    engine._read_collaboration_signals()
    assert len(calls) == 2
    policy.observe(dict(eta, event='handoff.forecast'))
    front.program_worker.clear()
    engine._read_collaboration_signals()
    assert policy.counts['native_target_changed'] == 1
    assert len(calls) == 2


def test_cpu_kv_launch_defaults_and_explicit_policy_selection():
    import pytest
    from clawbox.experiments.spec import ServingSimLaunchSpec

    common = dict(venv='/venv', trace_catalog='/catalog', cpu_affinity=(1,),
                  cores=1, topology='8A', scheduling_policy='thunderagent')
    plain = ServingSimLaunchSpec(**common)
    assert plain.collaboration_policy == 'off' and plain.cpu_kv is None
    joint = ServingSimLaunchSpec(**common, collaboration_policy='joint-kv')
    assert joint.cpu_kv is None
    cpu = ServingSimLaunchSpec(**common, collaboration_policy='cpu-kv')
    assert cpu.cpu_kv == CpuKVSpec()
    assert ServingSimLaunchSpec.model_validate(cpu.model_dump()) == cpu
    with pytest.raises(ValueError, match='cpu_kv options require'):
        ServingSimLaunchSpec(**common, collaboration_policy='joint-kv', cpu_kv={})
    with pytest.raises(ValueError, match='cpu-kv requires thunderagent'):
        ServingSimLaunchSpec(**{**common, 'scheduling_policy': 'continuum'}, collaboration_policy='cpu-kv')


def test_free_queue_fallback_keeps_all_capacity_and_native_order_without_hints():
    # Exercise selection with a small linked queue, independent of vLLM imports.
    class Queue:
        def __init__(self, blocks):
            self.blocks = list(blocks)
            self.fake_free_list_head = NS()
            self.relink()

        def relink(self):
            self.num_free_blocks = len(self.blocks)
            previous = self.fake_free_list_head
            for b in self.blocks:
                previous.next_free_block = b
                previous = b
            previous.next_free_block = NS(block_id=-1)

        def remove(self, b):
            self.blocks.remove(b)
            self.relink()

        def prepend_n(self, blocks):
            self.blocks = list(blocks) + self.blocks
            self.relink()

    s, now = state()
    blocks = [NS(block_id=i, block_hash=bytes([i]), ref_cnt=0, is_null=False) for i in range(5)]
    q = s.pool.free_block_queue = Queue(blocks)
    s.owners = {0: {'p': b'\x00'}, 1: {'p': b'\x01'}}
    s.before_allocate(2)
    assert [b.block_id for b in q.blocks] == list(range(5))
    signal(s, 1, 'tool.finished')
    signal(s, 2, 'tool.finished')
    s.before_allocate(2)
    assert [b.block_id for b in q.blocks] == [2, 3, 0, 1, 4]
    assert q.num_free_blocks == 5 and all(b.ref_cnt == 0 for b in q.blocks)
    s.before_allocate(5)
    assert q.num_free_blocks == 5 and {b.block_id for b in q.blocks} == set(range(5))

    # An observed continuation supersedes the forecasts, but a diverging
    # suffix, even on the same VM, must not inherit their preference.
    q.blocks = blocks.copy()
    q.relink()
    for b in blocks:
        b.block_hash += (2).to_bytes(4, 'big')
    s.programs['p'].blocks = {b.block_id: b.block_hash for b in blocks[:2]}
    s.owners = {b.block_id: {'p': b.block_hash} for b in blocks[:2]}
    req = NS(request_id='next', arrival_time=now[0], block_hashes=[b'\x00', b'diverged'])
    s.arrived(req, dict(job_id='p', step_index=2))
    s.before_allocate(2)
    assert [b.block_id for b in q.blocks] == [1, 2, 0, 3, 4]
    assert q.num_free_blocks == 5 and all(b.ref_cnt == 0 for b in q.blocks)
    assert s.counts['queued_blocks_bypassed'] == 1
    s.before_allocate(5)
    assert q.num_free_blocks == 5 and {b.block_id for b in q.blocks} == set(range(5))
    assert s.counts['queued_blocks_bypassed'] == 1
    # The allocator requests four blocks, but only three lack protection.
    # Native capacity wins and only one matching block is bypassed.
    q.blocks = blocks.copy()
    q.relink()
    s.programs['p'].queued.matching = {b'\x00', b'\x01'}
    s.before_allocate(4)
    assert [b.block_id for b in q.blocks] == [2, 3, 4, 0, 1]
    assert s.counts['queued_blocks_bypassed'] == 2
    assert q.num_free_blocks == 5 and all(b.ref_cnt == 0 for b in q.blocks)

    # A recently restored program has weaker preference than a real hit.
    # Shared ownership of 0 must not demote the queued request.
    s.programs['other'] = IdlePrefix(3, Counter(exec=1), recent_until=now[0] + 5)
    for b in (blocks[0], blocks[2]):
        s.owners.setdefault(b.block_id, {})['other'] = b.block_hash
    q.blocks = blocks.copy()
    q.relink()
    s.before_allocate(3)
    assert [b.block_id for b in q.blocks] == [3, 4, 2, 0, 1]
    q.blocks = [blocks[2], blocks[3], blocks[4], blocks[0], blocks[1]]
    q.relink()
    s.before_allocate(2)
    assert [b.block_id for b in q.blocks] == [3, 4, 2, 0, 1]
    assert s.counts['recent_handoff_blocks_bypassed'] == 1
    assert q.num_free_blocks == 5 and all(b.ref_cnt == 0 for b in q.blocks)


def queued_scheduler(*, enabled=True):
    class Scheduler:
        def __init__(self):
            self.waiting = []
            self.recorded = []
            pool = NS(get_new_blocks=lambda n: n)
            self.kv_cache_manager = NS(
                block_pool=pool, get_blocks=lambda rid: NS(blocks=[[block]]),
                record_prefix_cache_stats=lambda req, n: self.recorded.append((req.request_id, n)),
            )

        def add_request(self, request):
            self.waiting.append(request)
            return request.request_id

        def _free_blocks(self, request):
            return request.request_id

    def request(turn, rid):
        info = dict(job_id='p', step_index=turn, this_func_calls=['exec'], is_last_step=False)
        return NS(request_id=rid, status=NS(name='FINISHED_LENGTH_CAPPED'),
                  sampling_params=NS(extra_args={SAMPLING_KEY: info}), arrival_time=10.,
                  block_hashes=[b'prefix'], num_computed_tokens=128, num_prompt_tokens=128)

    block = NS(block_id=1, block_hash=b'prefix' + (1).to_bytes(4, 'big'), is_null=False,
               ref_cnt=0, pool=None)
    sim = NS(t=10.)
    CpuKV(sim, dict(cpu_kv=CpuKVSpec(reorder_kv=enabled).model_dump())).install(Scheduler)
    scheduler = Scheduler()
    assert scheduler._free_blocks(request(1, 'first')) == 'first'
    req = request(2, 'returning')
    req.status.name = 'WAITING'
    return sim, scheduler, req, block


@pytest.mark.parametrize('mode', ['hybrid', 'no_reorder', 'lookup_disabled', 'single'])
def test_hybrid_prefix_includes_released_state_without_duplicating_attention(mode):
    sim, scheduler, req, attention = queued_scheduler(enabled=mode != 'no_reorder')
    s = scheduler._cpu_kv
    manager = scheduler.kv_cache_manager
    state_block = NS(block_id=8, block_hash=b'prefix' + bytes(4), is_null=False,
                     ref_cnt=0, pool=None)
    lookup = []
    def find(hashes, maximum):
        lookup.append((list(hashes), maximum))
        return ([[NS(is_null=True), state_block], [attention]], 64, None)
    manager.prefix_cache_lookup_enabled = lambda request: mode != 'lookup_disabled'
    manager.coordinator = NS(find_longest_cache_hit=find)
    if mode != 'single':
        manager.get_blocks = lambda rid: NS(blocks=[[], [attention]])
    req.status.name = 'FINISHED_LENGTH_CAPPED'
    scheduler._free_blocks(req)
    extended = mode == 'hybrid'
    assert lookup == ([([b'prefix'], 127)] if extended else [])
    assert set(s.owners) == ({1, 8} if extended else {1})
    assert s.counts['hybrid_prefixes_extended'] == s.counts['hybrid_blocks_added'] == int(extended)
    assert not scheduler.recorded and attention.ref_cnt == state_block.ref_cnt == 0
    if extended:
        s.arrived(req, dict(job_id='p', step_index=3))
        assert s.protect(state_block, sim.t, {})
        state_block.block_hash = b'different' + bytes(4)
        assert not s.protect(state_block, sim.t, {})
    s.discard('p')
    assert not s.owners


def test_queued_return_uses_arrival_deadline_and_never_renews_from_cpu():
    sim, scheduler, req, block = queued_scheduler()
    state = scheduler._cpu_kv
    sim.t = 11.5  # the first 1.5 seconds elapsed before inbox processing
    assert scheduler.add_request(req) == 'returning'
    assert scheduler.waiting == [req]
    assert state.protect(block, sim.t, {})
    assert not signal(state, 'old', 'tool.finished')
    assert not state.protect(NS(block_id=1, block_hash=b'other' + b'\0'*4), sim.t, {})
    sim.t = 12.
    assert not state.protect(block, sim.t, {})
    assert not signal(state, 'late', remaining_s=0., valid_for_s=10.)
    assert not state.protect(block, sim.t, {})


@pytest.mark.parametrize('exit_kind', ['scheduled', 'aborted', 'released'])
def test_queued_prefix_cleared_only_for_current_request(exit_kind):
    sim, scheduler, req, block = queued_scheduler()
    state = scheduler._cpu_kv
    manager = scheduler.kv_cache_manager
    scheduler.add_request(req)
    assert state.programs['p'].queued.matching is None
    stale = NS(request_id='unrelated', sampling_params=req.sampling_params)
    manager.record_prefix_cache_stats(stale, 0)
    assert state.protect(block, sim.t, {})
    if exit_kind == 'scheduled':
        manager.record_prefix_cache_stats(req, 64)
        assert scheduler.recorded == [('unrelated', 0), ('returning', 64)]
    elif exit_kind == 'aborted':
        req.status.name = 'FINISHED_ABORTED'
        assert scheduler._free_blocks(req) == 'returning'
    else:
        CpuKV(sim, dict(cpu_kv=state.config)).release(scheduler, 'p', False, 2)
    assert not state.programs and not state.owners
    assert not state.protect(block, sim.t, {})
    assert state.counts['queued_returns'] == 1


@pytest.mark.parametrize('reason', ['disabled', 'skipped_turn', 'expired', 'no_hashes'])
def test_no_queued_protection_when_return_is_ineligible(reason):
    sim, scheduler, req, block = queued_scheduler(enabled=reason != 'disabled')
    if reason == 'expired':
        sim.t = 12.
    elif reason == 'skipped_turn':
        req.sampling_params.extra_args[SAMPLING_KEY]['step_index'] = 4
    elif reason == 'no_hashes':
        req.block_hashes.clear()
    scheduler.add_request(req)
    assert not scheduler._cpu_kv.programs
    assert not scheduler._cpu_kv.owners
    assert not scheduler._cpu_kv.protect(block, sim.t, {})
    assert scheduler.waiting == [req]


def hybrid_scheduler(*, enabled=True, blocks=36, scan=256):
    from collections import deque

    class Waiting(deque):
        def peek_request(self):
            return self[0]

    class Scheduler:
        def __init__(self):
            self.waiting = Waiting()
            self.running = []
            self.kv_holding_waiting = []
            self.lookup = 192
            self.fail = False
            self.free = 10
            self.seen = []
            pool = NS(blocks=dict.fromkeys(range(blocks), NS(is_null=True)),
                      hash_block_size=64,
                      get_new_blocks=lambda n: n, get_num_free_blocks=lambda: self.free)
            native = NS(single_type_managers=[
                NS(block_pool=pool),
                NS(mamba_cache_mode='align', block_pool=pool,
                   kv_cache_group_id=2, drop_eagle_checkpoint_block=True),
                NS(mamba_cache_mode='align', block_pool=pool,
                   kv_cache_group_id=3, drop_eagle_checkpoint_block=True),
                NS(mamba_cache_mode='align', block_pool=object()),
            ], find_longest_cache_hit=lambda hashes, n: ([], self.lookup, 0))
            self.kv_cache_manager = NS(
                coordinator=native, block_pool=pool, watermark_blocks=1,
                record_prefix_cache_stats=lambda req, n: n,
                prefix_cache_lookup_enabled=lambda req: req.lookup,
                get_blocks=lambda rid: NS(blocks=[list(pool.blocks.values()), []]))

        def add_request(self, req):
            self.waiting.append(req)

        def _free_blocks(self, req):
            return req.request_id

        def schedule(self, throttle_prefills=False):
            manager = self.kv_cache_manager
            if self.kv_holding_waiting:
                self.seen.append(('holding', manager.watermark_blocks))
                self.kv_holding_waiting.clear()
            if self.waiting:
                head = self.waiting.peek_request()
                self.seen.append((head.status.name, manager.watermark_blocks))
            if self.fail:
                raise RuntimeError('native failure')
            return manager.watermark_blocks, throttle_prefills

    sim = NS(t=10.)
    cfg = dict(cpu_kv=CpuKVSpec(reorder_kv=enabled, scan_blocks=scan).model_dump(),
               cache_layout='hybrid')
    CpuKV(sim, cfg).install(Scheduler)
    return sim, Scheduler()


def hybrid_request(job, turn=1, arrival=10., n=260):
    data = dict(job_id=job, step_index=turn, this_func_calls=['exec'], is_last_step=False)
    return NS(request_id=f'{job}.{turn}', arrival_time=arrival, lookup=True,
              num_prompt_tokens=n, num_computed_tokens=n,
              block_hashes=[b'a', b'b', b'c', b'd'][:n//64], status=NS(name='WAITING'),
              sampling_params=NS(extra_args={SAMPLING_KEY: data}))


@pytest.mark.parametrize('enabled', [True, False])
def test_decode_boundary_tracks_exact_group_and_hash_across_shared_owners(enabled):
    clock, scheduler = hybrid_scheduler(enabled=enabled)
    state = scheduler._cpu_kv
    b = NS(block_id=7, block_hash=b'c' + (2).to_bytes(4, 'big'), ref_cnt=0)
    r = hybrid_request('x')
    # A final zero-length partial hash uses the internal checkpoint one
    # hash unit earlier. Only matching sparse groups can benefit.
    other = hybrid_request('y', n=256)
    for req in (r, other):
        scheduler.add_request(req)
        assert state.protect(b, clock.t, {}) == enabled
    for hash_, gid in ((b'c', 0), (b'a', 2), (b'd', 3)):
        b.block_hash = hash_ + gid.to_bytes(4, 'big')
        assert not state.protect(b, clock.t, {})
    b.block_hash = b'c' + (3).to_bytes(4, 'big')
    for req in (r, other):
        assert state.protect(b, clock.t, {}) == enabled
        req.status.name = 'FINISHED_ABORTED'
        scheduler._free_blocks(req)
    assert not state.active and not state.boundaries and b.ref_cnt == 0


def test_first_fresh_tool_prediction_supersedes_brief_post_decode_preference():
    clock, scheduler = hybrid_scheduler()
    state = scheduler._cpu_kv
    block = NS(block_id=1, block_hash=b'c' + bytes(4), ref_cnt=0, is_null=False, pool=None)
    state.pool.blocks[1] = block
    r = hybrid_request('p')
    scheduler.add_request(r)
    scheduler.waiting.popleft()
    r.status.name = 'FINISHED_LENGTH_CAPPED'
    scheduler._free_blocks(r)
    assert not state.active and not state.boundaries
    assert state.protect(block, clock.t, {})
    assert not state.protect(block, clock.t + 2, {})
    recent = []
    assert state.protect(block, clock.t + 6, {}, recent=recent)
    assert recent == [block]
    assert not state.protect(block, clock.t + 10, {}, recent=[])
    assert signal(state, 1, remaining_s=8., valid_for_s=9.)
    assert not state.protect(block, clock.t, {})
    assert not state.protect(block, clock.t, {}, recent=[])


def test_recent_restoration_is_not_an_eta_or_a_partial_tool_batch():
    s, now = state()
    s.state_groups = ((bytes(4), False),)
    s.config['rank_native_pauses'] = True
    e = s.programs['p']
    e.recent_until = 18.
    eta = dict(program_id='p', turn_id=1, observed_at=10., event='runtime.restore_eta',
               remaining_s=9., valid_for_s=9.)
    assert s.observe(eta) and not s._recent_handoff(e, 10.)
    now[0] = 19.
    assert not s.observe(dict(eta, event='runtime.ready', observed_at=19.))
    assert not s.imminent(e, 19.) and s._recent_handoff(e, 19.)
    assert not s._recent_handoff(e, 24.)
    assert signal(s, 1, 'tool.finished')
    assert not s._recent_handoff(e, 20.)
    now[0] = 22.
    assert signal(s, 2, 'tool.finished')
    assert s._recent_handoff(e, 26.) and not s._recent_handoff(e, 27.)
    assert s.observe(dict(eta, event='handoff.forecast', observed_at=22.))
    assert not s._recent_handoff(e, 23.)


@pytest.mark.parametrize('age,earlier,hit,promote', [
    (0, 'WAITING', 192, True), (0, 'PREEMPTED', 192, False),
    (10, 'WAITING', 192, False), (1, 'WAITING', 64, False),
])
def test_warm_continuation_only_bypasses_unaged_cold_prefills(age, earlier, hit, promote):
    clock, scheduler = hybrid_scheduler()
    state = scheduler._cpu_kv
    old = hybrid_request('old', arrival=clock.t - age)
    old.status.name = earlier
    scheduler.add_request(old)
    scheduler.lookup = hit
    requests = []
    for p in ('p', 'q'):
        state.programs[p] = IdlePrefix(1, Counter(exec=1), blocks={7:b'a'})
        r = hybrid_request(p, 2)
        requests.append(r)
        scheduler.add_request(r)
    assert list(scheduler.waiting) == (requests + [old] if promote else [old] + requests)
    assert sum(1 for req in scheduler.waiting if req is old) == 1
    assert state.counts['return_promotions'] == (2 if promote else 0)
    assert scheduler.kv_cache_manager.record_prefix_cache_stats(requests[0], hit) == hit
    assert 'p' not in state.programs and 'q' in state.programs


def test_only_regular_prefill_uses_headroom_after_a_kv_holder_in_the_same_step():
    sim, scheduler = hybrid_scheduler()
    manager = scheduler.kv_cache_manager
    state = scheduler._cpu_kv
    scheduler.running = [NS()]
    scheduler.kv_holding_waiting.append(NS())
    request = hybrid_request('next')
    scheduler.add_request(request)
    manager.watermark_blocks = 3
    assert scheduler.waiting.peek_request() is request
    assert manager.watermark_blocks == 3
    assert scheduler.schedule(throttle_prefills=True) == (12, True)
    assert scheduler.seen == [('holding', 3), ('WAITING', 12)]
    assert manager.watermark_blocks == 3 and state.native_watermark is None
    assert state.counts['return_watermark_steps'] == 1
    assert state.counts['return_watermark_blocks'] == 12
    assert list(scheduler.waiting) == [request]

    scheduler.fail = True
    with pytest.raises(RuntimeError, match='native failure'):
        scheduler.schedule()
    assert manager.watermark_blocks == 3 and state.native_watermark is None
    scheduler.fail = False
    request.status.name = 'PREEMPTED'
    assert scheduler.schedule()[0] == 3
    request.status.name = 'WAITING'
    sim.t += 30.
    # An aged head cannot be overtaken. It need not evict every active
    # prefix to make progress. Native admission ignores the watermark
    # when no request has been scheduled.
    assert scheduler.schedule()[0] == 12
    assert manager.watermark_blocks == 3


@pytest.mark.parametrize('free,scan,default,enabled,lookup,want', [
    (24, 256, 1, True, True, 12), (25, 256, 1, True, True, 1),
    (10, 6, 1, True, True, 6), (10, 256, 13, True, True, 13),
    (10, 256, 1, False, True, 1), (10, 256, 1, True, False, 1),
])
def test_prefill_watermark_respects_capacity_native_floor_and_active_hashes(
        free, scan, default, enabled, lookup, want):
    _, scheduler = hybrid_scheduler(enabled=enabled, scan=scan)
    scheduler.free = free
    scheduler.running = [NS()]
    manager = scheduler.kv_cache_manager
    manager.watermark_blocks = default
    req = hybrid_request('first')
    req.lookup = lookup
    scheduler.add_request(req)
    assert scheduler.schedule()[0] == want
    assert manager.watermark_blocks == default
    assert scheduler._cpu_kv.counts['regular_head_checks'] == int(want > default)
