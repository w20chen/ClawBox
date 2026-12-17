"""Hardware boundary tests for the retained predictive policy."""
import pytest

from clawbox.experiments import mpam
from clawbox.experiments.priority import tool_call_cpu_applies


def test_unavailable_or_invalid_resctrl(tmp_path):
    c = mpam.CachePartition('test', 16, None, tmp_path)
    with pytest.raises(RuntimeError, match='enable arm64.mpam'):
        c.start()
    info = tmp_path / 'info/L3'
    info.mkdir(parents=True)
    (info / 'cbm_mask').write_text('ffff')
    (info / 'min_cbm_bits').write_text('1')
    (tmp_path / 'schemata').write_text('L3:0=ffff')
    with pytest.raises(ValueError, match='narrower'):
        c.start()
    assert not c.groups


def test_full_and_restricted_groups_and_occupancy(tmp_path, monkeypatch):
    clock = [0.]
    monkeypatch.setattr(mpam, 'monotonic', lambda: clock[0])
    info = tmp_path / 'info/L3'
    info.mkdir(parents=True)
    (info / 'cbm_mask').write_text('fffffff')
    (info / 'min_cbm_bits').write_text('1')
    c = mpam.CachePartition('test', 16, lambda event: None, tmp_path, occupancy_interval=5)
    original = mpam.l3_masks
    monkeypatch.setattr(mpam, 'l3_masks', lambda p: original(p) if (p/'schemata').exists()
                        else {0: 0xfffffff})
    c.start()
    assert original(c.by_mask[65535]) == {0: 65535}
    assert not c._sample_occupancy()
    c.busy[0] = 1
    assert c._sample_occupancy()[0]['active_vms'] == 1
    clock[0] = 4
    assert not c._sample_occupancy()
    clock[0] = 5
    assert c._sample_occupancy()
    (c.by_mask[65535]/'schemata').unlink()
    c.close()
    assert not c.groups


def test_mpam_tracks_other_agent_operations_for_conflict_revocation():
    assert tool_call_cpu_applies('agent-tool', 'filesystem', track_all_calls=True)
    assert not tool_call_cpu_applies('backend-maintenance', 'exec', track_all_calls=True)
