import json

import pytest

from clawbox.experiments.full1280_audit import analyze, breakdown, paired, window


def event(name, t, **kwargs):
    return dict(event=name, session_id='arm-0001', wall_time_ns=int(t*1e9),
                monotonic_time_ns=int((t+10)*1e9), **kwargs)


def span(name, start, end, **kwargs):
    return dict(name=name, start_unix_s=start, end_unix_s=end, **kwargs)


def test_union_clips_queues_and_does_not_count_response_hold():
    result = breakdown(1., 20., [
        span('model.wait', 3., 12.), span('model.response_hold', 12., 18.),
        span('tool.operation', 10., 15.), span('sandbox.tool.checkpoint', 4., 6., operation='checkpoint'),
        span('sandbox.runtime.restore', 15., 18., operation='restore'),
    ], [(0., 2.), [1., 3.], (21., 22.), (14., 16.)])
    assert result == dict(e2e=19., llm=9., tool=3., queue=3., vm=2., extra=2., tool_operations=1)


def test_agent_time_includes_swap_and_ignores_future_cleanup():
    def op(name, t, **values):
        return event(name, t, role='runtime', service_seconds=2.,
                     lifecycle_timing=dict(started_unix_s=t-2, completed_unix_s=t,
                         snapshot_generation=1, tier_from='cold', status='ok',
                         victim_memory=dict(local_anon_drop_bytes=2**29, after=dict(populated=0))),
                     **values)
    events = [
        event('session_dispatched', 10., case_id='a'),
        event('agent_runnable', 11.),
        event('model_wait_started', 12., request_id='q'),
        op('sandbox_paused', 14., request_ids=['q']),
        event('runtime_restore_forecast', 15., request_id='q', remaining_s=4.),
        event('model_response_ready', 20., request_id='q', response_received_monotonic_s=29.),
        op('sandbox_restored', 20., materialization_reservation_wait_seconds=3.,
           restore_admission=dict(speculative=False, started_monotonic_s=25.,
                                  promoted_monotonic_s=27., granted_monotonic_s=28.)),
        event('model_relay_reconnected', 21., request_id='q', service_seconds=.7),
        event('snapshot_response_timing', 21., request_id='q', prewarm_started=True,
              response_to_runtime_ready_seconds=2.),
        event('final_response_observed', 22., observed_unix_s=22.),
        event('replay_workload_unverified', 23., divergences=[{'workload_reason': 'unknown'}]),
        event('session_complete', 24., valid=True),
        event('session_timing', 31., time_spans=[span('model.wait', 12., 19.)]),
    ]
    report = analyze(events, dict(origin=10., seconds=15.))
    assert report['completed']['n'] == 1 and report['unflagged']['n'] == 0
    assert report['rows']['0001']['extra'] == 5.
    assert report['inflight']['mean'] == pytest.approx(11/15)
    assert report['swap']['matched_local_gib_seconds'] == 2.
    assert report['swap']['overlap']['restore']['share'] == .5
    assert report['timings']['restore_wait_after_demand']['mean'] == 1.
    assert report['timings']['runtime_eta_error']['mean'] == -2.
    assert report['affected_responses'] == 1
    assert not paired(report, report)['positions']
    prefix = analyze(events, dict(origin=10., seconds=9.))
    assert prefix['swap']['unmatched_at_cutoff'] == 1
    assert prefix['swap']['matched_local_gib_seconds'] == 0
    assert prefix['anomalies']['spans_cutoff.restore'] == 1
    assert prefix['inflight']['at_cutoff'] == 1
    with pytest.raises(ValueError, match='equal'):
        paired(report, prefix)


def test_window_does_not_invent_observation_time(tmp_path):
    events = tmp_path/'events.jsonl'
    opened = event('measurement_window_open', 0., origin_unix_s=0., measurement_window_seconds=900.,
                   offered_schedule=[dict(scheduled_offset_seconds=x) for x in (0, 10, 80)])
    closed = event('measurement_window_closed', 30., actual_observed_seconds=30.,
                   cutoff_reached=False, reason='operator_stop')
    events.write_text(json.dumps(opened)+'\n')
    with pytest.raises(ValueError, match='closed'):
        window(events, None)
    events.write_text(json.dumps(opened)+'\n'+json.dumps(event('agent_runnable', 32.))+'\n')
    assert window(events, 30.)['close_reason'] == 'missing_close'
    with pytest.raises(ValueError, match='insufficient'):
        window(events, 40.)
    events.write_text(json.dumps(opened)+'\n'+json.dumps(closed)+'\n')
    bounds = window(events, 900.)
    assert bounds['seconds'] == 30. and bounds['offered'] == 2
    assert window(events, 5.)['offered'] == 1
