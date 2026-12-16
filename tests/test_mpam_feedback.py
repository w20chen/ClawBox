from copy import deepcopy
from pathlib import Path

import pytest

from clawbox.experiments import mpam_feedback as module
from clawbox.experiments.spec import MpamClassPolicy, MpamFeedbackPolicy


def metric(rate=100, cpi=2, cpu=.8, misses=100, mpki=10, accesses=.1):
    return dict(rate=rate, cpi=cpi, cpu=cpu, misses_per_second=misses, mpki=mpki,
                accesses_per_instruction=accesses, wait=.1)


def test_aba_requires_peer_gain_and_bounded_donor_harm():
    cfg = MpamFeedbackPolicy()
    a = {0:metric(), 1:metric(), 2:metric()}
    b = {0:metric(98), 1:metric(110, 1.8,mpki=9), 2:metric(110, 1.8,mpki=9)}
    assert module.compare_aba(a,b,a,0,cfg)['accept']
    b[0] = metric(90)
    assert not module.compare_aba(a,b,a,0,cfg)['accept']
    b = {0:metric(120,1.5),1:metric(),2:metric()}
    assert not module.compare_aba(a,b,a,0,cfg)['accept']


def test_aba_rejects_phase_change_and_scheduler_only_gain():
    a = {0:metric(), 1:metric()}
    b = {0:metric(), 1:metric(120)}
    assert not module.compare_aba(a,b,a,0,MpamFeedbackPolicy())['accept']
    c = {0:metric(),1:metric(200)}
    assert module.compare_aba(a,b,c,0,MpamFeedbackPolicy())['reason']=='baseline_drift'
    assert not module.compare_aba(a,b,{0:metric()},0,MpamFeedbackPolicy())['accept']


def test_interval_rejects_counter_reset_multiplex_and_idle():
    zero=[(0,0,0,0,0,0,0,0)]
    good=[(10**9,10**9,10000,20000,100,1000,500_000_000,10)]
    assert module.interval_metrics(zero,good,1,.95)['cpi']==2
    assert module.interval_metrics(good,zero,1,.95) is None
    multiplex=[(10**9,10**8,10000,20000,100,1000,500_000_000,10)]
    assert module.interval_metrics(zero,multiplex,1,.95) is None
    assert module.interval_metrics(zero,zero,1,.95) is None


def test_feedback_configuration_not_mixed_with_classes():
    assert MpamClassPolicy(layout='feedback_shared',feedback={}).classes==()
    with pytest.raises(ValueError):MpamClassPolicy(layout='feedback_shared')
    with pytest.raises(ValueError):MpamClassPolicy(layout='nested')
    with pytest.raises(ValueError):MpamFeedbackPolicy(candidate_ways=(8,24))
    with pytest.raises(ValueError):MpamFeedbackPolicy(confirmations=1)


@pytest.fixture
def rig(tmp_path,monkeypatch):
    clock=[0.]; events=[]; masks=[]; moves=[]
    monkeypatch.setattr(module,'monotonic',lambda:clock[0])
    c=module.FeedbackPartition('feedback',dict(layout='feedback_shared',feedback=dict(
        min_active_vms=3,cohort_vms=3,min_age_seconds=1,settle_seconds=0,window_seconds=1,
        sample_seconds=1,candidate_ways=[24],cooldown_seconds=2)),events.append,tmp_path)
    c.full={1:0xfffffff};c.slots={1:tmp_path/'slot'}
    for i in range(4):c.vms[i,'tool']=(1,(i+10,),tmp_path/str(i))
    monkeypatch.setattr(c,'_mask',lambda d,m,g:masks.append(m))
    monkeypatch.setattr(c,'_move',lambda k,g:moves.append((k,g)))
    class Reader:
        def __init__(self,tids):self.tids=tids;self.closed=False
        def read(self):
            t=clock[0];i=self.tids[0]-10
            # Counter increments managed separately by each test.
            return [(int(t*1e9),int(t*1e9),int(t*1000),int(t*2000),int(t*(300-i)),int(t*400),int(t*8e8),0)]
        def close(self):self.closed=True
    monkeypatch.setattr(module,'GuestCounters',Reader)
    for i in range(3):c.acquire(i,f'e{i}','opaque $EXPANSION make test')
    return c,clock,events,masks,moves


def tick(c,clock,n=1):
    for _ in range(n):clock[0]+=1;c.sample()


def test_unknown_and_underpredicted_calls_enter_from_observed_age(rig):
    c,clock,events,masks,_=rig
    tick(c,clock,3)
    assert any(e['action']=='feedback_enroll' for e in events)
    assert (1<<24)-1 in masks
    assert c.probes[1]['donor']==(0,'tool')


