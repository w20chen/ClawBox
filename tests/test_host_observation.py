from clawbox.experiments.host_kb import HostKnowledgeManager  # initialize upstream imports
from clawbox.experiments.knowledge.observation import compact_observation
from clawbox.experiments.knowledge.protocol import learning_records
from tool_resource.runtime_kb import _target_values


def test_compact_targets_keep_measured_zero_imputation_and_guest_source():
    call = {'command': 'sleep 1', 'eligible_for_kb': True, 'clauses': [
        {'bin': 'sleep', 'argv': ['sleep', '1'], 'ts_start': 2., 'ts_end': 3.,
         'latency_ms': 1000., 'provenance': {'cpu_time_ns': 0}}]}
    stats = dict(ts_start=2., ts_end=3., duration_ms=1000, cpu_time_seconds=0.,
        cpu_source='cgroup-v2-cpu.stat', cgroup_attachment_verified=True,
        memory_eligible=True, memory_baseline_bytes=100, memory_total_peak_bytes=100,
        memory_extra_peak_bytes=0, memory_environment_id='guest-1',
        memory_measurement='guest_memtotal_minus_memavailable', memory_timeline=[[2., 100], [2.1, 100]])
    payload = compact_observation(call=call, artifact={'cleanup': 'ok', 'collection_validity': 'valid'},
        stats=stats, repository='repo', session_id='pair', execution_id='exec', receipt='receipt',
        command=call['command'], exit_code=0)
    completed, rows = learning_records(payload)
    assert completed.memory_measurement == 'guest_memtotal_minus_memavailable'
    assert payload['call_provenance']['cpu_time_seconds'] == 'observed'
    assert payload['call_provenance']['memory_extra_peak_bytes'] == 'observed'
    assert payload['call_provenance']['cpu_peak_cores'] == 'unavailable'
    assert 'cpu_peak_cores' not in _target_values(completed)
    assert rows[0].memory_extra_peak_bytes == 0
    assert 'memory_extra_peak_bytes' not in rows[0].imputed_targets
    assert 'cpu_peak_cores' not in rows[0].imputed_targets
    assert 'cpu_time_seconds' not in rows[0].imputed_targets
    assert 'memory_timeline' not in str(payload)


def test_compact_rss_restores_integer_bytes_after_decimal_mb_round_trip():
    for size in (0, 32_038_912, 66_437_120):
        payload = compact_observation(
            call={'command': 'find', 'clauses': [],
                  'call_resource': {'sampled_peak_rss_mb': size / 1_000_000,
                                    'availability': {'memory': 'ok'}}},
            artifact={}, stats={'ts_start': 1., 'ts_end': 2.}, repository='repo',
            session_id='pair', execution_id='exec', receipt='receipt', command='find', exit_code=0)
        assert type(payload['call']['sampled_peak_rss_bytes']) is int
        assert payload['call']['sampled_peak_rss_bytes'] == size
        assert payload['call']['sampled_peak_rss_eligible']


def test_cancelled_execution_is_censored_without_timeout_label():
    payload = compact_observation(call={'command': 'sleep 1', 'clauses': []},
        artifact={}, stats={'ts_start': 1., 'ts_end': 2.}, repository='repo', session_id='pair',
        execution_id='exec', receipt='receipt', command='sleep 1', exit_code=130, cancelled=True)
    completed, _ = learning_records(payload)
    assert completed.censored
    assert not completed.confirmed_timeout
    assert completed.timeout_duration_lower_bound_ms is None


def test_collector_finalizes_in_memory_and_retains_only_when_requested(tmp_path):
    from clawbox.experiments.knowledge.collector import HostClauseTelemetryCollector
    def collector(name):
        return HostClauseTelemetryCollector.unavailable(repo='repo', artifact_path=tmp_path/name,
                                                        reason='test unavailable collector')
    value = collector('no-file.json').finalize(write_artifact=False)
    assert value['version'] == 2
    assert not (tmp_path/'no-file.json').exists()
    kept = collector('diagnostic.json').finalize(write_artifact=True)
    import json
    assert json.loads((tmp_path/'diagnostic.json').read_text()) == kept


def test_guest_collector_maps_only_the_supervised_payload(tmp_path, monkeypatch):
    import runpy
    from pathlib import Path
    from unittest.mock import Mock

    import pytest

    script = Path(__file__).resolve().parents[1] / 'scripts' / 'clawbox-guest-collector.py'
    service = runpy.run_path(str(script))['CollectorService']
    factory = Mock()
    monkeypatch.setitem(service.begin.__globals__, 'ClauseTelemetryCollector', factory)
    guest = service(token='x' * 32, artifact_root=tmp_path, max_active=2, pmu_enabled=False)
    request = dict(execution_id='exec-1', command='pytest', execution_command='exec observer',
                   cgroup_path=str(tmp_path), trusted_root_pid=42, transparent_supervisor=True)
    with pytest.raises(ValueError, match='invalid_mapping_command'):
        guest.begin(request)
    with pytest.raises(ValueError, match='invalid_transparent_supervisor'):
        guest.begin(dict(request, transparent_supervisor='false'))
    guest.begin(dict(request, mapping_command='pytest -q'))
    begin = factory.return_value.begin_tool_call
    begin.assert_called_once_with('exec-1', 'pytest', execution_command='exec observer',
                                  mapping_command='pytest -q', transparent_supervisor=True)
    guest.begin(dict(request, execution_id='exec-2', transparent_supervisor=False,
                     execution_command='pytest -q'))
    begin.assert_called_with('exec-2', 'pytest', execution_command='pytest -q')
