import time

import pytest

from clawbox.cube.snapshot_qos import BOARD, COOLDOWN, SnapshotQoS


@pytest.mark.parametrize('reads', [[1]*4, [0, 0, 0, 100, 0, 0, 0, 0]])
def test_unprofitable_or_low_hit_rate_cools_then_probes(monkeypatch, reads):
    monkeypatch.setenv('CB_STORE_QOS', '1')
    now = time.monotonic()
    monkeypatch.setattr(time, 'monotonic', lambda: now)
    qos = SnapshotQoS()
    for index, amount in enumerate(reads):
        assert not qos.blocked(promotion=True)
        qos.promoted(index, .1, 100, now)
        qos.feedback(index, amount, 100)
    assert qos.metrics()['circuit_breaker_tripped'] and qos.blocked(promotion=True)
    assert not qos.blocked()
    now += COOLDOWN
    assert not qos.blocked(promotion=True)
    qos.promoted('probe', .1, 100, now)
    assert qos.blocked(promotion=True)
    now += COOLDOWN
    qos.expire(100)
    assert qos.trips == 2 and qos.blocked(promotion=True)
    now += COOLDOWN
    qos.promoted('retry', .1, 100, now)
    qos.feedback('retry', 50, 100)
    assert not qos.blocked(promotion=True) and not qos.metrics()['circuit_breaker_tripped']


def test_pressure_metrics_exclude_stale_and_unusable_boards(tmp_path, monkeypatch):
    path = tmp_path/'pressure'
    monkeypatch.setenv('CB_STORE_QOS_SHM_PATH', str(path))
    qos = SnapshotQoS()
    assert not qos.pressure()
    path.write_bytes(b'bad')
    assert not qos.pressure()
    stamp = time.monotonic_ns() // 1_000_000
    path.write_bytes(BOARD.pack(b'CBQOS001', 42, (stamp << 22) | 7, ((stamp-3000) << 22) | 8,
                                *([0]*254)))
    try:
        assert qos.blocked() and qos.blocked(promotion=True)
        assert qos.metrics()['shared_demand_pressure'] == 1 and qos.yields == 42
    finally:
        qos.board.close()
