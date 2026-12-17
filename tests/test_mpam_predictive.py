import pytest

from clawbox.experiments import mpam_predictive, mpam
from clawbox.experiments.priority import PriorityDomain
from clawbox.experiments.spec import MpamClassPolicy


def prediction(ratio=.75, misses=6e6, accesses=8e6, seconds=20, context='command_prefix_depth_4'):
    duration = dict(status='available', p50=seconds * 1000, unit='ms',
                    metric_definition='retained_workload_elapsed')
    pmu = {name: dict(status='available', p50=value, p90=value, context=['repo', context],
                      evidence_count=2)
           for name, value in [('llc_miss_rate', ratio), ('llc_read_misses_per_cpu_second', misses),
                               ('llc_read_accesses_per_cpu_second', accesses)]}
    return dict(models={'tool': {'targets': {'duration_ms': duration}}}, mpam_pmu=pmu)


@pytest.fixture
def rig(tmp_path, monkeypatch):
    clock, events = [0.], []
    monkeypatch.setattr(mpam_predictive, 'monotonic', lambda: clock[0])
    monkeypatch.setattr(mpam, 'cache_domain', int)
    domain = PriorityDomain(tmp_path, legacy=False, concurrency=6, repetition=0, topology_mode='mpam',
                            mpam_class_policy=dict(layout='predictive_shared', duration_source='lattice',
                                                   predictive=dict(min_active_vms=2)), emit=events.append)
    c = domain.mpam
    c.root = tmp_path
    c.background = tmp_path / 'full'
    c.by_mask = {mask: tmp_path / group.name for mask, group in c.by_mask.items()}
    c.full = {0: 0xfffffff, 1: 0xfffffff}
    for group in c._groups().values():
        group.mkdir()
    for i in range(6):
        leaf = tmp_path / str(i)
        leaf.mkdir()
        (leaf / 'cgroup.threads').write_text(str(i+10))
        c.attach(i, 'tool', '0' if i < 5 else '1', [(i+10, 'vcpu')], leaf)

    def admit(i, eid, pred):
        return domain.acquire_tool_call(i, eid, vcpus=2,
                                        prediction=pred, repository='repo')
    return domain, c, clock, events, admit


def peer(**kw):
    return prediction(.40, 3e6, 7.5e6, **kw)


def test_one_delayed_entry_budget_and_revoke_on_original_peer_exit(rig):
    domain, c, clock, events, admit = rig
    admit(0, 'peer', peer())
    first = admit(1, 'first', prediction())
    assert first['ways'] == 28 and first['duration_model'] == 'tool'
    admit(2, 'second', prediction())
    clock[0] = .99
    domain.sample_topology_placement()
    assert not any(c.current.values())
    clock[0] = 1
    domain.sample_topology_placement()
    assert c.current[1, 'tool'] == 0xffff
    assert c.current[2, 'tool'] == c.current[0, 'tool'] == 0
    decisions = [e for e in events if e['action'] == 'predictive_decision']
    assert decisions[0]['peer_execution_id'] == 'peer'
    assert decisions[0]['predicted_overlap_seconds'] == 19
    assert decisions[1]['reason'] == 'restriction_budget_full'
    domain.release_tool_call('peer')
    domain.sample_topology_placement()
    assert not any(c.current.values())
    admit(0, 'another', peer())
    clock[0] = 3
    domain.sample_topology_placement()
    assert not any(c.current.values())
    assert c.summary()['strategy'] == 'clawtune-predictive-v1'


@pytest.mark.parametrize('case', ['missing', 'prefix', 'public', 'few', 'mismatch', 'unavailable',
                                  'short', 'ratio', 'hits', 'other_domain', 'conflict', 'ended'])
def test_prediction_and_overlap_guards(rig, case):
    domain, c, clock, events, admit = rig
    p, q = prediction(), peer()
    pmu = p['mpam_pmu']
    if case == 'missing':
        p.pop('mpam_pmu')
    if case == 'prefix':
        p = prediction(context='command_prefix_depth_1')
    if case == 'public':
        for row in pmu.values():
            row['context'] = ['public', 'tool_name']
    if case == 'few':
        pmu['llc_miss_rate']['evidence_count'] = 1
    if case == 'mismatch':
        pmu['llc_miss_rate']['context'][1] = 'exact_command'
    if case == 'unavailable':
        pmu['llc_miss_rate']['status'] = 'unavailable'
    if case == 'short':
        q = peer(seconds=5.9)
    if case == 'ratio':
        q['mpam_pmu']['llc_miss_rate']['p90'] = .72
    if case == 'hits':
        q = prediction(.4, 1e6, 2.5e6)
    admit(5 if case == 'other_domain' else 0, 'peer', q)
    admit(1, 'first', p)
    if case == 'conflict':
        admit(1, 'file', None)
        domain.release_tool_call('file')
    if case == 'ended':
        domain.release_tool_call('first')
    clock[0] = 1
    domain.sample_topology_placement()
    assert not any(c.current.values())


@pytest.mark.parametrize('stop', ['expire', 'new_call', 'complete'])
def test_restore_permission(rig, stop):
    domain, c, clock, events, admit = rig
    admit(0, 'peer', peer())
    admit(1, 'first', prediction())
    clock[0] = 1
    c.sample()
    assert c.current[1, 'tool'] == 0xffff
    if stop == 'new_call':
        assert admit(1, 'file', None)['ways'] == 28
    elif stop == 'complete':
        domain.release_tool_call('first')
    else:
        clock[0] = 20
        c.sample()
    assert not any(c.current.values())


def test_predictive_schema():
    assert MpamClassPolicy(layout='predictive_shared', predictive={}).predictive.ways == 16
    with pytest.raises(ValueError):
        MpamClassPolicy(layout='predictive_shared')
    with pytest.raises(ValueError):
        MpamClassPolicy(layout='feedback_shared', feedback={}, predictive={})
    with pytest.raises(ValueError):
        MpamClassPolicy(layout='predictive_shared', predictive={'min_samples': 0})
