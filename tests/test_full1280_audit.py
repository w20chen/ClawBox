import json

import pytest

from clawbox.experiments.full1280_audit import (
    analyze, before_first_checkpoint, breakdown, cohort, early_residency, gpu_summary, native_summary, paired,
    main, runtime_signal_summary, thunderagent_summary, tool_evidence, window,
)


def test_tool_evidence_counts_loss_separately_from_identity_and_request_failures(tmp_path):
    rows = {}
    for name, extra in (
        ('ok', {}), ('drop', {'telemetry_loss_total': 4}), ('flag', {}),
        ('fail', {}), ('missing', {}), ('recovered', {'runtime_trace_recovered_execution_count': 1}),
        ('duplicate', {'expected_execution_ids': ['one', 'one']}),
        ('count', {'policy_execution_count': 3}), ('preflight', {'preflight_rejected_execution_count': 1}),
    ):
        row = breakdown(1., 9., [span('tool.operation', 1., 3.), span('tool.operation', 3., 5.)], [])
        rows[name] = dict(row, session=name, flagged=name == 'flag')
        if name == 'missing':
            continue
        v = dict(valid=True, expected_execution_ids=['one', 'two'], exact_id_join_rate=1.,
                 duplicate_tool_execution_count=0, wrong_session_routing=0,
                 policy_execution_count=2, runtime_envelope_execution_count=2, telemetry_loss_total=0,
                 preflight_rejected_execution_count=0, runtime_trace_recovered_execution_count=0,
                 backend_maintenance_cgroup_fallback_execution_count=0,
                 runtime_trace_execution_count=1, runtime_trace_expected_execution_count=1,
                 runtime_trace_exempt_execution_count=1)
        v.update(extra)
        (tmp_path / name).mkdir()
        (tmp_path / name / 'validation.json').write_text(json.dumps(v))
    report = dict(rows=rows, request_failure_sessions=['fail'])
    e = tool_evidence(tmp_path, report)
    assert e['counts'] == dict(missing=1, unmatched=2, matched_sessions=6, matched_operations=12,
                               loss_counter_total=4, sessions_reporting_loss=1)
    assert e['matched_unflagged']['positions'] == ['ok', 'drop', 'recovered']
    assert e['without_reported_loss_or_recovery']['positions'] == ['ok']
    rows['ok']['session'] = '..'
    with pytest.raises(ValueError, match='session path'):
        tool_evidence(tmp_path, report)


def test_native_counts_attempts_with_failures_late_endings_and_missing_evidence():
    def row(key, phase, start, seconds, status='ok'):
        return dict(request_id=key, phase=phase, started_unix_s=start,
                    status=status, duration_seconds=seconds)

    entries = [
        row('pre', 'cubelet.total', 9, 2),
        row('a', 'cubelet.total', 10, 1),
        row('a', 'cubelet.prepare', 10, .1),
        row('b', 'cubelet.prepare', 11, .2),
        row('b', 'cubelet.total', 11, 240, 'error'),
        row('c', 'cubelet.prepare', 13, .1),
        row('d', 'cubelet.total', 14, 7),
        row('e', 'cubelet.total', 20, 1),
        row(None, 'vm.freeze', 14, 6, 'error'),
        row(None, 'memory.lineage_publish', 16, 8),
    ]
    bounds = dict(origin=10, seconds=10)
    r = native_summary(entries, bounds)
    assert (r['checkpoint_requests'], r['missing_total'], r['missing_prepare']) == (4, 1, 1)
    assert [(e['request_id'], e['total_status'], e['after_cutoff']) for e in r['exceptions']] == [
        ('b', 'error', True), ('c', None, None), ('d', 'ok', True)]
    totals = r['phases']['cubelet.total']
    assert totals['statuses'] == {'error': 1, 'ok': 2}
    assert totals['seconds']['max'] == 240
    assert totals['ok_in_window']['max'] == 1 and totals['after_cutoff'] == 2
    assert r['phases']['vm.freeze']['after_cutoff'] == 0
    assert r['phases']['memory.lineage_publish']['after_cutoff'] == 1
    with pytest.raises(ValueError, match='duplicate'):
        native_summary(entries + [entries[1]], bounds)
    with pytest.raises(ValueError, match='timing'):
        native_summary([row(None, 'vm.freeze', 10, float('nan'))], bounds)