def test_no_gain_restores_and_cools_down(rig):
    c,clock,events,masks,_=rig
    tick(c,clock,7)
    assert not c.probes
    assert masks[-1]==0xfffffff
    assert events[-1]['reason']=='no_beneficial_width'
    tick(c,clock)
    assert not c.probes


def test_concurrent_call_restores_before_admission(rig):
    c,clock,events,masks,_=rig
    tick(c,clock,3)
    c.acquire(0,'overlap','another tool')
    assert masks[-1]==0xfffffff and c.probes[1]['invalid']
    tick(c,clock)
    assert not c.probes


def test_completion_invalidates_cohort_and_cancel_closes_readers(rig):
    c,clock,events,masks,_=rig
    tick(c,clock,3)
    readers=list(c.probes[1]['readers'].values())
    c.release('e1');tick(c,clock)
    assert not c.probes and all(r.closed for r in readers)
    c.stop(True)
    assert not c.calls and not c.requests


def test_counter_hardware_failure_propagates(rig,monkeypatch):
    c,clock,*_=rig
    def fail(tids):raise PermissionError('perf denied')
    monkeypatch.setattr(module,'GuestCounters',fail)
    with pytest.raises(PermissionError,match='perf denied'):tick(c,clock)


def test_repeated_gain_required_before_hold(rig,monkeypatch):
    c,clock,events,masks,_=rig
    monkeypatch.setattr(module,'compare_aba',lambda *a:dict(accept=True,reason='provisional_gain'))
    tick(c,clock,7)
    assert c.probes[1]['wins']==1 and c.probes[1]['phase']=='B'
    tick(c,clock,4)
    assert c.probes[1]['phase']=='hold'
    assert events[-1]['reason']=='provisional_hold'
    c.stop(True)
    assert masks[-1]==0xfffffff


def test_cache_mechanism_and_middle_phase_stability_required():
    cfg=MpamFeedbackPolicy()
    a={0:metric(),1:metric()}
    b={0:metric(100),1:metric(120,1.5,mpki=20)}
    assert not module.compare_aba(a,b,a,0,cfg)['accept']
    b[1]=metric(120,1.5,mpki=8,accesses=.2)
    assert module.compare_aba(a,b,a,0,cfg)['reason']=='probe_phase_change'
    c={0:metric(),1:metric(mpki=20)}
    assert module.compare_aba(a,b,c,0,cfg)['reason']=='baseline_drift'


def test_phase_instability_shortens_window_without_relaxing_gain(rig):
    c,clock,events,*_=rig
    tick(c,clock)
    c.probes[1]['window']=4
    old_gain=c.config.min_gain
    c._finish(1,'baseline_drift')
    assert c.windows[1]==2 and c.config.min_gain==old_gain


def test_feedback_priority_dispatch_does_not_consume_duration_prediction(rig):
    from clawbox.experiments.priority import PriorityDomain
    c,clock,*_=rig
    domain=object.__new__(PriorityDomain)
    domain.topology_mode='mpam';domain.mpam=c
    row=domain.acquire_tool_call(3,'missing-duration',vcpus=2,command='custom $SCRIPT',prediction=None)
    assert row['ways']==28 and row['release_required']


def test_ordinary_vm_attach_does_not_write_resctrl(rig,monkeypatch):
    c,clock,events,masks,moves=rig
    monkeypatch.setattr(module,'cache_domain',lambda cpus:1)
    c.attach(9,'runtime','0-79',[(100,'vcpu0')],Path('/unused'))
    c.attach(9,'tool','0-79',[(101,'vcpu0')],Path('/unused'))
    assert not masks and not moves
    assert c.vms[9,'tool'][1]==(101,)


def test_two_donors_share_one_mask_and_either_conflict_restores(rig):
    c,clock,events,masks,moves=rig
    c.config=c.config.model_copy(update={'donor_vms':2})
    tick(c,clock,3)
    assert set(c.probes[1]['donors'])=={(0,'tool'),(1,'tool')}
    assert len(moves)==2 and moves[0][1]==moves[1][1]
    c.acquire(1,'extra','unknown')
    assert masks[-1]==0xfffffff and c.probes[1]['invalid']
    tick(c,clock)
    assert all(group==c.root for _,group in moves[-2:])


def test_shared_pool_requires_each_donor_to_pass_harm_guard():
    a={i:metric() for i in range(4)}
    b={0:metric(100),1:metric(94),2:metric(120,1.5,mpki=8),3:metric(120,1.5,mpki=8)}
    assert not module.compare_aba(a,b,a,(0,1),MpamFeedbackPolicy())['accept']
    b[1]=metric(99)
    assert module.compare_aba(a,b,a,(0,1),MpamFeedbackPolicy())['accept']
