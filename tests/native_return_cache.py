"""Synthetic return-cache regression for the installed vLLM simulator on Linux.

Run once per scheduler and trigger in a fresh process. The native allocator is
deliberately filled and drained. This is a mechanism test, not a throughput run.
"""
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import numpy as np

from serving_sim.engine.topology import configure, standard
from serving_sim.joined.joined import (
    Call, JoinedSim, PromptState, Session, Step, TaskSpec, Workload, load_params, prefix_keys,
)
from serving_sim.policies.collaboration import CollaborationPolicy, configure_collaboration
from serving_sim.policies.config import configure_policy


def run(name, trigger):
    cfg = configure(standard('2A'))
    profile = Path('serving_sim/params/continuum/qwen36-r2-sim-prefill.json')
    configure_policy(cfg, name, profile if name == 'continuum' else None)
    enabled = trigger != 'off'
    configure_collaboration(cfg, 'joint-kv', return_cache={'trigger': trigger} if enabled else None)
    cfg.update(request_signals=False, kv_census_s=0, replacements=False, echo_prompt_ids=False)
    sim = JoinedSim(cfg, load_params(cfg), Workload(np.array([], dtype=np.uint32), []))
    sim.service = SimpleNamespace(completed=lambda x: None, tokens=lambda *a: None)
    policy = CollaborationPolicy(sim, cfg['collaboration'])
    assert set(sim.kv_pool.segment_bytes.values()) == {(48 if enabled else 52) << 30}

    def step():
        now, _, kind, obj = sim.events.pop()
        sim.process_event(now, kind, obj)

    def advance(t):
        while sim.events and sim.events[0][0] <= t:
            step()
        sim.t = t

    def call(session, turn, length):
        keys, whole = prefix_keys(np.arange(length, dtype=np.uint32))
        session.task.steps.append(Step(0, length, 32, 0, '', None))
        sim.uid += 1
        r = Call(sim.uid, session.rid, session, turn - 1, keys, whole, length, 32, '',
                 sim.t, sim.t + sim.frontend_s(length))
        r.continuum = dict(job_id=session.rid, is_last_step=False,
                           this_func_calls=['exec'] if turn == 1 else [], step_index=turn)
        session.calls.append(r)
        sim._dispatch(r)
        while r.finish is None:
            assert sim.t - r.t_send < 60
            step()
        return r

    sid = 'demo'
    session = Session(sid, TaskSpec(0, sid, 0, [], 0), True, 0, prompt_state=PromptState())
    session.admitted = 0
    sim.sessions.append(session)
    first = call(session, 1, 32768)
    engine = first.engine
    state = engine.v.sched._continuum
    cache = state.return_cache
    pool = engine.v.sched.kv_cache_manager.block_pool
    end = first.finish
    advance(end + 4.8)
    hold = pool.get_new_blocks(max(0, pool.get_num_free_blocks() - 90))
    advance(end + 5.5)
    pool.free_blocks(hold)
    if enabled:
        entry = cache.entries[sid]
        assert entry.pages and 0 < cache.used <= cache.limit
    advance(end + 28)
    state.expire()
    assert not state.pins
    pool.free_blocks(pool.get_new_blocks(pool.get_num_free_blocks()))
    if enabled:
        assert cache._lookup(entry)[1] == 0
    advance(end + 31)
    policy.observe(dict(event='tool.finished', program_id=sid, turn_id=1, tool_names=['exec'],
                        tool_call_id=1, observed_at=sim.t))
    advance(end + 31.5)
    if enabled:
        assert bool(cache._lookup(entry)[1]) == (trigger != 'demand')
    second = call(session, 2, 33024)
    assert second.engine is engine
    assert (second.local_hit >= 16384) == enabled
    if enabled:
        assert cache.used == 0 and not cache.entries
        assert cache.counts['loads'] == 1 and cache.counts['matched_prefix_tokens'] == second.local_hit
    print('RESULT', json.dumps(dict(policy=name, trigger=trigger, local=second.local_hit,
                                   cached=second.num_cached, ttft=second.first_token - second.t_send,
                                   stats=cache.stats() if enabled else {})), flush=True)


if __name__ == '__main__':
    run(*sys.argv[1:])