def event(name, t, **kwargs):
    return dict(event=name, session_id='arm-0001', wall_time_ns=int(t*1e9),
                monotonic_time_ns=int((t+10)*1e9), **kwargs)


def span(name, start, end, **kwargs):
    return dict(name=name, start_unix_s=start, end_unix_s=end, **kwargs)


def swap_op(kind, start, duration, generation=1, role='tool'):
    return event('sandbox_paused' if kind == 'checkpoint' else 'sandbox_restored',
                 start+duration, role=role, service_seconds=duration,
                 materialization_reservation_wait_seconds=0.,
                 lifecycle_timing=dict(started_unix_s=start, completed_unix_s=start+duration,
                                       snapshot_generation=generation, status='ok'))


def test_swap_latency_checks_raw_individual_times_and_concurrent_lifecycles():
    # Both pauses are logged late. The lifecycle itself completed in the window.
    rows = [dict(swap_op('checkpoint', 1, .9999999), wall_time_ns=12_000_000_000),
            dict(swap_op('checkpoint', 1.5, 1.1, role='runtime'), wall_time_ns=12_000_000_000),
            swap_op('restore', 3, .5), swap_op('restore', 3.5, .6, role='runtime')]
    gate = analyze(rows, dict(origin=0, seconds=10))['swap']['latency_gate']
    assert gate['passed'] and gate['all'] == gate['paired']
    assert gate['all']['checkpoint']['p50'] == .9999999  # nearest rank, no rounding
    assert gate['all']['checkpoint']['p95'] == 1.1
    assert gate['concurrency']['checkpoint']['peak'] == 2
    assert gate['concurrency']['restore'] == dict(peak=1, mean=pytest.approx(.11))
    rows[2:] = [swap_op('restore', 3, 1.), swap_op('restore', 5, 1.1, role='runtime')]
    gate = analyze(rows, dict(origin=0, seconds=10))['swap']['latency_gate']
    assert not gate['passed'] and not gate['paired']['restore']['passed']


@pytest.mark.parametrize('paired,unmatched', [(.5, 1.), (1., .5)])
def test_swap_latency_requires_both_cohorts_and_exact_pair_identity(paired, unmatched):
    rows = [swap_op('checkpoint', 1, paired), swap_op('restore', 3, .7),
            swap_op('checkpoint', 5, unmatched, 2), swap_op('checkpoint', 6, unmatched, 3),
            swap_op('restore', 7, .5, 2, 'runtime'),
            dict(swap_op('restore', 8, .5, 3), session_id='arm-0002')]
    gate = analyze(rows, dict(origin=0, seconds=10))['swap']['latency_gate']
    assert gate['unmatched'] == dict(checkpoint=2, restore=2)
    assert gate['paired']['checkpoint']['n'] == 1
    assert gate['paired']['checkpoint']['passed'] == (paired < 1)
    assert gate['all']['checkpoint']['passed'] == (unmatched < 1)
    assert not gate['passed']


def test_swap_latency_audits_missing_evidence_and_window_boundaries():
    rows = [swap_op('checkpoint', 1, .3), swap_op('restore', 2, .4),
            swap_op('checkpoint', -.5, 1., 2), swap_op('restore', 9., 2., 2),
            swap_op('restore', 4., 1., 3)]
    rows[-1]['lifecycle_timing']['status'] = 'error'
    bounds = dict(origin=0, seconds=10)
    report = analyze(rows, bounds)
    assert report['anomalies'] == {'spans_origin.checkpoint': 1, 'spans_cutoff.restore': 1,
                                    'failed.restore': 1}
    assert report['swap']['latency_gate']['all']['restore']['n'] == 1
    assert not analyze(rows, dict(bounds, requested=20))['swap']['latency_gate']['passed']
    assert not analyze(rows, dict(bounds, close_reason='missing_close'))['swap']['latency_gate']['passed']
    rows.extend([swap_op('checkpoint', 4., .5, None), swap_op('restore', 5., .5, None),
                 dict(swap_op('checkpoint', 7., .3, 5), lifecycle_timing=None),
                 dict(swap_op('restore', 8., .4, 5), service_seconds=float('nan'))])
    gate = analyze(rows, bounds)['swap']['latency_gate']
    assert gate['paired']['checkpoint']['n'] == 1
    assert gate['evidence_errors'] == {'missing_identity.checkpoint': 1, 'missing_identity.restore': 1,
                                       'missing_timing.checkpoint': 1, 'missing_timing.restore': 1}
    assert not gate['passed']


