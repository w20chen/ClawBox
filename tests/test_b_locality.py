"""Policy transitions and original-B isolation for the locality candidate."""
import json
from pathlib import Path

import pytest
import yaml

from clawbox.experiments import b_locality
from clawbox.experiments.priority import PriorityDomain
from test_topology_cpu_placement import long_prediction


@pytest.fixture
def local_domain(tmp_path, monkeypatch):
    clock = [10.]
    monkeypatch.setattr(b_locality, 'monotonic', lambda: clock[0])
    monkeypatch.setattr('clawbox.experiments.priority.time.monotonic', lambda: clock[0])
    monkeypatch.setattr('clawbox.experiments.priority.physical_cluster_groups',
                        lambda *a, **k: ('0-7', '8-15'))
    d = PriorityDomain(tmp_path, concurrency=1, repetition=0, legacy=False,
                      placements={0: ('0-15', 0)}, topology_mode='b',
                      topology_include_smt=True, topology_locality={})
    leaf = tmp_path/'tool'
    leaf.mkdir()
    (leaf/'cgroup.procs').write_text('100')
    (leaf/'cpu.pressure').write_text('some avg10=0 avg60=0 avg300=0 total=0')
    d.leaves[0, 'tool'] = leaf
    monkeypatch.setattr(d, '_admission_group_utilization', lambda g: {'0-7': .7, '8-15': .1})
    monkeypatch.setattr(d, '_cpu_observation', lambda: ({}, {}, clock[0]))
    monkeypatch.setattr(b_locality, 'observed_cluster',
                        lambda threads, groups: ('0-7', {'reason': 'common_last_cpu_cluster'}))
    applied = []
    monkeypatch.setattr(d, '_apply_thread_affinity',
                        lambda i,r,c,strict=True: applied.append(c) or [{'tid':100, 'cpus_allowed':c}])
    return d, clock, applied, leaf


def test_locality_prefers_actual_cluster_over_empty_lower_load_group(local_domain):
    d, _, applied, _ = local_domain
    d._group_load['0-7'] = 1
    d._preferred_groups[0, 'tool'] = '8-15'
    event = d.acquire_tool_call(0, 'long', vcpus=2, prediction=long_prediction())
    assert event['selected_cpus'] == '0-7' and applied == ['0-7']
    assert event['locality_observation']['reason'] == 'common_last_cpu_cluster'


def test_full_observed_cluster_falls_back_without_moving_or_waiting(local_domain):
    d, _, applied, _ = local_domain
    d._group_load['0-7'] = 2
    event = d.acquire_tool_call(0, 'long', vcpus=2, prediction=long_prediction())
    assert event['reason'] == 'observed_cluster_unavailable'
    assert not applied
    d.release_tool_call('long')
    assert not d.active_tool_call_ids()


def test_dispersed_vcpus_do_not_get_packed(local_domain, monkeypatch):
    d, _, applied, _ = local_domain
    monkeypatch.setattr(b_locality, 'observed_cluster', lambda *a: (None, {'reason':'dispersed_last_cpus'}))
    assert d.acquire_tool_call(0, 'long', vcpus=2, prediction=long_prediction())['reason'] == 'dispersed_last_cpus'
    assert not applied


def test_short_chain_does_not_extend_long_calls_lease(local_domain):
    d, clock, applied, _ = local_domain
    d.acquire_tool_call(0, 'long', vcpus=2, prediction=long_prediction())
    assert d.release_tool_call('long')['action'] == 'retain_locality'
    assert not d.active_tool_call_ids() and d._group_load['0-7'] == 1
    clock[0] = 10.5
    assert d.acquire_tool_call(0, 'short', vcpus=2)['action'] == 'share_locality'
    d.release_tool_call('short')
    assert d.locality.deadlines[0, 'tool'] == 11.
    clock[0] = 11.1
    d.sample_topology_placement()
    assert applied == ['0-7', '0-15']
    assert not d._fine_masks and not d._full_masks and d._group_load['0-7'] == 0


def test_expiry_checked_before_next_admission(local_domain):
    d, clock, applied, _ = local_domain
    d.acquire_tool_call(0, 'long', vcpus=2, prediction=long_prediction())
    d.release_tool_call('long')
    clock[0] = 12.
    event = d.acquire_tool_call(0, 'short', vcpus=2)
    assert event['action'] == 'bypass_full_numa'
    assert not event['inherits_vm_binding'] and applied[-1] == '0-15'


