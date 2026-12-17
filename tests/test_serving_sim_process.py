import json
from types import SimpleNamespace

import pytest

from clawbox.experiments.spec import InferenceSpec, ServingSimLaunchSpec
from clawbox.experiments.serving_sim_process import (
    ServingSimProcess, serving_sim_cluster_layouts,
)


def configuration():
    return dict(model='test', serving_sim_catalog_manifest='/manifest.json',
                base_url='http://127.0.0.1:8000', serving_sim_launch=dict(
        venv='/venv', trace_catalog='/catalog.json',
        cpu_affinity=[240, 241, 242, 243], cores=4, topology='8A'))


@pytest.mark.parametrize('field,value', [('cores', 3), ('cpu_affinity', [0, 0, 1, 2]),
    ('cache_dir', 'relative'), ('hf_hub_cache', 'relative'),
    ('shutdown_timeout_seconds', 0), ('nofile', 0),
    ('forecast_interval_seconds', 0), ('forecast_interval_seconds', 2.),
    ('forecast_window_seconds', float('inf')), ('forecast_validity_seconds', .5),
    ('tpot_ms', 0), ('tpot_ms', float('inf')), ('tpot_ms', True),
    ('decode_time_scale', -1), ('decode_time_scale', float('nan'))])
def test_launch_rejects_invalid_environment_contract(field, value):
    config = configuration()
    config['serving_sim_launch'][field] = value
    with pytest.raises(ValueError):
        InferenceSpec(backend='serving_sim', configuration=config)


@pytest.mark.parametrize('base', ['http://remote:8000', 'https://localhost:8000', 'http://localhost/wrong'])
def test_managed_service_cannot_adopt_remote_or_mismatched_endpoint(base):
    config = configuration()
    config['base_url'] = base
    with pytest.raises(ValueError):
        InferenceSpec(backend='serving_sim', configuration=config)


def test_cluster_port_range_must_fit():
    config = configuration()
    config['base_url'] = 'http://127.0.0.1:65530'
    config['serving_sim_launch']['cluster_count'] = 16
    with pytest.raises(ValueError, match='ports exceed'):
        InferenceSpec(backend='serving_sim', configuration=config)


def test_cluster_layouts_use_independent_ports_and_round_robin_cpus(tmp_path):
    config = configuration()
    config['serving_sim_launch'].update(
        cluster_count=16, cores=8, cpu_affinity=list(range(240, 248)),
    )
    spec = InferenceSpec(backend='serving_sim', configuration=config)
    launch = spec.configuration['serving_sim_launch']
    layouts = serving_sim_cluster_layouts(
        config, ServingSimLaunchSpec.model_validate(launch),
        tmp_path / 'gpu-service',
    )
    assert [row['port'] for row in layouts] == list(range(8000, 8016))
    assert [row['cpu_affinity'] for row in layouts] == [
        [cpu] for cpu in list(range(240, 248)) * 2
    ]
    assert {row['cores'] for row in layouts} == {1}
    assert layouts[0]['output'] == tmp_path / 'gpu-service/clusters/000/output'
    assert layouts[-1]['log'] == tmp_path / 'gpu-service/clusters/015/service.log'


def test_single_cluster_keeps_the_existing_cpu_and_artifact_layout(tmp_path):
    service = ServingSimProcess(configuration(), tmp_path)
    layout = service.layouts[0]
    assert layout['port'] == 8000
    assert layout['cpu_affinity'] == [240, 241, 242, 243]
    assert layout['cores'] == 4
    assert layout['output'] == tmp_path / 'gpu-service/output'


@pytest.mark.parametrize('knobs', [{}, {'tpot_ms': 20.}, {'decode_time_scale': 2.}])
def test_decode_timing_reaches_every_managed_cluster(tmp_path, knobs):
    config = configuration()
    config['serving_sim_launch'].update(cluster_count=2, **knobs)
    service = ServingSimProcess(config, tmp_path)
    for layout in service.layouts:
        command = service._command(layout)
        for name in ('decode_time_scale', 'tpot_ms'):
            flag = '--' + name.replace('_', '-')
            if name in knobs:
                assert float(command[command.index(flag) + 1]) == knobs[name]
            else:
                assert flag not in command
        assert command[command.index('--k') + 1] == '1'


def test_decode_timing_modes_are_exclusive():
    config = configuration()
    config['serving_sim_launch'].update(tpot_ms=20., decode_time_scale=2.)
    with pytest.raises(ValueError, match='mutually exclusive'):
        InferenceSpec(backend='serving_sim', configuration=config)