def test_swap_latency_rejects_inconsistent_timing_and_ambiguous_save():
    rows = [swap_op('checkpoint', 1, .3), swap_op('restore', 2, .4),
            swap_op('checkpoint', 3, .2, 2), swap_op('checkpoint', 4, .2, 2),
            swap_op('restore', 5, .4, 2), swap_op('restore', 6, .3, 3)]
    rows[-1]['lifecycle_timing']['service_seconds'] = 1.3
    gate = analyze(rows, dict(origin=0, seconds=10))['swap']['latency_gate']
    assert gate['evidence_errors'] == {'missing_timing.restore': 1, 'duplicate_identity.checkpoint': 1}
    assert gate['paired']['checkpoint']['n'] == 1
    assert not gate['passed']


def test_swap_latency_cli_requires_opt_in_and_writes_report_before_failure(monkeypatch, tmp_path):
    source = tmp_path/'events.jsonl'
    opened = event('measurement_window_open', 0., origin_unix_s=0., measurement_window_seconds=10.,
                   offered_schedule=[])
    closed = event('measurement_window_closed', 10., actual_observed_seconds=10.,
                   cutoff_reached=True, reason='cutoff')

    def audit(output, rows, *flags):
        source.write_text(''.join(json.dumps(e)+'\n' for e in [opened, *rows, closed]))
        monkeypatch.setattr('sys.argv', ['audit', str(source), '--out', str(tmp_path/output), *flags])
        main()

    audit('resident.json', [])
    with pytest.raises(SystemExit) as exc:
        audit('empty.json', [], '--require-swap-p50')
    assert exc.value.code == 1
    empty = json.loads((tmp_path/'empty.json').read_text())['swap']['latency_gate']
    assert not empty['passed'] and empty['paired']['restore']['n'] == 0
    audit('fast.json', [swap_op('checkpoint', 1, .8), swap_op('restore', 2, .9)], '--require-swap-p50')


def test_common_prefix_uses_service_start_and_separates_late_controller_errors():
    def session(name, second, pos):
        return dict(event(name, second, case_id=str(pos)), session_id=f'arm-{pos}')
    bounds = dict(origin=10., seconds=10.)
    rows = [session('session_dispatched', 10., 1), session('session_dispatched', 12., 2),
            session('agent_runnable', 12., 1), session('agent_runnable', 15., 2)]
    a = analyze(rows + [event('memory_watermark_controller_failed', 20.75)], bounds)
    b = analyze(rows + [event('sandbox_paused', 22., service_seconds=1., role='tool',
                              lifecycle_timing=dict(started_unix_s=15., completed_unix_s=21.)),
                        event('memory_watermark_controller_failed', 20.)], bounds)
    assert a['counts'].get('memory_watermark_controller_failed', 0) == 0
    assert a['post_window_failures'] == [{'event': 'memory_watermark_controller_failed',
                                          'seconds_after_window': .75}]
    assert not b['post_window_failures'] and b['counts']['memory_watermark_controller_failed'] == 1
    assert before_first_checkpoint(a, a) is None
    assert before_first_checkpoint(a, b) == dict(
        seconds=5., reference=dict(dispatched=2, runnable=1), current=dict(dispatched=2, runnable=1))
    c = analyze(rows + [event('sandbox_paused', 16., service_seconds=4., role='tool')], bounds)
    assert before_first_checkpoint(b, c)['reference'] == dict(dispatched=1, runnable=0)
    with pytest.raises(ValueError, match='workload'):
        before_first_checkpoint(b, analyze([dict(rows[0], case_id='other'), *rows[1:]], bounds))


