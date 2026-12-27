from threading import Lock

import pytest

from clawbox.experiments.control_timing import AgentGapTiming, span, timed_lock, trace_callback


def test_event_writer_concurrent_nested_snapshots_and_audit_window(tmp_path):
    import json
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from clawbox.experiments.full1280_audit import window
    from clawbox.experiments.measurements import EventWriter

    path = tmp_path / 'events.jsonl'
    writer = EventWriter(path, session_case_ids={'session': 'case'})
    barrier = Barrier(128)

    def produce(worker):
        detail = {'index': None, 'text': '中文\n"'}
        row = dict(event='tool_admission_timing', session_id='session', worker=worker, spans=[detail])
        barrier.wait(timeout=30)
        for index in range(128):
            detail['index'] = index
            writer.write(row)
            detail['index'] = -1
        row.clear()

    try:
        writer.write(dict(event='measurement_window_open', measurement_window_seconds=1,
                          origin_unix_s=1, offered_schedule=[]))
        with ThreadPoolExecutor(max_workers=128) as pool:
            list(pool.map(produce, range(128)))
        writer.write(dict(event='measurement_window_closed', actual_observed_seconds=1,
                          reason='done', cutoff_reached=True))
    finally:
        writer.close()
    assert window(path, None)['close_reason'] == 'done'
    rows = list(map(json.loads, path.read_text().splitlines()))
    assert [row['sequence_no'] for row in rows] == list(range(128 * 128 + 2))
    expected = [0] * 128
    for row in rows[1:-1]:
        worker = row['worker']
        assert row['case_id'] == 'case'
        assert row['spans'] == [{'index': expected[worker], 'text': '中文\n"'}]
        expected[worker] += 1
    assert expected == [128] * 128


def test_agent_gap_summary_consumes_each_boundary_once(monkeypatch):
    gaps = AgentGapTiming(0)
    assert not any(gaps.summary().values())
    monkeypatch.setattr('time.monotonic_ns', lambda: second * 10**9)
    for second, event in [(2, 'agent_runnable'), (5, 'model_start'),
                          (7, 'model_response_delivered'), (8, 'tool_request'),
                          (10, 'tool_admitted'), (11, 'tool_completed'),
                          (13, 'tool_request'), (14, 'tool_admitted'), (15, 'tool_completed'),
                          (19, 'model_start'), (20, 'model_response_delivered'),
                          (22, 'tool_admitted'), (24, 'model_start'),
                          (26, 'model_response_delivered'), (33, 'final_response_observed')]:
        gaps.mark(event)
    assert gaps.summary() == {
        'dispatch_to_agent_runnable_seconds': 2, 'dispatch_to_agent_runnable_count': 1,
        'agent_runnable_to_first_model_request_seconds': 3, 'agent_runnable_to_first_model_request_count': 1,
        'model_response_delivered_to_next_tool_admit_seconds': 5,
        'model_response_delivered_to_next_tool_admit_count': 2,
        'tool_completed_to_next_action_seconds': 6, 'tool_completed_to_next_action_count': 2,
        'last_model_response_to_final_response_seconds': 7, 'last_model_response_to_final_response_count': 1,
    }


def test_timing_keeps_nested_spans_and_emits_after_unlock():
    events = []
    lock = Lock()

    def emit(event):
        assert lock.acquire(blocking=False)
        lock.release()
        events.append(event)

    @trace_callback('completed', emit, 's', request_fields=('phase',))
    def callback(request):
        with timed_lock(lock, 'accounting'):
            with span('sample'):
                return {'status': 'COMPLETED'}

    assert callback({'execution_id': 'e', 'phase': 'start'}) == {'status': 'COMPLETED'}
    assert len(events) == 1
    event = events[0]
    assert event['execution_id'] == 'e'
    assert event['phase'] == 'start'
    spans = {s['stage']: s for s in event['spans']}
    assert spans.keys() == {'accounting.wait', 'accounting.hold', 'sample', 'callback'}
    assert spans['callback']['start_ns'] <= spans['sample']['start_ns']
    assert spans['sample']['end_ns'] <= spans['callback']['end_ns']
    assert all(s['thread_cpu_ns'] >= 0 for s in spans.values())


def test_failed_callback_preserves_error_and_resets_timing_context():
    events = []

    @trace_callback('completed', events.append, 's')
    def callback(request):
        with span('failed'):
            raise ValueError('original')

    with pytest.raises(ValueError, match='original'):
        callback({'execution_id': 'e'})
    assert events[0]['status'] == 'error'
    before = list(events[0]['spans'])
    with span('outside'):
        pass
    assert events[0]['spans'] == before


