"""Pressure gating, duration correction and nonblocking per-VM cache writes."""
from threading import Event, Thread

import pytest

from clawbox.experiments import mpam_pressure as module
from clawbox.experiments.spec import MpamClassPolicy


def raw_policy():
    return dict(layout='pressure_shared', short_seconds=1, long_seconds=5,
                pressure=dict(cpu_enter=.7, cpu_exit=.5, min_active_vms=3,
                              min_protected_vms=1, enter_samples=2,
                              sample_max_age_seconds=1, idle_grace_seconds=.5),
                classes=[dict(name='test', prefixes=[['pytest']], ways=[24,28,28]),
                         dict(name='install', prefixes=[['pip','install']], ways=[16,28,28]),
                         dict(name='search', prefixes=[['rg']], ways=[8,28,28], protect_long=False)])


@pytest.fixture
def rig(tmp_path, monkeypatch):
    clock, events = [0.], []
    monkeypatch.setattr(module, 'monotonic', lambda: clock[0])
    monkeypatch.setattr(module, 'cache_domain', int)
    cfg = module.PressureDurationPartition('pressure', raw_policy(), events.append, tmp_path,
                                          occupancy_interval=30)
    cfg.full = {1:0xfffffff, 2:0xfffffff}
    for group in cfg._groups().values():
        group.mkdir()
    for i in range(6):
        leaf = tmp_path / str(i)
        leaf.mkdir()
        (leaf/'cgroup.threads').write_text(str(i+10))
        cfg.attach(i, 'tool', '1' if i<4 else '2', [(i+10,'vcpu')], leaf)
    return cfg, clock, events


def call(cfg, i, eid, command='rg x', seconds=.2):
    return cfg.acquire(i, eid, command, duration={'predicted_duration_seconds':seconds})


def heavy(cfg):
    call(cfg,0,'long','pytest',20)
    call(cfg,1,'a')
    call(cfg,2,'b')
    cfg.sample(load_by_pool={'1':.9,'2':.1})
    cfg.sample(load_by_pool={'1':.9,'2':.1})


def test_light_and_heavy_load_are_local_and_hysteretic(rig):
    cfg,clock,events=rig
    call(cfg,0,'long','pytest',20)
    call(cfg,1,'a')
    call(cfg,2,'b')
    cfg.sample(load_by_pool={'1':.4})
    assert cfg.current[(1,'tool')]==0
    cfg.sample(load_by_pool={'1':.9})
    assert cfg.current[(1,'tool')]==0
    cfg.sample(load_by_pool={'1':.9})
    assert cfg.current[(1,'tool')]==255
    assert cfg.current[(0,'tool')]==0  # long retains all 28 ways
    assert call(cfg,4,'other')['ways']==28
    cfg.sample(load_by_pool={'1':.6})
    assert cfg.current[(1,'tool')]==255
    cfg.sample(load_by_pool={'1':.5})
    assert cfg.current[(1,'tool')]==0


def test_no_beneficiary_or_no_coactivity_means_no_restriction(rig):
    cfg,_,_=rig
    call(cfg,0,'l','rg x',20)  # long search is not a protection prior
    call(cfg,1,'s')
    for _ in range(3):cfg.sample(load_by_pool={'1':1.})
    assert not cfg.pressure_state[1]['enabled']
    call(cfg,2,'more')
    for _ in range(3):cfg.sample(load_by_pool={'1':1.})
    assert not cfg.pressure_state[1]['enabled']


def test_overrun_and_missing_prediction_restore_full_width(rig):
    cfg,clock,_=rig
    heavy(cfg)
    clock[0]=1.01
    cfg.sample(load_by_pool={'1':.9})
    assert cfg.current[(1,'tool')]==0
    assert call(cfg,3,'missing','pip install x',None)['ways']==28
    clock[0]=6.1
    cfg.sample(load_by_pool={'1':.9})
    assert (3,'tool') in cfg.long_ids[1]  # observed long can substitute missing prediction