def test_union_clips_queues_and_does_not_count_response_hold():
    result = breakdown(1., 20., [
        span('model.wait', 3., 12.), span('model.response_hold', 12., 18.),
        span('tool.operation', 10., 15.), span('sandbox.tool.checkpoint', 4., 6., operation='checkpoint'),
        span('sandbox.runtime.restore', 15., 18., operation='restore'),
    ], [(0., 2.), [1., 3.], (21., 22.), (14., 16.)])
    assert result == dict(e2e=19., llm=9., tool=3., queue=3., vm=2., extra=2., tool_operations=1,
                          extra_between={'tool_to_final': 2.})


def test_uncovered_gaps_clip_overlaps_and_reconcile_with_original_total():
    row = breakdown(1., 12., [
        span('model.wait', 2., 3.), span('tool.operation', 7., 9.),
        span('tool.operation', 6., 8.), span('model.wait', 10., 13.),
        span('sandbox.runtime.restore', 4., 5., operation='restore'),
    ], [(3., 4.5)])
    assert row['extra_between'] == {'dispatch_to_llm': 1., 'llm_to_tool': 1., 'tool_to_llm': 1.}
    other = breakdown(1., 10., [], [(0., 10.)])
    assert cohort([other])['extra_share_excluding_queue'] is None
    stats = cohort([row, other])
    assert sum(stats['mean_extra_between'].values()) == stats['mean_seconds']['extra'] == 1.5
    assert stats['extra_share_excluding_queue'] == pytest.approx(3./9.5)


def test_early_pairs_merge_overlapping_requests_and_count_censored_tails():
    ready = {('a', 1): 11., ('a', 2): 12., ('b', 3): 13., ('c', 4): 15., ('d', 5): 18.}
    response = {('a', 1): 14., ('a', 2): 15., ('c', 4): 14., ('d', 5): 21.}
    r = early_residency(ready, response, {'b': 17.}, 10., 20.)
    assert r['at_cutoff'] == 1 and r['peak'] == 2 and r['mean'] == 1.
    events = [
        event('gpu_pair_prewarm_ready', 11., request_id='q'),
        event('model_response_ready', 16., request_id='q', response_received_monotonic_s=24.),
    ]
    assert analyze(events, dict(origin=10., seconds=10.))['early_residency']['mean'] == .3
    assert analyze(events, dict(origin=10., seconds=3.))['early_residency']['at_cutoff'] == 1


