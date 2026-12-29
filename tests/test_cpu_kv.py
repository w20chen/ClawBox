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