def test_gc_intervals_are_scoped_and_correlated_without_logging_in_gc():
    import gc
    from clawbox.experiments.control_timing import monitor_gc
    before = list(gc.callbacks)
    events = []

    @trace_callback('completed', events.append, 's')
    def callback(request):
        gc.collect()

    with monitor_gc():
        callback({'execution_id': 'gc'})
    assert gc.callbacks == before
    assert any(s['generation'] == 2 for s in events[0]['gc_intervals'])
    assert all(s['end_ns'] >= s['start_ns'] for s in events[0]['gc_intervals'])


def test_worker_defers_cycles_and_collects_them_after_execution():
    import gc
    import weakref
    from clawbox.experiments.control_timing import worker_cyclic_gc

    class Cycle:
        pass

    previous = gc.isenabled()
    with pytest.raises(ValueError, match='worker failed'):
        with worker_cyclic_gc(False):
            assert not gc.isenabled()
            value = Cycle()
            value.self = value
            retained = weakref.ref(value)
            del value
            assert retained() is not None
            raise ValueError('worker failed')
    assert retained() is None
    assert gc.isenabled() == previous


def test_worker_automatic_gc_restores_the_prior_disabled_setting():
    import gc
    from clawbox.experiments.control_timing import worker_cyclic_gc
    previous = gc.isenabled()
    gc.disable()
    try:
        with worker_cyclic_gc(True):
            assert gc.isenabled()
        assert not gc.isenabled()
    finally:
        (gc.enable if previous else gc.disable)()


def test_condition_reacquisition_is_separate_from_condition_sleep():
    from threading import Condition
    from clawbox.experiments.admission_lock import AdmissionLock
    events = []
    condition = Condition(AdmissionLock())

    @trace_callback('admission', events.append, 's')
    def callback(request):
        with condition:
            with condition:
                with span('condition_wait', reasons=['configured_memory_budget']):
                    condition.wait(0.001)
                assert condition._is_owned()

    callback({'execution_id': 'e'})
    spans = events[0]['spans']
    wait = next(s for s in spans if s['stage'] == 'condition_wait')
    reacquire = next(s for s in spans if s['stage'] == 'admission.condition.reacquire')
    assert wait['start_ns'] <= reacquire['start_ns'] <= reacquire['end_ns'] <= wait['end_ns']
    assert wait['reasons'] == ['configured_memory_budget']
    assert wait['status'] == 'ok'


def test_bounded_trace_retains_root_and_reports_missing_spans():
    from clawbox.experiments.control_timing import trace_scope
    events = []
    with trace_scope('collection', events.append, 's'):
        for _ in range(8200):
            with span('file'):
                pass
    assert len(events[0]['spans']) == 8192
    assert events[0]['dropped_spans'] == 9
    assert events[0]['spans'][-1]['stage'] == 'callback'


@pytest.mark.parametrize('details', [True, False])
def test_overflow_preserves_arbitration_queue_and_intersecting_locks(details, monkeypatch):
    from itertools import count
    from clawbox.experiments import control_timing as timing
    ticks = count(0, 1000000)
    monkeypatch.setattr(timing.time, 'monotonic_ns', lambda: next(ticks))
    events = []
    with timing.timing_details(details), timing.trace_scope('session_placement_timing', events.append, 's'):
        with timing.capture_spans():
            with span('prepare.total'):
                with span('placement.arbitration_wait'):
                    with span('admission.condition.reacquire'):
                        with span('admission.lock.acquire'):
                            pass
            with span('admission.condition_wait', reasons=['fifo_predecessor']):
                with span('admission.lifecycle_reacquire'):
                    pass
                # The nested lock falls out of the detail buffer before the wait closes.
                for _ in range(8300):
                    with span('sampler.stop'):
                        pass
            for _ in range(8300):
                with span('admission.lock.acquire'):
                    pass
        with span('placement.cpu_capacity_wait'):
            pass
    e, = events
    assert e['resource_queue_accounting_complete'] and e['dropped_spans'] > 8200
    assert ('spans' in e) == details
    if details:
        assert len(e['spans']) == 8192
    assert e['preparation_resource_queue_wait_seconds'] == pytest.approx(.002)
    assert e['queue_wait_seconds_by_reason'] == pytest.approx({
        'placement.arbitration_wait': .002, 'fifo_predecessor': 16.602, 'placement.cpu_capacity_wait': .001})
    assert e['resource_queue_wait_seconds'] == pytest.approx(16.605)
    assert len(e['resource_queue_intervals']) == 5
    assert e['control_stage_seconds']['admission.lock.acquire'] == pytest.approx(8.301)
    assert e['control_stage_seconds']['sampler.stop'] == pytest.approx(8.3)