def test_response_during_checkpoint_uses_claim_once_and_separates_relay_and_pair():
    events = [
        event('model_response_ready', 13., request_id='r', response_received_monotonic_s=22.),
        event('snapshot_response_timing', 16., request_id='r', response_to_runtime_ready_seconds=4.),
        event('sandbox_paused', 15., service_seconds=3., role='tool', request_ids=[],
              victim_selection={'request_ids': ['r']}),
        event('sandbox_paused', 15., service_seconds=2., role='runtime', request_ids=[],
              victim_selection={'request_ids': ['r']}),
        event('model_relay_reconnected', 16., request_id='r', service_seconds=1.),
        event('sandbox_paused', 18., service_seconds=1., role='runtime', request_ids=['next']),
        event('model_relay_reconnected', 19., request_id='next', service_seconds=.1),
        event('model_response_ready', 19.5, request_id='next'),
        event('snapshot_response_timing', 19.6, request_id='next', response_to_runtime_ready_seconds=.1),
        event('sandbox_paused', 19.9, service_seconds=.1, role='tool', request_ids=['pending']),
        event('native_ssh_identity_ready', 11., execution_id='startup-warmup', service_seconds=5.),
        event('native_ssh_identity_ready', 17., execution_id='cmd', service_seconds=2.),
        event('native_ssh_identity_ready', 19., request_id='next', service_seconds=1.),
        event('native_ssh_identity_ready', 17.5, request_id='r', on_response=True, service_seconds=.6),
        event('response_tool_restore_ready', 17.6, request_id='r', elapsed_seconds=2.5),
    ]
    report = analyze(events, dict(origin=10., seconds=10.))
    assert report['affected_responses'] == report['affected_runtime_responses'] == 2
    assert report['affected_from_claim_only'] == report['affected_missing_response_timing'] == 1
    assert report['runtime_relay_matched'] == 2 and report['runtime_relay_in_time'] == 1
    assert report['affected_ready_in_time'] == 0
    assert report['timings']['response_to_runtime_ready_affected']['mean'] == pytest.approx(2.05)
    assert report['timings']['ssh_identity_prewarm']['mean'] == 1.
    assert report['timings']['ssh_identity_admission']['mean'] == 2.
    assert report['timings']['ssh_identity_response']['mean'] == .6
    assert report['timings']['response_tool_restore_ready']['mean'] == 2.5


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
    assert report['runtime_eta_by_admission']['unspecified']['absolute_error']['mean'] == 2.
    assert report['affected_responses'] == 1
    assert not paired(report, report)['positions']
    timing = event('session_placement_timing', 10.5, dropped_spans=133)
    for complete in (False, True):
        if complete:
            timing['resource_queue_accounting_complete'] = True
        reviewed = analyze([timing, *events], dict(origin=10., seconds=15.))
        evidence = reviewed['queue_evidence']
        assert evidence['dropped_details'] == {'session_placement_timing': 133}
        assert evidence['without_reported_truncation']['n'] == int(complete)
        assert evidence['affected_completed_positions'] == ([] if complete else ['0001'])
        assert reviewed['completed'] == report['completed']
    prefix = analyze(events, dict(origin=10., seconds=9.))
    assert prefix['swap']['unmatched_at_cutoff'] == 1
    assert prefix['swap']['matched_local_gib_seconds'] == 0
    assert prefix['anomalies']['spans_cutoff.restore'] == 1
    assert prefix['inflight']['at_cutoff'] == 1
    with pytest.raises(ValueError, match='equal'):
        paired(report, prefix)