def test_stale_or_unavailable_load_never_keeps_short_limit(rig):
    cfg,clock,_=rig
    heavy(cfg)
    clock[0]=1.1
    assert call(cfg,3,'late')['ways']==28
    cfg.sample(load_by_pool={})
    assert not cfg.pressure_state[1]['enabled']
    assert all(v==0 for v in cfg.current.values())


def test_class_widths_composites_and_concurrent_unknown(rig):
    cfg,_,_=rig
    heavy(cfg)
    assert call(cfg,3,'install','pip install x')['ways']==16
    assert call(cfg,3,'mixed','pip install x && pytest a')['ways']==24
    assert call(cfg,3,'unknown','python task.py')['ways']==28
    cfg.release('unknown')
    assert cfg.current[(3,'tool')]==0xffffff
    cfg.release('mixed')
    assert cfg.current[(3,'tool')]==0xffff
    assert call(cfg,3,'medium','pip install x',2)['ways']==28


def test_idle_reuse_avoids_writes_but_expires_and_unknown_is_safe(rig):
    cfg,clock,_=rig
    heavy(cfg)
    cfg.release('a')
    assert cfg.current[(1,'tool')]==255
    before=sum(cfg.transitions.values())
    call(cfg,1,'a2')
    assert sum(cfg.transitions.values())==before
    cfg.release('a2')
    clock[0]=.51
    cfg.sample(load_by_pool={'1':.9})
    assert cfg.current[(1,'tool')]==0
    assert call(cfg,1,'opaque','custom')['ways']==28


def test_departed_beneficiary_disables_new_restrictions_immediately(rig):
    cfg,_,_=rig
    heavy(cfg)
    cfg.release('long')
    assert call(cfg,3,'later')['ways']==28
    cfg.sample(load_by_pool={'1':.9})
    assert cfg.current[(1,'tool')]==0


def test_one_vm_slow_write_does_not_block_unrelated_admission(rig,monkeypatch):
    cfg,_,_=rig
    heavy(cfg)
    entered,finish=Event(),Event()
    original=cfg._apply
    def slow(key,target,**kw):
        if key==(1,'tool'):
            entered.set()
            assert finish.wait(3)
        return original(key,target,**kw)
    monkeypatch.setattr(cfg,'_apply',slow)
    thread=Thread(target=lambda:call(cfg,1,'unknown','opaque'))
    thread.start()
    assert entered.wait(1)
    try:
        assert call(cfg,3,'unrelated','pytest',10)['ways']==28
    finally:
        finish.set();thread.join(3)
    assert not thread.is_alive()


def test_bad_prediction_and_io_failure_are_not_silent(rig,monkeypatch):
    cfg,_,_=rig
    with pytest.raises(ValueError,match='prediction'):call(cfg,0,'bad',seconds=float('nan'))
    assert 'bad' not in cfg.calls
    heavy(cfg)
    def failed(*a,**kw):raise OSError('resctrl unavailable')
    monkeypatch.setattr(cfg,'_apply',failed)
    with pytest.raises(OSError,match='resctrl'):call(cfg,3,'failure')


def test_configuration_rejects_ambiguous_pressure_options():
    for change in ('missing','other_layout','threshold','counts'):
        raw=raw_policy()
        if change=='missing':raw.pop('pressure')
        if change=='other_layout':raw['layout']='nested'
        if change=='threshold':raw['pressure']['cpu_exit']=.8
        if change=='counts':raw['pressure']['min_protected_vms']=3
        with pytest.raises(ValueError):MpamClassPolicy.model_validate(raw)


def test_cancel_clears_claims_and_stops_controller(rig):
    cfg,_,_=rig
    heavy(cfg)
    cfg.stop(True)
    assert not cfg.active_ids() and not cfg.decisions
    assert cfg.sample(load_by_pool={'1':1})==[]
    assert cfg.release('long') is None
