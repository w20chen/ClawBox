"""Deterministic transfer, lifetime and resource tests without the native simulator."""
import heapq
from types import SimpleNamespace as Obj

import pytest

from clawbox.integrations.return_cache import ReturnCacheSpec
from serving_sim.policies.collaboration import configure_collaboration
from serving_sim.policies.return_cache import ReturnCache


class Clock:
    t = 0.

    def __init__(self):
        self.events = []
        self.serial = 0

    def push(self, t, kind, fn):
        self.serial += 1
        heapq.heappush(self.events, (t, self.serial, fn))

    def advance(self, t):
        while self.events and self.events[0][0] <= t:
            self.t, _, fn = heapq.heappop(self.events)
            fn()
        self.t = t


class Pool:
    hash_block_size = 64
    num_gpu_blocks = 32
    cached_block_hashes_by_block = {}

    def __init__(self):
        self.cached_block_hash_to_block = self
        self.cache = {}
        self.free = 32
        self.keys = [b'hash' + i.to_bytes(4, 'big') for i in range(2)]
        for i, key in enumerate(self.keys):
            self.cache[key] = Obj(block_hash=key, block_id=i, is_null=False, ref_cnt=0,
                                  block_hash_num_tokens=32768)
        self.free_block_queue = Obj(fake_free_list_head=Obj(next_free_block=self.cache[self.keys[0]]))

    def get_one_block(self, key):
        return self.cache.get(key)

    def contain(self, key, bid):
        return key in self.cache and self.cache[key].block_id == bid

    def find_longest_cache_hit(self, hashes, n):
        if all(k in self.cache for k in self.keys):
            return tuple([self.cache[k]] for k in self.keys), 32768, 0
        return ([], []), 0, 0

    def get_num_free_blocks(self):
        return self.free

    def touch(self, blocks):
        self.free -= len(blocks)
        for b in blocks:
            b.ref_cnt += 1

    def get_new_blocks(self, count):
        self.free -= count
        return [Obj(block_id=10+i, ref_cnt=1) for i in range(count)]

    def _insert_block_hash(self, key, block, tokens):
        self.cache[key] = block

    def free_blocks(self, blocks):
        self.free += len(blocks)
        for b in blocks:
            b.ref_cnt -= 1


def fixture(**options):
    pool = Pool()
    group = Obj(kv_cache_spec=Obj(page_size_bytes=1 << 20), layer_names=['a', 'b'])
    manager = Obj(block_pool=pool, coordinator=pool, kv_cache_config=Obj(kv_cache_groups=[group, group]))
    profile = Obj(estimate_seconds=lambda n: 5.)
    scheduler = Obj(kv_cache_manager=manager, _continuum=Obj(estimator=Obj(_cache_miss_profile=lambda: profile)))
    card = Obj(ingress_free=0., egress_free=0., parts=[Obj(w=Obj(lookup=lambda *a: Obj(hit_length=0)))],
               mooncake_consts=dict(
        put_rate=4 << 20, get_rate=4 << 20, put_lat_s=0., get_lat_s=0.))
    cache = ReturnCache(Obj(sim=Clock(), card=card, v=Obj(sched=scheduler)),
                        ReturnCacheSpec(**options).model_dump())
    return cache


def request(job='x', turn=1, tools=None):
    return Obj(job_id=job, continuum_step_index=turn, this_func_calls=['exec'] if tools is None else tools,
               num_computed_tokens=32800, num_prompt_tokens=32768, num_tokens=32801, block_hashes=[b'h'] * 512)


def ready(cache, turn=1, tool='exec'):
    cache.tool_finished(dict(program_id='x', turn_id=turn, tool_names=[tool], observed_at=cache.sim.t))


