"""Replay a joined run's realized prompt tokens and exact send times on the offline event queue."""
from __future__ import annotations
import json
from pathlib import Path
import sys
import numpy as np
from serving_sim.client.client import Sim
from serving_sim.client.client import Session
from serving_sim.workload.call import Call
from serving_sim.workload.workload import Workload
from serving_sim.workload.workload import TaskSpec
from serving_sim.workload.workload import Step
from serving_sim.workload.workload import prefix_keys
from serving_sim.engine.config import load_params


class FixedSim(Sim):
    def on_response(self, call):
        self.finished[call.uid] = dict(first_token=call.first_token + self.token_return_s(call, first_token=True), finish=self.t)


def replay(path: Path) -> dict:
    cfg = json.loads((path/'config.json').read_text())
    rows = json.loads((path/'realized.json').read_text())
    # Each call's prompt length and prefix keys; earlier runs kept token_ids in realized.json.
    if 'token_ids' in rows[0]:
        prompts = ((i, np.asarray(r['token_ids'], dtype=np.uint32)) for i, r in enumerate(rows))
    else:
        from serving_sim.joined.realized import read
        prompts = ((i, ids) for i, ids, _ in read(path, rows))
    for index, ids in prompts:
        rows[index]['prompt'] = (*prefix_keys(ids), len(ids))
        rows[index].pop('token_ids', None)
    validity = json.loads((path/'validity.json').read_text())
    observed = json.loads((path/'client-observations.json').read_text())
    client = {(r['session_id'], r['request_id']): r for r in observed}
    cfg['agent_policy'] = None
    cfg['stop_s'] = None
    sim = FixedSim(cfg, load_params(cfg), Workload(np.array([], dtype=np.uint32), []))
    sim.t = validity['clock']['v0']
    sim.finished = {}
    sessions = {}
    uids = {}
    def arrive(row, index):
        sid = row['session_id']
        if sid not in sessions:
            task = TaskSpec(len(sessions), sid, 0, [], row['t_send'])
            session = Session(sid, task, True, row['t_send'])
            session.admitted = row['t_send']
            sim.sessions.append(session)
            sessions[sid] = session
        session = sessions[sid]
        keys, whole, length = row['prompt']
        step = len(session.task.steps)
        session.task.steps.append(Step(0, length, row['output_tokens'], 0., '', row['reasoning_output_tokens']))
        sim.uid += 1
        call = Call(sim.uid, sid, session, step, keys, whole, length, row['output_tokens'], '', row['t_send'],
                    row['t_send'] + sim.frontend_s(length), reasoning_output_tokens=row['reasoning_output_tokens'])
        call.request_id = row['request_id']
        uids[index] = call.uid
        session.calls.append(call)
        sim._dispatch(call)
    for index, row in enumerate(rows):
        sim.push(row['t_send'], 'call', lambda r=row, i=index: arrive(r, i))
    while sim.events and len(sim.finished) < len(rows):
        t, _, kind, obj = sim.events.pop()
        sim.process_event(t, kind, obj)
    c = validity['clock']
    # Client observations are epoch seconds: the service clock re-anchored at its epoch origin.
    from serving_sim.joined.joined import PacedClock
    clock = PacedClock(c['v0'], c['k'], c['wall_epoch0'], c.get('warmup_k'), c.get('warmup_until'))
    allowed = validity['lag']['max_s'] * max(c['k'], c.get('warmup_k') or 0.)
    errors = []
    for index, row in enumerate(rows):
        got = sim.finished[uids[index]]
        for field in ('first_token', 'finish'):
            observation = client[row['session_id'], row['request_id']]
            wall_field = field + '_wall_s'
            target = clock.virtual(observation[wall_field]) if wall_field in observation else observation[field]
            diff = abs(got[field] - target)
            errors.append(diff)
            if diff > allowed + 1e-9:
                raise AssertionError(f'{row["request_id"]} {field}: {diff} virtual s > measured lag {allowed}')
    result = dict(calls=len(rows), max_virtual_difference_s=max(errors), measured_lag_virtual_s=allowed)
    (path/'equivalence.json').write_text(json.dumps(result, indent=2))
    print('offline equivalence:', json.dumps(result))
    return result


if __name__ == '__main__':
    replay(Path(sys.argv[1]))