def test_long_call_renews_only_after_completion(local_domain):
    d, clock, applied, _ = local_domain
    d.acquire_tool_call(0, 'one', vcpus=2, prediction=long_prediction())
    d.release_tool_call('one')
    clock[0] = 10.5
    d.acquire_tool_call(0, 'two', vcpus=2, prediction=long_prediction())
    assert not d.locality.deadlines
    clock[0] = 20.
    d.release_tool_call('two')
    assert d.locality.deadlines[0, 'tool'] == 21. and applied == ['0-7']


def test_pressure_expansion_cools_new_calls(local_domain):
    d, clock, applied, leaf = local_domain
    d.acquire_tool_call(0, 'long', vcpus=2, prediction=long_prediction())
    for t,total in ((11., 300000),(12.,600000)):
        clock[0] = t
        (leaf/'cpu.pressure').write_text(f'some avg10=0 avg60=0 avg300=0 total={total}')
        d.sample_topology_placement()
    assert applied[-1] == '0-15' and not d._fine_masks
    d.release_tool_call('long')
    assert d.acquire_tool_call(0, 'next', vcpus=2, prediction=long_prediction())['reason'] == 'locality_cooldown'


def test_failed_expiry_preserves_ownership(local_domain, monkeypatch):
    d, clock, _, _ = local_domain
    d.acquire_tool_call(0, 'long', vcpus=2, prediction=long_prediction())
    d.release_tool_call('long')
    clock[0] = 12.
    monkeypatch.setattr(d, '_apply_thread_affinity', lambda *a, **k: (_ for _ in ()).throw(OSError('affinity failed')))
    with pytest.raises(OSError, match='affinity failed'):
        d.sample_topology_placement()
    assert d._fine_masks and d.locality.deadlines and d._group_load['0-7'] == 1


def test_idle_binding_cleanup_and_vm_replacement(local_domain):
    d, _, applied, _ = local_domain
    d.acquire_tool_call(0, 'long', vcpus=2, prediction=long_prediction())
    d.release_tool_call('long')
    d.begin_teardown(cancel_calls=True)
    assert applied[-1] == '0-15' and not d._fine_masks and not d.locality.deadlines


def test_replacement_cannot_inherit_old_locality(local_domain):
    d, _, _, _ = local_domain
    d.acquire_tool_call(0, 'long', vcpus=2, prediction=long_prediction())
    d.release_tool_call('long')
    d.locality.forget((0, 'tool'))
    assert not d._fine_masks and not d._preferred_groups and not d.locality.deadlines
    assert d._group_load['0-7'] == 0


def test_vm_exit_during_idle_lease_does_not_attempt_affinity(local_domain):
    d, clock, applied, leaf = local_domain
    d.acquire_tool_call(0, 'long', vcpus=2, prediction=long_prediction())
    d.release_tool_call('long')
    (leaf/'cgroup.procs').write_text('')
    clock[0] = 12.
    d.sample_topology_placement()
    assert applied == ['0-7'] and not d._fine_masks and not d.locality.deadlines


def test_concurrent_short_does_not_release_long_binding(local_domain):
    d, clock, applied, _ = local_domain
    d.acquire_tool_call(0, 'long', vcpus=2, prediction=long_prediction())
    d.acquire_tool_call(0, 'short', vcpus=2)
    d.release_tool_call('short')
    assert not d.locality.deadlines and d._eligible_calls[0, 'tool'] == {'long'}
    d.release_tool_call('long')
    clock[0] = 10.5
    d.acquire_tool_call(0, 'inherited', vcpus=2)
    clock[0] = 11.1
    d.sample_topology_placement()
    assert applied[-1] == '0-15'
    assert (0,'tool') in d._expanded
    assert d.acquire_tool_call(0, 'overlap', vcpus=2, prediction=long_prediction())['reason'] == 'already_expanded'