def test_signal_after_expiry_of_gpu_pin_only_loads_missing_group_at_dma_completion():
    c = fixture()
    c.finished(request())
    c.sim.advance(31)
    assert c.used == 4 << 20
    key = c.pool.keys[1]
    del c.pool.cache[key]
    ready(c, turn=2)
    ready(c, tool='ssh_backend_maintenance')
    assert not c.counts['load_bytes']
    ready(c)
    ready(c)
    assert c.counts['load_bytes'] == 2 << 20
    c.sim.advance(31.49)
    assert key not in c.pool.cache
    c.sim.advance(31.5)
    assert key in c.pool.cache and c.used == 0 and c.pool.free == 32
    c.arrive(request(turn=2))
    assert not c.entries and c.counts['matched_prefix_tokens'] == 32768


@pytest.mark.parametrize('phase', ['store', 'load'])
def test_cancel_in_flight_preserves_accounting_and_never_resurrects(phase):
    c = fixture()
    c.finished(request())
    c.sim.advance(5.2 if phase == 'store' else 31.)
    c.pool.cache.clear()
    ready(c)
    c.discard('x')
    assert c.used == 4 << 20
    c.sim.advance(130.)
    assert not c.pool.cache and not c.used and c.pool.free == 32


def test_protect_cap_expiry_and_unsupported_turns():
    c = fixture(budget_mib=4)
    c.finished(request('parallel', tools=['exec', 'exec']))
    c.finished(request('fs', tools=['read']))
    c.finished(request())
    c.finished(request('y'))
    c.sim.advance(7)
    assert list(c.entries) == ['x'] and c.used == c.limit
    c.sim.advance(125)
    ready(c)
    assert not c.entries and not c.used and not c.counts['loads']


def test_source_eviction_while_saving_and_idle_hbm_skip():
    c = fixture()
    c.finished(request())
    c.sim.advance(5.1)
    c.pool.cache.clear()
    c.sim.advance(6)
    assert c.counts['source_evicted'] == 1 and not c.used
    c = fixture()
    head = c.pool.free_block_queue.fake_free_list_head
    for i in range(4):
        head.next_free_block = head = Obj(block_hash=None, block_id=i, next_free_block=None)
    c.finished(request())
    c.sim.advance(6)
    assert c.counts['low_pressure'] == 1 and not c.counts['store_bytes']


@pytest.mark.parametrize('reason', ['resident', 'ingress', 'memory', 'slow', 'mooncake'])
def test_skip_unprofitable_loads(reason):
    c = fixture()
    c.finished(request())
    c.sim.advance(31)
    if reason != 'resident':
        c.pool.cache.clear()
    if reason == 'ingress':
        c.card.ingress_free = 32
    if reason == 'memory':
        c.pool.free = 4
    if reason == 'slow':
        c.card.mooncake_consts['get_rate'] = 1 << 19
    if reason == 'mooncake':
        c.mooncake.lookup = lambda *a: Obj(hit_length=32768)
    ready(c)
    assert not c.counts['load_bytes'] and not c.used


def test_timer_control_and_early_ready_respect_same_gate():
    for trigger in ('timer', 'tool-finished'):
        c = fixture(trigger=trigger)
        c.finished(request())
        c.sim.advance(25)
        c.pool.cache.clear()
        if trigger == 'tool-finished':
            ready(c)
        c.sim.advance(29.99)
        assert not c.counts['load_bytes']
        c.sim.advance(31)
        assert c.counts['loads'] == 1


def test_invalid_configuration():
    with pytest.raises(ValueError, match='window'):
        ReturnCacheSpec(ttl_seconds=25)
    with pytest.raises(ValueError, match='Mooncake'):
        configure_collaboration(dict(scheduling_policy='continuum', layout=[dict(role='A')]),
                                'joint-kv', return_cache={})


def test_early_completion_and_return_during_copy():
    c = fixture()
    c.finished(request())
    c.sim.advance(1.)
    ready(c)
    c.sim.advance(6.)
    assert not c.used and not c.counts['store_bytes']
    c.finished(request(turn=2))
    c.sim.advance(37.)
    c.pool.cache.clear()
    ready(c, turn=2)
    c.arrive(request(turn=3))
    c.sim.advance(39.)
    assert c.counts['late_copies'] == 1
    assert not c.pool.cache and not c.used and c.pool.free == 32