def test_balance_charges_warm_mount_once_and_separates_reservation_from_allocation():
    gib = 2**30
    events = [
        event('sandbox_paused', 2, service_seconds=1, role='tool',
              lifecycle_timing=dict(snapshot_generation=1, victim_memory=dict(
                  local_anon_drop_bytes=gib, before=dict(anon_bytes=3*gib), after=dict(anon_bytes=gib)))),
        event('sandbox_restored', 9, service_seconds=1, role='tool',
              lifecycle_timing=dict(snapshot_generation=1), materialization_reservation_wait_seconds=0),
    ]
    for t, size in [(7, 3), (1, 1), (11, 100)]:
        events.append(event('memory_sample', t, warm_allocated_bytes=size*gib, warm_committed_bytes=gib,
                            warm_external_allocated_bytes=gib, shared_live_used_bytes=5*gib))
    for t in (3, 5):
        events.append(event('snapshot_storage_usage', t, shared_allocated_bytes=gib,
                            local_allocated_bytes=gib//4, ssd_cached_bytes=gib//4, pinned_local_bytes=gib//4,
                            workspace_reserved_bytes=gib//2, ssd_allocated_bytes=5*gib))
    def balance(seconds=10):
        return analyze(events, dict(origin=0, seconds=seconds))['swap']['memory_balance']
    b = balance()
    assert b['warm'] == dict(samples=2, max_gap_s=6, leading_s=1, trailing_s=3,
                             warm_growth_gib_s=12, warm_committed_gib_s=10)
    assert b['backing_gib_s'] == 17
    assert b['local_anon']['gross_gib_s'] == 6
    assert b['local_anon']['after_backing_gib_s'] == -11
    assert b['anon']['after_reservation_gib_s'] == -10
    assert balance(7)['unmatched'] == 1 and balance(7)['anon']['gross_gib_s'] == 0
    events.pop()
    assert balance()['backing_gib_s'] is None
    assert balance()['anon']['after_backing_gib_s'] is None


def test_balance_does_not_infer_zero_from_missing_samples_or_missing_drops():
    events = [
        event('sandbox_paused', 2, service_seconds=1, role='tool'),
        event('sandbox_restored', 4, service_seconds=1, role='tool',
              materialization_reservation_wait_seconds=0),
        event('memory_sample', 1, warm_allocated_bytes=0),
        event('memory_sample', 3, warm_external_allocated_bytes=0),
    ]
    b = analyze(events, dict(origin=0, seconds=5))['swap']['memory_balance']
    assert b['matched'] == b['local_anon']['missing'] == 1
    assert b['anon']['gross_gib_s'] is None
    assert b['warm']['warm_growth_gib_s'] is None
    assert b['store']['samples'] == 0 and b['backing_gib_s'] is None


def test_eta_audit_keeps_initial_admission_class_until_relay_readiness():
    stream = [
        event('runtime_restore_forecast', 1., request_id='a', remaining_s=9., speculative=True),
        event('runtime_restore_forecast', 2., request_id='b', remaining_s=1., speculative=False),
        event('model_relay_reconnected', 3.5, request_id='b', service_seconds=.1),
        event('model_relay_reconnected', 8., request_id='a', service_seconds=.1),
        event('runtime_restore_forecast', 9., request_id='c', remaining_s=10., speculative=True),
    ]
    eta = analyze(stream, dict(origin=0., seconds=10.))['runtime_eta_by_admission']
    assert eta['prewarm']['observed']['n'] == 1 and eta['prewarm']['predicted']['mean'] == 9.
    assert eta['prewarm']['absolute_error']['mean'] == 2.
    assert eta['demand']['absolute_error']['mean'] == .5


def test_runtime_queue_eta_requires_one_restore_and_matching_relay_in_window():
    def forecast(t, rid, speculative=True):
        return event('runtime_restore_forecast', t, request_id=rid, remaining_s=9.,
                     speculative=speculative, seconds={'queue': 2.})

    def restore(t, role='runtime'):
        return event('sandbox_restored', t, role=role, service_seconds=.1,
                     lifecycle_timing={'snapshot_generation': t},
                     materialization_reservation_wait_seconds=.5,
                     restore_admission={'speculative': False})

    def relay(t, rid):
        return event('model_relay_reconnected', t, request_id=rid, service_seconds=.1)

    events = [
        forecast(1, 'a'), restore(2, 'tool'), restore(3), relay(4, 'a'),
        forecast(5, 'b', False), restore(6), relay(7, 'b'),
        forecast(8, 'c'), forecast(9, 'd'), restore(10), relay(11, 'd'), relay(12, 'c'),
        forecast(13, 'e'), restore(14), restore(15), relay(16, 'e'),
        forecast(17, 'f'), restore(18), relay(19, 'f'),
    ]
    result = analyze(events, dict(origin=0., seconds=18.5))['runtime_queue_eta']
    assert result['matched'] == 2
    assert result['unmatched'] == dict(forecasts=4, restores=4, relays=3)
    for kind in ('prewarm', 'demand'):
        group = result['by_admission'][kind]
        assert group['predicted']['mean'] == 2.
        assert group['observed']['mean'] == .5
        assert group['error']['mean'] == group['absolute_error']['mean'] == 1.5


def test_storage_counts_physical_increments_and_executed_prefetch_in_window():
    events = [
        event('snapshot_lineage_encode_skipped', 2., reason='encoder_busy'),
        event('snapshot_lineage_encode_submitted', 2.),
        event('snapshot_object_committed', 3., encoding='zstd', tier='ssd',
              encode_cpu_seconds=.25, data_bytes=512, logical_bytes=8192, stored_bytes=128),
        event('snapshot_object_committed', 3., encoding='zstd', tier='shared_compressed',
              encode_cpu_seconds=.25, data_bytes=128, logical_bytes=8192, stored_bytes=192),
        event('snapshot_object_committed', 3., encoding='raw', tier='shared_raw',
              encode_cpu_seconds=.05, data_bytes=128, logical_bytes=8192, stored_bytes=128),
        event('snapshot_lineage_encode_ready', 3., service_seconds=1.),
        event('snapshot_object_tier_changed', 4., tier_from='ssd', tier_to='shared_compressed'),
        event('snapshot_object_move_aborted', 4.5, reason='reader', moved_bytes=4096,
              cpu_seconds=.001, seconds=.01),
        event('snapshot_lineage_encode_wait', 5., reason='restore', wait_seconds=.25),
        event('snapshot_lineage_encode_wait', 5., reason='release', wait_seconds=.75),
        event('snapshot_hot_prefetch_planned', 6., planned_bytes=8192, planned_read_bytes=65536,
              planning_s=.5),
        event('snapshot_hot_prefetch_observed', 6.5, sampled_planned_pages=2, used_prefetched_pages=1),
        event('restore_fault_sample', 7., role='tool', attached_layers=1, demand_faults=3,
              demand_service_s=.04, demand_read_bytes=12288, prefetch_ranges=1,
              prefetch_service_s=.01, prefetch_read_bytes=4096, packed_layers=1,
              demand_decode_s=.002, prefetch_decode_s=.001),
        event('snapshot_lineage_encode_failed', 9.),
    ]
    result = analyze(events, dict(origin=1., seconds=7.))['storage']
    assert result['skipped'] == {'encoder_busy': 1}
    assert result['ready_seconds']['n'] == result['submitted'] == 1
    assert result['failed'] == 0
    assert result['zstd'] == dict(objects=2, data_bytes=640, stored_bytes=320, stored_to_increment=.5)
    assert result['encode_cpu_seconds'] == pytest.approx(.55)
    assert result['wait_seconds']['restore']['mean'] == .25
    assert result['transitions'] == {'ssd->shared_compressed': 1}
    assert result['aborted_moves'] == dict(reader=1)
    assert result['movement']['aborted']['bytes'] == 4096
    assert result['movement']['published']['measured'] == 0
    assert result['prefetch_planned_bytes']['mean'] == 8192
    assert result['prefetch_planned_read_bytes']['mean'] == 65536
    assert result['prefetch_sampled'] == dict(observations=1, sampled=2, used=1, unused=1, hit_rate=.5)
    assert result['restore_faults']['tool']['prefetch_read_bytes']['mean'] == 4096
    assert result['restore_faults']['tool']['with_packed_layers'] == 1
    assert result['restore_faults']['tool']['demand_decode_s']['mean'] == .002
    assert result['restore_faults']['tool']['prefetch_decode_s']['mean'] == .001
    prefix = analyze(events, dict(origin=1., seconds=1.))['storage']
    assert prefix['submitted'] == 1 and prefix['ready_seconds']['n'] == 0
    assert prefix['prefetch_sampled']['hit_rate'] is None
    assert prefix['zstd']['stored_to_increment'] is None and prefix['restore_faults'] == {}


def test_count_only_in_window_agent_tools_and_native_workload_reasons():
    report = analyze([
        event('tool_completed', 2., execution_scope='agent-tool'),
        event('tool_completed', 2., execution_scope='backend-maintenance'),
        event('tool_completed', 2.),
        event('tool_completed', 6., execution_scope='agent-tool'),
        event('replay_workload_unverified', 3., divergences=[
            dict(reason='failure_outcome_changed', workload_assessment=dict(
                workload_reason='test_workload_counts_changed'))]),
    ], dict(origin=1., seconds=4.))
    assert report['agent_tools'] == {'completed': 1, 'per_second': .25}
    assert report['flagged_workload_reasons'] == {'test_workload_counts_changed': 1}


def test_gpu_summary_excludes_cutoff_and_separates_lifetime_counters(tmp_path):
    bounds = dict(origin=100., seconds=10.)
    for i in range(2):
        path = tmp_path / 'clusters' / str(i) / 'output'
        path.mkdir(parents=True)
        cfg = dict(layout=[{}]*6, collaboration_policy='cpu-kv')
        (path/'config.json').write_text(json.dumps(cfg))
        validity = dict(clock=dict(wall_epoch0=99.+i, k=1., v0=2.),
                        collaboration=dict(counts={'native_runtime_delay_applied': 1}))
        (path/'validity.json').write_text(json.dumps(validity))
        kv = dict(first_scheduled=4.5, preempt_wait_s=.05, preemptions=1, local_tokens=3,
                  cached_tokens=5+i, prompt_tokens=10+i)
        (path/'realized.json').write_text(json.dumps([
            dict(t_send=1., finish=4.), dict(t_send=13., finish=None),
            dict(t_send=4., first_token=5., finish=8., kv=kv, output_tokens=20),
            dict(t_send=9., finish=16.), dict(t_send=19., finish=22.)]))
    gpu = gpu_summary(tmp_path, bounds)
    assert gpu['submitted'] == 5 and gpu['completed'] == 2 and gpu['incomplete'] == 3
    assert gpu['scheduling_wait']['mean'] == .5
    assert gpu['time_to_first_token']['mean'] == 1.
    assert gpu['preemptions'] == 2 and gpu['output_tokens'] == 40
    assert gpu['cached_share'] == 11/21 and gpu['local_share'] == 6/21
    assert gpu['clusters'][1]['lifetime_counts']['native_runtime_delay_applied'] == 1
    assert gpu['clusters'][1]['thunderagent'] is None
    cfg['layout'].pop()
    (path/'config.json').write_text(json.dumps(cfg))
    with pytest.raises(ValueError, match='six engines'):
        gpu_summary(tmp_path, bounds)


def test_cpu_yields_are_measured_separately_from_pauses_and_applied_forecasts(tmp_path):
    path = tmp_path/'thunderagent.json'
    path.write_text(json.dumps(dict(
        log=[[1, 'early', [['cpu_yielded_programs', 5]]],
             [3, 'yield', [['cpu_yielded_programs', 2]]],
             [4, 'forced', [['forced_resumes', 1]]],
             [6, 'late', [['cpu_yielded_programs', 8]]]],
        transitions=[[2, 'pause', 'p'], [3, 'pause', 'q'], [5, 'resume', 'p'], [6, 'resume', 'q']],
        waits=[['1', 1, 3], ['2', 3, 5], ['3', 4, 6]], held_at_close=1, engine_lifetime_counts={})))
    stats = thunderagent_summary(path, 2, 5)
    assert stats['cpu_yield_decisions'] == 1 and stats['cpu_yielded_programs'] == 2
    assert stats['pauses'] == 2 and stats['resumes'] == stats['forced_resumes'] == 1
    assert stats['closed_wait_seconds']['n'] == 1 and stats['closed_wait_seconds']['mean'] == 2
    assert stats['held_at_service_close'] == 1


def test_runtime_eta_pairs_by_turn_and_excludes_late_and_ambiguous_updates(tmp_path):
    path = tmp_path/'scheduler-signals.jsonl'
    def signal(turn, received, ready=False, age=.01):
        return dict(program_id='p', turn_id=turn, observed_at=received-age, received_at=received,
                    event='runtime.ready' if ready else 'runtime.restore_eta', remaining_s=9., valid_for_s=8.)
    events = [signal(1, 1.), signal(1, 7., True), signal(2, 6., age=1.1), signal(2, 11., True),
              signal(3, 7.), signal(3, 8.), signal(4, 7., True), signal(5, 5.), signal(6, 8.)]
    path.write_text(''.join(json.dumps(e)+'\n' for e in events))
    turns = {('p', i): dict(finish=5., scheduler=dict(tool_names=['exec'])) for i in range(1, 4)}
    turns['p', 5] = dict(finish=5., scheduler=dict(tool_names=[]))
    stats = runtime_signal_summary(path, turns, dict(ready_grace_s=1., pause_horizon_s=5.), 0., 10.)
    assert stats['counts'] == dict(received=6, before_finish=1, before_finish_far_at_receipt=1,
                                   with_tools=1, no_tools=1, no_tools_far_at_receipt=1, ambiguous=2,
                                   missing_or_earlier_ready=2, no_finished_turn=1)
    assert stats['finish_to_ready_seconds']['mean'] == pytest.approx(1.99)
    assert stats['ready_without_forecast'] == 1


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
