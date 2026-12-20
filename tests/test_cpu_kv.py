from collections import Counter
from types import SimpleNamespace as NS

from clawbox.integrations.cpu_kv import CpuKVSpec
from serving_sim.policies.cpu_kv import CpuKVState, IdlePrefix
from serving_sim.policies.collaboration import configure_collaboration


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
