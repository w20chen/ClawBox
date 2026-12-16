"""Class/duration decisions, VM-level sharing and prediction plumbing."""
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from clawbox.experiments import mpam
from clawbox.experiments.spec import MpamClassPolicy
from clawbox.experiments.priority import PriorityDomain, tool_duration_prediction, tool_call_cpu_applies
from clawbox.experiments.prediction import prediction_requires_memory, resolve_command_prediction
from clawbox.experiments.spec_types import AdmissionPolicy


def policy():
    path = Path(__file__).resolve().parents[1] / 'configs/experiments/llc/archive/class-duration-v1-20261217/baseline-mpam.yaml'
    return MpamClassPolicy.model_validate(yaml.safe_load(path.read_text())['mechanisms']['placement']['mpam_class_policy'])


@pytest.mark.parametrize('command,names', [
    ('pytest a.py -q', ['test']),
    ('pytest other.py --verbose', ['test']),
    ('cd /repo && FOO=bar /usr/bin/python3.11 -u -m pytest a.py', ['test']),
    ('env FOO=bar timeout 30s python -m pip install another-package', ['install']),
    ('sudo -n apt-get install libxyz', ['install']),
    ("bash -lc 'cd /repo && npm run test -- --verbose'", ['test']),
    ("bash -lc 'pytest 2>&1 | tail -20'", ['test', 'inspect']),
    ('pip3 install xyz && pytest new_test.py', ['install', 'test']),
    ('rg needle . | head -20', ['search', 'inspect']),
    ('git diff --stat', ['inspect']),
    ('cmake --build build', ['build']),
    ('python script.py', None),
    ('echo pytest', None),
    ('python -c "import pytest"', None),
    ('pytest && custom-build', None),
    ('pytest > result.txt', ['test']),
    ('python3 -m pytest tests/ -q 2>&1 | tail -20', ['test', 'inspect']),
    ('pip3 install -e . >/tmp/pip.log 2>&1', ['install']),
    ('pytest &&', None),
    ('pytest <<EOF', None),
    ('pytest >', None),
    ('pytest <(custom-task)', None),
    ('pytest &', None),
    ('pytest $(custom)', None),
    ('for x in a; do pytest; done', None),
    ('cd /repo', None),
    ('git status && python script.py', None),
    ("bash -c 'pytest' extra-positional", None),
    ('env -u PYTHONPATH pytest', None),
    ('echo "unclosed', None),
])
def test_class_rules_ignore_file_identity_and_reject_opaque_shell(command, names):
    result = mpam.classify_command(command, policy())
    assert ([c.name for c in result] if result else None) == names


def partition(tmp_path, monkeypatch):
    events, clock = [], [0.0]
    monkeypatch.setattr(mpam, 'cache_domain', lambda cpus: 1)
    monkeypatch.setattr(mpam, 'monotonic', lambda: clock[0])
    cfg = mpam.ClassDurationPartition('class', policy(), events.append, tmp_path, occupancy_interval=30)
    cfg.full = {1: 0xfffffff}
    for group in cfg._groups().values():
        group.mkdir()
    leaf = tmp_path / 'leaf'
    leaf.mkdir()
    (leaf / 'cgroup.threads').write_text('10\n11\n')
    cfg.attach(0, 'tool', '0-79', [(10, 'vcpu')], leaf)
    cfg.attach(0, 'runtime', '0-79', [(11, 'vcpu')], leaf)
    return cfg, clock, events, leaf


def acquire(cfg, eid, command='rg needle', seconds=.2):
    return cfg.acquire(0, eid, command, duration={'predicted_duration_seconds': seconds})


def test_immediate_short_allocation_age_escape_and_restore(tmp_path, monkeypatch):
    cfg, clock, events, _ = partition(tmp_path, monkeypatch)
    assert acquire(cfg, 'short')['ways'] == 16
    clock[0] = 1
    rows = cfg.sample()
    assert next(r for r in rows if r['action'] == 'promote')['ways'] == 24
    clock[0] = 5
    assert cfg.sample()[0]['ways'] == 28  # promotion is independent of occupancy interval
    assert not cfg.sample()
    assert cfg.release('short')['ways'] == 28
    assert not cfg.active_ids() and not cfg.decisions and not cfg.requests
    assert (cfg.background / 'tasks').read_text().strip() == '10'
    assert [e['duration_band'] for e in events if e['action'] == 'promote'] == ['medium', 'long']


