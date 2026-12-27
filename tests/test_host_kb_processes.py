from concurrent.futures import ThreadPoolExecutor, Future
from dataclasses import asdict
from dataclasses import dataclass
from pathlib import Path
import time
import threading

import pytest

from clawbox.experiments.knowledge.processes import ProcessKnowledgeManager
from test_host_kb import setup_manager, prediction_payload
from tool_resource.runtime_kb import CompletedCall, training_target_provenance


def metadata(repo, models, command, digest):
    return {'models': models}


def configured_metadata(repo, models, command, digest):
    import gc
    import sys
    assert gc.isenabled()
    assert abs(sys.getswitchinterval()-.005)<1e-8
    return metadata(repo, models, command, digest)


def test_owner_honors_worker_scheduling_configuration(tmp_path):
    setup_manager(tmp_path)
    manager = ProcessKnowledgeManager(seed_path=tmp_path/'seed',root=tmp_path/'configured',
        run_id='run',attempt_id='attempt',arm_id='arm',clawtune_revision='test',
        metadata=configured_metadata,processes=1,cyclic_gc_enabled=True,
        thread_switch_interval_seconds=.005)
    try:
        manager.reserve('a','repo')
        assert manager.predict('a',prediction_payload())['scope_generation']==0
    finally:
        manager.close()


def manager_at(tmp_path, **kwargs):
    return ProcessKnowledgeManager(seed_path=tmp_path/'seed', root=tmp_path/'process-kb',
        run_id='run', attempt_id='attempt', arm_id='arm', clawtune_revision='test',
        metadata=metadata, processes=2, **kwargs)


def test_async_receipt_is_pending_not_applied_and_conflicting_retry_fails(monkeypatch):
    from clawbox.experiments.knowledge import protocol
    monkeypatch.setattr(protocol, 'validate_message', lambda *_: None)
    manager = object.__new__(ProcessKnowledgeManager)
    manager._observations = {}
    manager._observations_lock = threading.Lock()
    future = Future()
    submitted = []
    manager.submit = lambda *args: (submitted.append(args), future)[1]
    payload = dict(session_id='a', execution_id='exec', value=[1])
    assert manager.enqueue_observation('a', payload) == dict(
        status='queued', scope_generation=0, update_state='pending')
    payload['value'].append(2)
    assert submitted[0][2]['value'] == [1]  # caller mutation cannot change queued evidence
    with pytest.raises(ValueError, match='different learning payload'):
        manager.enqueue_observation('a', payload)
    assert len(submitted) == 1
    future.set_result(dict(status='accepted', scope_generation=1))
    manager.drain_observations('a')
    assert manager.enqueue_observation('a', dict(session_id='a', execution_id='exec', value=[1]))['scope_generation'] == 1


def test_async_scope_summary_drains_only_the_selected_session():
    manager = object.__new__(ProcessKnowledgeManager)
    manager._observations_lock = threading.Lock()
    accepted, failed = Future(), Future()
    accepted.set_result({'status': 'accepted'})
    failed.set_exception(OSError('commit failed'))
    manager._observations = {('a', 'one'): ('digest', accepted), ('b', 'two'): ('digest', failed)}
    manager.submit = lambda operation, session: accepted
    assert manager.scope_summary('a') == {'status': 'accepted'}
    with pytest.raises(RuntimeError, match='b/two: OSError: commit failed'):
        manager.scope_summary('b')


def test_async_commit_failure_is_reported_at_drain(monkeypatch):
    manager = object.__new__(ProcessKnowledgeManager)
    manager._observations_lock = threading.Lock()
    failed = Future()
    failed.set_exception(OSError('journal unavailable'))
    manager._observations = {('a', 'exec'): ('digest', failed)}
    with pytest.raises(RuntimeError, match='journal unavailable'):
        manager.drain_observations('a')