@pytest.mark.parametrize('policy', ['native', 'continuum', 'thunderagent'])
def test_scheduling_policy_reaches_managed_service(policy, tmp_path):
    config = configuration()
    config['serving_sim_launch']['scheduling_policy'] = policy
    service = ServingSimProcess(config, tmp_path)
    command = service._command(service.layouts[0])
    assert command[command.index('--scheduling-policy') + 1] == policy


def test_forecast_parameters_reach_managed_service(tmp_path):
    config = configuration()
    values = dict(forecast_interval_seconds=.2, forecast_window_seconds=3.,
                  forecast_validity_seconds=1.)
    config['serving_sim_launch'].update(values)
    service = ServingSimProcess(config, tmp_path)
    command = service._command(service.layouts[0])
    for name, value in values.items():
        assert float(command[command.index('--' + name.replace('_', '-')) + 1]) == value


@pytest.mark.parametrize('scheduler', ['thunderagent', 'continuum'])
def test_joint_kv_settings_reach_managed_service(tmp_path, scheduler):
    config = configuration()
    config['serving_sim_launch'].update(
        scheduling_policy=scheduler, collaboration_policy='joint-kv',
        return_cache={'budget_mib': 2048, 'trigger': 'demand'},
        collaboration_forecast_horizon_seconds=40., collaboration_event_grace_seconds=7.,
        collaboration_late_grace_seconds=3.,
    )
    service = ServingSimProcess(config, tmp_path)
    command = service._command(service.layouts[0])
    assert command[command.index('--collaboration-policy') + 1] == 'joint-kv'
    assert json.loads(command[command.index('--return-cache') + 1]) == dict(
        budget_mib=2048, trigger='demand', min_tokens=16384, protect_after_seconds=5.,
        prefetch_after_seconds=30., ttl_seconds=120.)
    for key, value in [('forecast-horizon', 40.), ('event-grace', 7.), ('late-grace', 3.)]:
        assert float(command[command.index(f'--collaboration-{key}-seconds') + 1]) == value
    assert '--collaboration-short-output-tokens' not in command


@pytest.mark.parametrize('invalid', [
    {'return_cache': {}},
    {'collaboration_policy': 'joint-kv'},  # native
    {'collaboration_policy': 'joint'},
    {'collaboration_short_output_tokens': 128},
])
def test_launch_rejects_invalid_collaboration(invalid):
    config = configuration()
    config['serving_sim_launch'].update(invalid)
    with pytest.raises(ValueError, match='collaboration|joint-kv'):
        InferenceSpec(backend='serving_sim', configuration=config)


def test_manual_service_rejects_removed_settings_and_native_joint_kv(capsys):
    from clawbox.integrations.serving_sim import main
    for flag, value in [('--collaboration-policy', 'joint-sjf'),
                        ('--collaboration-short-output-tokens', '128')]:
        with pytest.raises(SystemExit) as error:
            main(['serve', flag, value])
        assert error.value.code == 2
        assert flag in capsys.readouterr().err
    assert main(['serve', '--collaboration-policy', 'joint-kv']) == 2
    assert '--scheduling-policy thunderagent or continuum' in capsys.readouterr().err


def test_removed_refill_fields_rejected_and_no_flags_forwarded(tmp_path):
    config = configuration()
    service = ServingSimProcess(config, tmp_path)
    assert not any('cpu-refill' in arg for arg in service._command(service.layouts[0]))
    config['serving_sim_launch']['cpu_refill_mode'] = 'off'
    with pytest.raises(ValueError):
        InferenceSpec(backend='serving_sim', configuration=config)


@pytest.mark.parametrize('flags', [['--tpot-ms', 'nan'], ['--decode-time-scale', '0']])
def test_manual_decode_timing_rejects_invalid_values(flags, capsys):
    from clawbox.integrations.serving_sim import main
    assert main(['serve', *flags]) == 2
    assert 'positive and finite' in capsys.readouterr().err