def test_concurrent_known_unknown_calls_and_reattach(tmp_path, monkeypatch):
    cfg, _, _, leaf = partition(tmp_path, monkeypatch)
    assert acquire(cfg, 's')['ways'] == 16
    assert acquire(cfg, 't', 'pytest')['ways'] == 24
    assert acquire(cfg, 'u', 'custom-task')['ways'] == 28
    assert cfg.requests[(0, 'tool')]['u'] == 0
    assert cfg.release('u')['ways'] == 24
    cfg.attach(0, 'tool', '0-79', [(10, 'vcpu')], leaf)
    assert (cfg.by_mask[0xffffff] / 'tasks').read_text().strip() == '10'
    assert cfg.release('t')['ways'] == 16
    assert cfg.release('s')['ways'] == 28
    assert not cfg.busy[1]


@pytest.mark.parametrize('seconds,ways', [(0,16), (.999,16), (1,24), (4.999,24), (5,28), (20,28), (None,28)])
def test_duration_boundaries_and_missing_prediction(tmp_path, monkeypatch, seconds, ways):
    cfg, clock, _, _ = partition(tmp_path, monkeypatch)
    assert acquire(cfg, 'a', seconds=seconds)['ways'] == ways
    clock[0] = .5
    assert not any(e['action'] == 'promote' for e in cfg.sample())
    cfg.stop(True)
    assert not cfg.active_ids() and not cfg.decisions
    assert cfg.sample() == []


def test_composite_uses_largest_requirement_and_bad_predictions_fail(tmp_path, monkeypatch):
    cfg, _, _, _ = partition(tmp_path, monkeypatch)
    assert acquire(cfg, 'mixed', 'pip install pkg && pytest')['ways'] == 24
    for value in (float('nan'), float('inf'), -1, True):
        with pytest.raises(ValueError, match='prediction'):
            acquire(cfg, 'bad', seconds=value)
    assert cfg.active_ids() == ('mixed',)


def test_hardware_width_errors_are_not_silent_fallback(tmp_path):
    cfg = mpam.ClassDurationPartition('class', policy(), lambda e: None, tmp_path)
    info = tmp_path / 'info/L3'
    info.mkdir(parents=True)
    (info / 'cbm_mask').write_text('ffff')
    (info / 'min_cbm_bits').write_text('1')
    with pytest.raises(ValueError, match='subsets'):
        cfg.start()


def test_rule_schema_rejects_ambiguous_or_nonmonotonic_configuration():
    raw = policy().model_dump(mode='json')
    for change in ('duplicate', 'hash', 'decrease', 'threshold'):
        candidate = json.loads(json.dumps(raw))
        if change == 'duplicate':
            candidate['classes'].append(candidate['classes'][0])
        elif change == 'hash':
            candidate['classes'][0]['prefixes'] = [['sha256:' + 'a' * 64]]
        elif change == 'decrease':
            candidate['classes'][0]['ways'] = [28, 24, 16]
        else:
            candidate['short_seconds'] = 5
        with pytest.raises(ValueError):
            MpamClassPolicy.model_validate(candidate)


def test_priority_passes_duration_and_fixed_admission_still_consumes_it(tmp_path, monkeypatch):
    cfg, _, _, _ = partition(tmp_path, monkeypatch)
    domain = object.__new__(PriorityDomain)
    domain.topology_mode, domain.mpam = 'mpam', cfg
    prediction = {'prediction_source': 'host_live_clawtune', 'models': {'tool': {'targets': {'duration_ms': {
        'status': 'available', 'p50': 200, 'unit': 'ms', 'metric_definition': 'retained_workload_elapsed'}}}}}
    arm = SimpleNamespace(policy=SimpleNamespace(admission=AdmissionPolicy.FIXED),
                          execution=SimpleNamespace(tool_call_cpu_policy='mpam', mpam_class_policy=policy()),
                          resources=SimpleNamespace(prediction_mode='host-live'))
    assert not prediction_requires_memory(arm)
    resolved = resolve_command_prediction(arm, {'prediction': prediction}, object())
    row = domain.acquire_tool_call(0, 'a', vcpus=2, command='rg query', prediction=resolved)
    assert row['ways'] == 16 and row['duration_prediction_model'] == 'tool'
    prediction['models']['tool']['targets']['duration_ms']['unit'] = 'seconds'
    with pytest.raises(ValueError, match='duration_ms'):
        domain.acquire_tool_call(0, 'bad', vcpus=2, command='rg query', prediction=prediction)
    assert tool_duration_prediction(None)['predicted_duration_seconds'] is None