def test_light_timing_retains_resource_wait_without_gc_or_detail_payload():
    import gc
    from clawbox.experiments.control_timing import monitor_gc, timing_details, trace_scope
    before = list(gc.callbacks)
    events = []
    with timing_details(False), monitor_gc():
        assert gc.callbacks == before
        with trace_scope('admission', events.append, 's'):
            with span('prepare.total'):
                with span('admission.condition_wait'):
                    with span('admission.condition.reacquire'):
                        with span('admission.lock.acquire'):
                            pass
                for _ in range(8200):
                    with span('unneeded_detail'):
                        pass
    event = events[0]
    assert 'spans' not in event and 'gc_intervals' not in event
    assert event['dropped_spans'] == 0
    assert 0 <= event['preparation_resource_queue_wait_seconds'] <= event['preparation_seconds']
    assert event['preparation_seconds'] <= event['duration_seconds']


def test_light_timing_attributes_control_work_without_counting_it_as_queue():
    from clawbox.experiments.control_timing import timing_details, trace_scope
    events = []
    with timing_details(False), trace_scope('completion', events.append, 's'):
        with span('sampler.stop'):
            with span('sampler.fault_counters'):
                sum(range(100))
        with span('model_response.snapshot_outcome'):
            with span('admission.lock.acquire'):
                pass
    event = events[0]
    assert event['resource_queue_wait_seconds'] == 0
    assert event['resource_queue_intervals'] == []
    assert 'spans' not in event
    stages = event['control_stage_seconds']
    assert stages['sampler.stop'] >= stages['sampler.fault_counters'] >= 0
    assert stages['model_response.snapshot_outcome'] >= stages['admission.lock.acquire'] >= 0
    assert stages.keys() == event['control_stage_cpu_seconds'].keys()


def test_light_resource_wait_excludes_nested_lock_reacquisition_once():
    from clawbox.experiments.control_timing import _resource_wait_seconds, _resource_wait_intervals
    records = [dict(stage=stage,start_ns=a,end_ns=b) for stage,a,b in (
        ('admission.condition_wait',0,100),
        ('admission.condition.reacquire',70,100),
        ('admission.lock.acquire',75,95),
        ('admission.condition_wait',110,200),
        ('admission.lock.acquire',180,190),
    )]
    assert _resource_wait_seconds(records,0,200) == pytest.approx(150/1e9)
    assert _resource_wait_seconds(records,50,150) == pytest.approx(60/1e9)
    assert _resource_wait_intervals(records,0,200) == [(0,70),(110,180),(190,200)]
    assert _resource_wait_intervals(records,50,150) == [(50,70),(110,150)]


def test_model_response_light_timing_separates_resource_and_lifecycle_waits():
    from clawbox.experiments.control_timing import timing_details, trace_scope
    events = []
    with timing_details(False):
        with trace_scope('model_response_timing', events.append, 's', request_id='r'):
            with timed_lock(Lock(), 'model_response.lifecycle'):
                with span('admission.condition_wait', reasons=['configured_memory_budget']):
                    pass
                with span('restore.service'):
                    pass
    event = events[0]
    assert event['request_id'] == 'r'
    assert event['started_unix_s'] <= event['completed_unix_s']
    assert 0 <= event['lifecycle_lock_wait_seconds'] <= event['duration_seconds']
    assert event['resource_queue_wait_seconds'] == event['queue_wait_seconds_by_reason']['configured_memory_budget']
    assert event['lifecycle_lock_wait_seconds'] + event['resource_queue_wait_seconds'] <= event['duration_seconds']
    assert event['dropped_spans'] == 0 and 'spans' not in event
    waits = event['resource_queue_intervals']
    assert all(event['started_unix_s'] <= a <= b <= event['completed_unix_s'] for a,b in waits)
    assert sum(b-a for a,b in waits) == pytest.approx(event['resource_queue_wait_seconds'], abs=1e-6)


def test_resource_wait_intervals_union_nested_waits_and_crossing_locks():
    from clawbox.experiments.control_timing import _resource_wait_intervals
    records = [dict(stage=stage,start_ns=a,end_ns=b) for stage,a,b in (
        ('admission.condition_wait',0,100),
        ('admission.eviction_wait',20,80),
        ('admission.condition_wait',150,200),
        ('admission.lock.acquire',-10,10),
        ('admission.condition.reacquire',90,170),
        ('admission.lock.acquire',195,250),
    )]
    assert _resource_wait_intervals(records,0,200) == [(10,90),(170,195)]
