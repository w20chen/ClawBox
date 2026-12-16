from pathlib import Path

import pytest

from clawbox.experiments.llc_spillover import SameSocketSpillover


SETTINGS = dict(home_min_utilization=.9, peer_max_utilization=.8,
                group_max_utilization=.65)


def pools(tmp_path):
    for cpu in range(48):
        p = tmp_path/f'cpu{cpu}'
        (p/'topology').mkdir(parents=True)
        (p/'topology/physical_package_id').write_text(str(cpu//32))
        cache = p/'cache/index3'
        cache.mkdir(parents=True)
        (cache/'level').write_text('3')
        (cache/'id').write_text(str(cpu//16))
    return SameSocketSpillover({0: '0-15', 1: '16-31', 2: '32-47'}, SETTINGS,
        lambda cpus, vcpus: {'0-15': ('0-7', '8-15'),
                            '16-31': ('16-23', '24-31'),
                            '32-47': ('32-39', '40-47')}[cpus], sysfs=tmp_path)


def test_spillover_stays_on_socket_and_requires_cpu_headroom(tmp_path):
    p = pools(tmp_path)
    groups = p.groups(0, 2)
    assert groups == {'16-23': 1, '24-31': 1}
    loads = {'0-15': .95, '16-31': .6, '16-23': .5, '24-31': .65}
    assert p.available(0, groups, loads, {}, 2) == ('16-23',)
    assert not p.available(0, groups, loads, {'16-23': 2}, 2)
    for patch in ({'0-15': .89}, {'0-15': None}, {'16-31': .8},
                  {'16-31': None}, {'16-23': None}):
        assert not p.available(0, groups, loads | patch, {}, 2)
    assert p.groups(2, 2) == {}


def test_spillover_rejects_cross_socket_only_pools(tmp_path):
    p = pools(tmp_path)
    with pytest.raises(ValueError, match='same socket'):
        SameSocketSpillover({0: '0-15', 2: '32-47'}, SETTINGS,
                           p.group_builder, sysfs=tmp_path)


def test_b_spills_only_after_local_binding_fails_and_restores_home(monkeypatch, tmp_path):
    from test_topology_cpu_placement import b_domain, long_prediction
    (tmp_path/'vm').mkdir()
    d, leaf, events, applied = b_domain(monkeypatch, tmp_path/'vm',
                                       topology_max_utilization=.75)
    d.spillover = pools(tmp_path/'topology')
    d.configure_topology_placement(0, '0-15', 0)
    loads = {'0,2,4,6': .96, '8,10,12,14': .94, '0-15': .95,
             '16-31': .60, '16-23': .5, '24-31': .7, '32-47': .1}
    monkeypatch.setattr(d, '_admission_group_utilization',
                        lambda groups: {g: loads.get(g) for g in groups})
    assigned = d.acquire_tool_call(0, 'remote', vcpus=2, prediction=long_prediction())
    assert assigned['spillover'] and assigned['execution_numa'] == 1
    assert assigned['memory_numa'] == assigned['compute_numa'] == 0
    assert assigned['selected_cpus'] == '16-23'
    assert applied[-1][-1] == '16-23'
    d.release_tool_call('remote')
    assert applied[-1][-1] == '0-15'
    assert d._group_load['16-23'] == 0
    loads['8,10,12,14'] = .6
    assigned = d.acquire_tool_call(0, 'local', vcpus=2, prediction=long_prediction())
    assert not assigned['spillover'] and assigned['execution_numa'] == 0
    d.release_tool_call('local')
    loads['8,10,12,14'] = .94
    loads['16-31'] = .85
    rejected = d.acquire_tool_call(0, 'busy', vcpus=2, prediction=long_prediction())
    assert rejected['action'] == 'bypass_full_numa'
    assert applied[-1][-1] == '0-15'
    d.release_tool_call('busy')