def test_public_configuration_roundtrip_and_conflicts():
    from test_experiment_design import base
    from clawbox.experiments.spec import ExperimentSpec, expand_matrix
    from clawbox.experiments.configuration import dump_experiment
    raw = base()
    placement = raw['mechanisms']['placement']
    placement.update(tool_call_cpu_policy='mpam', mpam_class_policy=policy().model_dump())
    spec = ExperimentSpec.model_validate(raw)
    assert all(arm.execution.mpam_class_policy == policy() for arm in expand_matrix(spec))
    assert ExperimentSpec.model_validate(yaml.safe_load(dump_experiment(spec))['specification']) == spec
    for field, value in [('mpam_tool_masks', {'pytest': 255}), ('mpam_defer_seconds', 1),
                         ('mpam_min_recent_calls', 1), ('mpam_mask_priorities', {255: 1}),
                         ('tool_call_cpu_policy', 'b')]:
        broken = json.loads(json.dumps(raw))
        broken['mechanisms']['placement'][field] = value
        with pytest.raises(ValueError, match='mpam_class_policy'):
            ExperimentSpec.model_validate(broken)
    raw['evidence']['prediction_artifact'] = None
    with pytest.raises(ValueError, match='prediction_artifact'):
        ExperimentSpec.model_validate(raw)


def test_nonexec_agent_tools_register_unknown_claims_only_in_new_policy(tmp_path, monkeypatch):
    assert tool_call_cpu_applies('agent-tool', 'filesystem', class_duration=True)
    assert not tool_call_cpu_applies('agent-tool', 'filesystem')
    assert not tool_call_cpu_applies('backend-maintenance', 'exec', class_duration=True)
    cfg, _, _, _ = partition(tmp_path, monkeypatch)
    assert acquire(cfg, 'short')['ways'] == 16
    assert acquire(cfg, 'file', None, None)['ways'] == 28
    assert cfg.release('file')['ways'] == 16


def test_short_isolation_disjoint_masks_age_and_concurrent_fallback(tmp_path, monkeypatch):
    raw = policy().model_dump()
    raw['layout'] = 'short_isolated'
    for c in raw['classes']:
        c['ways'] = (4, 24, 24)
    events, clock = [], [0.]
    monkeypatch.setattr(mpam, 'monotonic', lambda: clock[0])
    monkeypatch.setattr(mpam, 'cache_domain', lambda cpus: 1)
    cfg = mpam.ClassDurationPartition('isolated', raw, events.append, tmp_path)
    cfg.full = {1: 0xfffffff}
    for g in cfg._groups().values():
        g.mkdir()
    leaf = tmp_path / 'leaf'
    leaf.mkdir()
    (leaf / 'cgroup.threads').write_text('10\n')
    cfg.attach(0, 'tool', '0-79', [(10, 'vcpu')], leaf)
    short = acquire(cfg, 's', 'pytest', .1)
    assert short['requested_mask'] == '0xf' and short['ways'] == 4
    long = acquire(cfg, 'l', 'pytest', 10)
    assert long['requested_mask'] == '0xffffff0' and long['ways'] == 28
    assert int(short['requested_mask'], 16) & int(long['requested_mask'], 16) == 0
    assert cfg.release('l')['ways'] == 4
    clock[0] = 1.0
    promoted = next(r for r in cfg.sample() if r['action'] == 'promote')
    assert promoted['ways'] == 24 and promoted['mask'] == '0xffffff0'
    assert acquire(cfg, 'unknown', None, None)['ways'] == 28
    assert cfg.release('unknown')['mask'] == '0xffffff0'
    assert cfg.release('s')['ways'] == 28
    assert cfg.summary()['strategy'] == 'duration_isolation_v1'


def test_isolation_requires_uniform_widths_and_complete_hardware_partition(tmp_path):
    raw = policy().model_dump()
    raw['layout'] = 'short_isolated'
    with pytest.raises(ValueError, match='identical'):
        MpamClassPolicy.model_validate(raw)
    for c in raw['classes']:
        c['ways'] = (4, 24, 24)
    cfg = mpam.ClassDurationPartition('isolated', raw, lambda e: None, tmp_path)
    info = tmp_path / 'info/L3'
    info.mkdir(parents=True)
    (info / 'cbm_mask').write_text('ffff')
    with pytest.raises(ValueError, match='exactly cover'):
        cfg.start()