@pytest.mark.parametrize('update_threads', [0, 2])
@pytest.mark.parametrize('asynchronous', [False, True])
def test_process_ownership_commit_retry_recovery_and_equivalence(tmp_path, update_threads, asynchronous):
    reference = setup_manager(tmp_path)()
    manager = manager_at(tmp_path, update_threads=update_threads)
    pids = [owner.process.pid for owner in manager.owners]
    try:
        for session in ('a', 'b'):
            reference.reserve(session, 'repo')
            manager.reserve(session, 'repo')
        request = prediction_payload()
        predicted = manager.predict('a', request)
        assert predicted['prediction'] == reference.predict('a', request)['prediction']
        assert manager.predict('a', request) == predicted
        receipt = predicted['prediction_receipt']
        claim = dict(execution_id='exec', prediction_receipt=receipt,
                     command=request['command'], command_sha256=request['command_sha256'])
        with ThreadPoolExecutor(max_workers=8) as pool:
            claims = list(pool.map(lambda _: manager.claim('a', claim), range(8)))
        assert all(value == claims[0] for value in claims)
        call = CompletedCall('repo', 'exec', 'sleep 1', 1., 4.)
        observation = {k:v for k,v in request.items()
                       if k not in ('event_id', 'tool_call_id', 'logical_owner', 'command_context', 'raw_params')}
        observation.update(execution_id='exec', prediction_receipt=receipt, call=asdict(call), clauses=[],
            call_provenance=training_target_provenance(call),
            quality=dict(collection_validity='valid', cleanup='ok', loss_total=0, reason=None))
        with ThreadPoolExecutor(max_workers=8) as pool:
            submit = manager.enqueue_observation if asynchronous else manager.observe
            acknowledgements = list(pool.map(lambda _: submit('a', observation), range(8)))
        manager.drain_observations('a')
        if asynchronous:
            assert {v['status'] for v in acknowledgements} <= {'accepted', 'queued'}
            assert {v['scope_generation'] for v in acknowledgements} <= {0, 1}
        else:
            assert sum(v['status']=='accepted' for v in acknowledgements) == 1
            assert {v['scope_generation'] for v in acknowledgements} == {1}
        assert manager.scope_summary('b')['generation'] == 0
        assert manager.summary()['scopes']['a']['generation'] == 1
        metrics = manager.metrics
        assert any(v['operation']=='journal_wait' for v in metrics)
        queues = [v for v in metrics if v['operation'] == 'owner_queue']
        assert queues
        for row in queues:
            stages = [row[key] for key in ('parent_outbox_seconds', 'ipc_seconds',
                'child_inbox_seconds', 'session_serial_seconds')]
            assert all(value >= 0 for value in stages)
            assert sum(stages) == pytest.approx(row['seconds'], abs=1e-8)
            assert row['request_operation'] and row['request_sequence'] > 0
    finally:
        manager.close()
    assert all(not owner.process.is_alive() for owner in manager.owners)
    restarted = manager_at(tmp_path, update_threads=update_threads)
    try:
        restarted.reserve('a', 'repo')
        assert restarted.observe('a', observation)['status'] == 'duplicate'
        with pytest.raises(ValueError, match='different learning payload'):
            restarted.observe('a', {**observation, 'call': {**observation['call'], 'ts_end': 5.}})
        assert restarted.scope_summary('a')['generation'] == 1
    finally:
        restarted.close()


def test_dead_owner_fails_pending_requests_without_hanging(tmp_path):
    setup_manager(tmp_path)
    manager = manager_at(tmp_path)
    try:
        manager.reserve('a', 'repo')
        owner = manager._owner('a')
        owner.process.terminate()
        owner.process.join(5)
        owner.reader.join(5)
        with pytest.raises(RuntimeError, match='owner exited'):
            manager.predict('a', prediction_payload())
    finally:
        manager.close()


@dataclass
class SlowJournalMetadata:
    marker: str

    def __call__(self, repo, models, command, digest):
        from clawbox.experiments.host_kb import HostKnowledgeManager
        original = HostKnowledgeManager._append
        if not getattr(original, 'test_slow', False):
            marker = Path(self.marker)
            def append(manager, scope, row):
                if scope.identity['session_id']=='a' and row['kind']=='claim':
                    marker.write_text('waiting')
                    deadline = time.monotonic()+10
                    while not marker.with_suffix('.release').exists():
                        if time.monotonic()>deadline:
                            raise TimeoutError('test journal was not released')
                        time.sleep(.01)
                return original(manager, scope, row)
            append.test_slow = True
            HostKnowledgeManager._append = append
        return metadata(repo, models, command, digest)


def test_journal_wait_blocks_own_pair_but_not_another_pair(tmp_path):
    setup_manager(tmp_path)
    marker = tmp_path/'journal'
    manager = ProcessKnowledgeManager(seed_path=tmp_path/'seed', root=tmp_path/'process-kb',
        run_id='run', attempt_id='attempt', arm_id='arm', clawtune_revision='test',
        metadata=SlowJournalMetadata(str(marker)), processes=1)
    try:
        for session in ('a','b'):
            manager.reserve(session,'repo')
        request = prediction_payload()
        receipt = manager.predict('a',request)['prediction_receipt']
        claim = manager.submit('claim','a',dict(execution_id='exec', prediction_receipt=receipt,
            command=request['command'],command_sha256=request['command_sha256']))
        deadline = time.monotonic()+5
        while not marker.exists() and time.monotonic()<deadline:
            time.sleep(.01)
        assert marker.exists()
        same_pair = manager.submit('predict','a',{**request,'tool_call_id':'next'})
        other = manager.submit('predict','b',prediction_payload('b')).result(timeout=3)
        assert other['scope_generation']==0
        assert not same_pair.done() and not claim.done()
        held_at = time.monotonic()
        time.sleep(.05)
        marker.with_suffix('.release').touch()
        claim.result(timeout=3)
        same_pair.result(timeout=3)
        rows = [row for row in manager.metrics if row['operation'] == 'owner_queue'
                and row['session_id'] == 'a' and row['request_operation'] == 'predict']
        assert rows[-1]['session_serial_seconds'] >= .05
        assert rows[-1]['started_monotonic'] < held_at
    finally:
        marker.with_suffix('.release').touch()
        manager.close()


