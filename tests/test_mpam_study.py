from types import SimpleNamespace

import pytest

from clawbox.experiments.spec import ToolPlacementStudySpec
from clawbox.experiments.tool_placement import TrialCacheAllocation, ReplicaPlacement


def config(**changes):
    return dict(targets_file='targets', prefix_sequences_file='prefix',
                groups=[dict(parent_node_id='n0', packed=[0, 2, 4, 6], spread=[8, 16, 24, 32])],
                **changes)


def test_treatments_reject_duplicate_names_and_unavailable_layout():
    treatment = dict(name='eight', masks=[255]*4)
    with pytest.raises(ValueError, match='unique'):
        ToolPlacementStudySpec(**config(mpam_treatments=[treatment, treatment]))
    with pytest.raises(ValueError, match='within_numa'):
        ToolPlacementStudySpec(**config(mpam_treatments=[dict(treatment, layout='within_numa')]))


def test_mask_validation_precedes_vm_creation(tmp_path):
    info = tmp_path/'info/L3'
    info.mkdir(parents=True)
    (info/'cbm_mask').write_text('fffffff')
    (info/'min_cbm_bits').write_text('1')
    (tmp_path/'schemata').write_text('L3:0=fffffff\n')
    for masks in ([0]*4, [0x10000000]*4, [255]*3):
        with pytest.raises(ValueError, match='four valid'):
            TrialCacheAllocation(masks, root=tmp_path)
    (tmp_path/'schemata').write_text('L3:0=ff\n')
    with pytest.raises(RuntimeError, match='unrestricted'):
        TrialCacheAllocation([255]*4, root=tmp_path)


def test_task_membership_failure_is_not_reported_as_applied(tmp_path, monkeypatch):
    from clawbox.experiments import mpam
    info = tmp_path/'info/L3'
    info.mkdir(parents=True)
    (info/'cbm_mask').write_text('fffffff')
    (info/'min_cbm_bits').write_text('1')
    (tmp_path/'schemata').write_text('L3:0=fffffff\n')
    allocation = TrialCacheAllocation([255]*4, root=tmp_path)
    leaf = tmp_path/'leaf'
    leaf.mkdir()
    (leaf/'cgroup.threads').write_text('101\n')
    domain = SimpleNamespace(_vcpu_threads={(0, 'tool'): [(999, 'vcpu0')]},
                             leaves={(0, 'tool'): leaf})
    monkeypatch.setattr(mpam, 'cache_domain', lambda cpus: 0)
    with pytest.raises(RuntimeError, match='ownership'):
        allocation.apply(domain, [ReplicaPlacement(0, 0, 0)]*4)