def test_last_cpu_observation_uses_actual_processor_not_affinity(monkeypatch):
    def stat(cpu):
        values = ['0'] * 37
        values[0] = 'S'
        values[36] = str(cpu)
        return '100 (vcpu0) ' + ' '.join(values)
    monkeypatch.setattr(Path, 'read_text', lambda p: stat(9))
    group, info = b_locality.observed_cluster([(100,'vcpu0')], ['0-7','8-15'])
    assert group == '8-15' and info['vcpu_last_cpus'] == [9]
    monkeypatch.setattr(Path, 'read_text', lambda p: stat(1 if '100' in str(p) else 9))
    assert b_locality.observed_cluster([(100,'vcpu0'),(101,'vcpu0')], ['0-7','8-15'])[0] is None


def test_candidate_is_explicit_and_preserves_original_b():
    root = Path(__file__).resolve().parents[1]
    old = yaml.safe_load((root/'configs/experiments/llc/kunpeng/baseline-b.yaml').read_text())
    new = yaml.safe_load((root/'configs/experiments/llc/candidates/b-locality-v1/baseline.yaml').read_text())
    new.pop('name'); old.pop('name')
    assert new['mechanisms']['placement'].pop('tool_call_cpu_locality') == dict(idle_hold_seconds=1.,cooldown_seconds=2.)
    assert new == old
    from clawbox.experiments.configuration import BaselineConfig
    parsed = BaselineConfig.model_validate({**new, 'name':'test'})
    assert parsed.mechanisms.placement.tool_call_cpu_locality is None


def test_linux_affinity_roundtrip_on_owned_processes(tmp_path):
    """Real host kernel API smoke test; neither a real VM nor a performance test."""
    import os
    import subprocess
    import sys
    if sys.platform != 'linux':
        pytest.skip('requires Linux sched affinity and procfs')
    from clawbox.experiments.priority import physical_cluster_groups
    from clawbox.experiments.topology import parse_cpu_list
    cpus = ','.join(map(str, sorted(os.sched_getaffinity(0))))
    groups = physical_cluster_groups(cpus, min_physical_cores=1, include_smt=True)
    group = groups[0]
    allowed = sorted(parse_cpu_list(group))
    procs = []
    try:
        for i in range(2):
            code = ('import os,ctypes,sys; '
                    f'ctypes.CDLL(None).prctl(15,b"vcpu{i}",0,0,0); '
                    f'os.sched_setaffinity(0,{{{allowed[i % len(allowed)]}}}); '
                    'print("ready",flush=True); sys.stdin.readline()')
            p = subprocess.Popen([sys.executable,'-c',code], stdin=subprocess.PIPE, stdout=subprocess.PIPE,text=True)
            procs.append(p)
            assert p.stdout.readline().strip() == 'ready'
        d = PriorityDomain(tmp_path, concurrency=1, repetition=0, legacy=False,
                           placements={0:(cpus,0)}, topology_mode='b',
                           topology_include_smt=True, topology_locality={})
        d.leaves[0,'tool'] = tmp_path
        d._vcpu_threads[0,'tool'] = tuple((p.pid,f'vcpu{i}') for i,p in enumerate(procs))
        selected, _ = b_locality.observed_cluster(d._vcpu_threads[0,'tool'], groups)
        assert selected == group
        d._apply_thread_affinity(0,'tool',group)
        assert all(os.sched_getaffinity(p.pid)==parse_cpu_list(group) for p in procs)
        d._apply_thread_affinity(0,'tool',cpus)
        assert all(os.sched_getaffinity(p.pid)==parse_cpu_list(cpus) for p in procs)
    finally:
        for p in procs:
            p.communicate('\n',timeout=10)
            assert p.returncode == 0


def test_configuration_roundtrip_and_conflicting_modes():
    from test_experiment_design import base
    from clawbox.experiments.spec import ExperimentSpec, expand_matrix
    raw = base()
    p = raw['mechanisms']['placement']
    p.update(tool_call_cpu_policy='b', tool_call_cpu_include_smt=True,
             tool_call_cpu_locality={'idle_hold_seconds':1.,'cooldown_seconds':2.})
    p['policy'] = 'load_aware'
    spec = ExperimentSpec.model_validate(raw)
    assert all(arm.execution.tool_call_cpu_locality.idle_hold_seconds == 1.
               for arm in expand_matrix(spec))
    for mode in ('c0','c2','mpam'):
        p['tool_call_cpu_policy'] = mode
        with pytest.raises(ValueError, match='locality requires B'):
            ExperimentSpec.model_validate(raw)