@dataclass
class HeldObservationMetadata:
    marker: str
    fail_commit: bool

    def __call__(self, repo, models, command, digest):
        from clawbox.experiments.knowledge.host import PrivateKnowledge
        from clawbox.experiments.host_kb import HostKnowledgeManager
        if not getattr(PrivateKnowledge.successor, 'test_held', False):
            marker = Path(self.marker)
            successor = PrivateKnowledge.successor
            append = HostKnowledgeManager._append
            fail_commit = self.fail_commit

            def hold(stage, *, compute=False):
                marker.with_suffix('.'+stage).touch()
                deadline = time.monotonic()+10
                while not marker.with_suffix('.'+stage+'_release').exists():
                    if time.monotonic()>deadline:
                        raise TimeoutError('observation test was not released')
                    if not compute:
                        time.sleep(.005)
                    # The compute case deliberately keeps Python busy. Other
                    # predictions must progress despite the shared GIL.

            def prepare(view, call, clauses):
                hold('compute', compute=True)
                return successor(view, call, clauses)

            def commit(manager, scope, row):
                if row['kind']=='observe':
                    hold('journal')
                    failed = marker.with_suffix('.failed')
                    if fail_commit and not failed.exists():
                        failed.touch()
                        raise OSError('injected durable append failure')
                return append(manager, scope, row)

            prepare.test_held = True
            PrivateKnowledge.successor = prepare
            HostKnowledgeManager._append = commit
        return metadata(repo, models, command, digest)


@pytest.mark.parametrize('fail_commit', [False, True])
def test_observation_lane_preserves_pair_order_and_durable_publication(tmp_path, fail_commit):
    setup_manager(tmp_path)
    marker=tmp_path/'observation'
    manager=ProcessKnowledgeManager(seed_path=tmp_path/'seed',root=tmp_path/'process-kb',
        run_id='run',attempt_id='attempt',arm_id='arm',clawtune_revision='test',
        metadata=HeldObservationMetadata(str(marker),fail_commit),processes=1,update_threads=2)
    def wait_for(stage):
        deadline=time.monotonic()+5
        while not marker.with_suffix('.'+stage).exists() and time.monotonic()<deadline:
            time.sleep(.005)
        assert marker.with_suffix('.'+stage).exists()
    try:
        for sid in ('a','b'):manager.reserve(sid,'repo')
        request=prediction_payload();receipt=manager.predict('a',request)['prediction_receipt']
        manager.claim('a',dict(execution_id='exec',prediction_receipt=receipt,
            command=request['command'],command_sha256=request['command_sha256']))
        call=CompletedCall('repo','exec','sleep 1',1.,4.)
        payload={k:v for k,v in request.items() if k not in
            ('event_id','tool_call_id','logical_owner','command_context','raw_params')}
        payload.update(execution_id='exec',prediction_receipt=receipt,call=asdict(call),clauses=[],
            call_provenance=training_target_provenance(call),
            quality=dict(collection_validity='valid',cleanup='ok',loss_total=0,reason=None))
        observation=manager.submit('observe','a',payload)
        wait_for('compute')
        same=manager.submit('predict','a',{**request,'tool_call_id':'after'})
        assert manager.submit('predict','b',prediction_payload('b')).result(timeout=2)['scope_generation']==0
        assert not same.done() and not observation.done()
        marker.with_suffix('.compute_release').touch()
        wait_for('journal')
        assert manager.submit('predict','b',{**prediction_payload('b'),'tool_call_id':'later'}).result(timeout=2)['scope_generation']==0
        assert not same.done() and not observation.done()
        marker.with_suffix('.journal_release').touch()
        if fail_commit:
            with pytest.raises(RuntimeError,match='OSError: injected durable append failure'):
                observation.result(timeout=3)
            assert same.result(timeout=3)['scope_generation']==0
            assert manager.observe('a',payload)['scope_generation']==1
        else:
            assert observation.result(timeout=3)['scope_generation']==1
            assert same.result(timeout=3)['scope_generation']==1
        assert manager.scope_summary('a')['generation']==1
        assert manager.scope_summary('b')['generation']==0
    finally:
        for stage in ('compute','journal'):marker.with_suffix('.'+stage+'_release').touch()
        manager.close()