@pytest.mark.parametrize('invalid_cluster', [None, 1])
def test_multi_cluster_stop_requires_and_aggregates_every_final_report(
    tmp_path, invalid_cluster,
):
    config = configuration()
    config['serving_sim_launch'].update(
        cluster_count=2, cores=2, cpu_affinity=[240, 241],
    )
    service = ServingSimProcess(config, tmp_path)
    service.processes = [
        SimpleNamespace(returncode=0, poll=lambda: 0),
        SimpleNamespace(returncode=0, poll=lambda: 0),
    ]
    service.identities = [None, None]
    service.logs = [None, None]
    for index, layout in enumerate(service.layouts):
        layout['output'].mkdir(parents=True)
        (layout['output']/'clawbox-persistence.json').write_text(json.dumps(dict(
            finalized=True, native_close_succeeded=index != invalid_cluster,
        )))
        (layout['output']/'validity.json').write_text(
            '{"prompt_source":"actual","lag":{"p99_s":0.4},"non_physical":{"tpot_ms":20}}'
        )
        (layout['output']/'realized.json').write_text('[]')
        (layout['output']/'realized-inputs.jsonl').touch()
        (layout['output']/'realized-tokens.bin').touch()
    result = service.stop()
    assert result['stopped']
    if invalid_cluster is None:
        assert result['finalized']
        assert result['validity']['cluster_count'] == 2
        assert result['validity']['prompt_source'] == 'actual'
        assert len(result['validity']['clusters']) == 2
        assert 'warning_threshold_exceeded' not in result['validity']
        for row in result['validity']['clusters']:
            assert row['non_physical'] == {'tpot_ms': 20}
            assert row['lag'] == {'p99_s': .4}
            assert 'warning_threshold_exceeded' not in row
    else:
        assert not result['finalized']
        assert result['clusters'][0]['finalized']
        assert not result['clusters'][1]['finalized']
        assert 'cluster 1' in result['shutdown_error']['chain'][0]['message']


def test_stop_refuses_reused_pid_and_preserves_failure_receipt(tmp_path, monkeypatch):
    service = ServingSimProcess(configuration(), tmp_path)
    service.root.mkdir()
    service.identity = dict(pid=123, create_time=1.)
    service.process = SimpleNamespace(pid=123, returncode=None, poll=lambda: None)
    def forbidden():
        pytest.fail('must not signal an unrelated process')
    monkeypatch.setattr('psutil.Process', lambda pid: SimpleNamespace(create_time=lambda: 2., terminate=forbidden))
    receipt = service.stop()
    assert not receipt['stopped'] and not receipt['finalized']
    assert 'identity changed' in receipt['shutdown_error']['chain'][0]['message']
    assert service.stop() == receipt
    assert json.loads((service.root/'process.json').read_text()) == receipt


@pytest.mark.parametrize('native_close', [False, True])
def test_finalized_marker_requires_successful_native_close(tmp_path, native_close):
    service = ServingSimProcess(configuration(), tmp_path)
    service.out.mkdir(parents=True)
    service.process = SimpleNamespace(returncode=0, poll=lambda: 0)
    (service.out/'clawbox-persistence.json').write_text(json.dumps(dict(finalized=True, native_close_succeeded=native_close)))
    (service.out/'validity.json').write_text('{"prompt_source":"actual"}')
    (service.out/'realized.json').write_text('[]')
    (service.out/'realized-inputs.jsonl').touch()
    (service.out/'realized-tokens.bin').touch()
    result = service.stop()
    assert result['finalized'] == native_close
    assert ('shutdown_error' in result) != native_close


@pytest.mark.parametrize('requested', [False, True])
def test_uvicorn_signal_exit_requires_requested_stop_and_saved_reports(tmp_path, requested):
    import signal
    service = ServingSimProcess(configuration(), tmp_path)
    service.out.mkdir(parents=True)
    service.process = SimpleNamespace(returncode=-int(signal.SIGTERM), poll=lambda: -int(signal.SIGTERM))
    if requested:
        service.receipt['shutdown_signal'] = int(signal.SIGTERM)
    (service.out/'clawbox-persistence.json').write_text(json.dumps(dict(finalized=True, native_close_succeeded=True)))
    (service.out/'validity.json').write_text('{"prompt_source":"actual"}')
    (service.out/'realized.json').write_text('[]')
    (service.out/'realized-inputs.jsonl').touch()
    (service.out/'realized-tokens.bin').touch()
    assert ('shutdown_error' in service.stop()) != requested


@pytest.mark.parametrize('missing', ['realized-inputs.jsonl', 'realized-tokens.bin'])
def test_final_reports_require_incremental_inputs(tmp_path, missing):
    from clawbox.experiments.serving_sim_process import final_reports
    (tmp_path/'validity.json').write_text('{"prompt_source":"actual"}')
    for name in ('realized.json', 'realized-inputs.jsonl', 'realized-tokens.bin'):
        if name != missing:
            (tmp_path/name).touch()
    with pytest.raises(RuntimeError, match=missing):
        final_reports(tmp_path)
