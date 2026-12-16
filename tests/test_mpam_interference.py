from pathlib import Path

import pytest

from clawbox.experiments import mpam_interference as module, mpam_pressure
from clawbox.experiments.spec import MpamClassPolicy


def policy():
    return dict(layout='interference_shared', classes=[
        dict(name='test', prefixes=[['pytest']], ways=[8,28,28])], interference=dict(
        min_active_vms=3,min_protected_vms=1,min_overlap_seconds=2,
        switch_p95_seconds=.01,switch_budget_fraction=.01,
        allow_unvalidated=True,rules=[dict(name='pair',restricted_classes=['test'],protected_classes=['test'],
            restricted_repositories=['test/donor'],protected_repositories=['test/beneficiary'],
            evidence_reference='unit-test hypothesis',ways=8)]))


@pytest.fixture
def rig(tmp_path,monkeypatch):
    clock=[0.];events=[]
    monkeypatch.setattr(module,'monotonic',lambda:clock[0])
    monkeypatch.setattr(mpam_pressure,'cache_domain',int)
    controller=module.InterferencePartition('interference',policy(),events.append,tmp_path,occupancy_interval=30)
    controller.full={1:0xfffffff,2:0xfffffff}
    for group in controller._groups().values():group.mkdir()
    for i in range(6):
        leaf=tmp_path/str(i);leaf.mkdir();(leaf/'cgroup.threads').write_text(str(i+10))
        controller.attach(i,'tool','1' if i<4 else '2',[(i+10,'vcpu')],leaf)
    return controller,clock,events


def call(c,i,eid,repo='test/donor',seconds=10,command='pytest'):
    return c.acquire(i,eid,command,repository=repo,duration={'predicted_duration_seconds':seconds})


def active(c):
    call(c,0,'beneficiary','test/beneficiary')
    call(c,1,'other',None,command='custom')


def test_matching_repository_coactivity_and_cost_are_required(rig):
    c,clock,_=rig
    active(c)
    assert call(c,2,'short',seconds=.3)['reason']=='switch_cost_not_amortized'
    c.release('short')
    assert call(c,2,'unknown','another/repo')['ways']==28
    c.release('unknown')
    assert call(c,2,'donor')['ways']==8
    assert c.current[0,'tool']==0
    assert call(c,3,'extra')['reason']=='restriction_budget_full'
    assert call(c,4,'other-domain')['ways']==28


def test_no_late_entry_and_revoked_call_never_reenters(rig):
    c,clock,_=rig
    call(c,2,'early')
    active(c);c.sample()
    assert c.current[2,'tool']==0
    c.release('early');call(c,2,'donor')
    assert c.current[2,'tool']==255
    c.release('beneficiary');c.sample()
    assert c.current[2,'tool']==0
    call(c,0,'new-beneficiary','test/beneficiary');c.sample()
    assert c.current[2,'tool']==0


def test_concurrent_unknown_revokes_before_admission_and_no_reentry(rig):
    c,_,events=rig;active(c);call(c,2,'donor')
    assert call(c,2,'opaque',command='custom')['ways']==28
    c.release('opaque');c.sample()
    assert c.current[2,'tool']==0
    switches=[e for e in events if e.get('action')=='switch' and e.get('session_index')==2]
    assert len(switches)==3  # initial attach, one entry, one restore


def test_prediction_expiry_no_poll_writes_when_unchanged(rig):
    c,clock,events=rig;active(c);call(c,2,'donor')
    count=c.events['switch']
    for _ in range(4):c.sample()
    assert c.events['switch']==count
    clock[0]=11;c.sample()
    assert c.current[2,'tool']==0


def test_candidate_evidence_cannot_be_reported_as_measured(rig):
    c,_,_=rig
    c.config=c.config.model_copy(update={'allow_unvalidated':False})
    active(c)
    assert call(c,2,'candidate')['reason']=='unvalidated_pair'
    raw=policy();raw['interference']['rules'][0]['evidence']='paired'
    with pytest.raises(ValueError,match='positive'):MpamClassPolicy.model_validate(raw)
    raw['interference']['rules'][0]['net_gain_lower_bound']=.01
    assert MpamClassPolicy.model_validate(raw)


def test_invalid_prediction_and_hardware_errors_propagate(rig,monkeypatch):
    c,_,_=rig
    with pytest.raises(ValueError):call(c,0,'invalid',seconds=float('nan'))
    assert not c.calls
    active(c)
    def fail(*a,**kw):raise OSError('resctrl write failed')
    monkeypatch.setattr(c,'_apply',fail)
    with pytest.raises(OSError,match='resctrl'):call(c,2,'donor')


def test_invalid_rules_rejected():
    raw=policy();raw['interference']['rules'][0]['restricted_classes']=['missing']
    with pytest.raises(ValueError,match='unknown classes'):MpamClassPolicy.model_validate(raw)
    raw=policy();raw['interference']['rules'][0]['ways']=4
    with pytest.raises(ValueError,match='class ways'):MpamClassPolicy.model_validate(raw)
    raw=policy();raw['interference']['rules'][0]['restricted_repositories']=['*']
    with pytest.raises(ValueError,match='identities'):MpamClassPolicy.model_validate(raw)


def test_release_and_cancel_restore_or_remove_claims(rig):
    c,_,_=rig;active(c);call(c,2,'donor');c.release('donor')
    assert c.current[2,'tool']==0
    call(c,2,'another');c.stop(True)
    assert not c.calls and not c.records and not c.requests


def test_selected_preset_requires_test_anchor_and_retains_candidate_label():
    import yaml
    from clawbox.experiments.mpam import classify_command
    path=Path(__file__).resolve().parents[1]/'configs/experiments/llc/candidates/interference-v1/baseline.yaml'
    raw=yaml.safe_load(path.read_text())
    p=MpamClassPolicy.model_validate(raw['mechanisms']['placement']['mpam_class_policy'])
    rule=p.interference.rules[0]
    assert rule.required_classes==('test',) and rule.evidence=='candidate'
    assert rule.net_gain_lower_bound is None
    for command in ['pytest tests/test_optimizer.py', 'python3 -m pytest tests/test_parser.py | tail -20']:
        names={x.name for x in classify_command(command,p)}
        assert set(rule.required_classes)<=names<=set(rule.restricted_classes)
    assert not set(rule.required_classes)<={x.name for x in classify_command('tail -20 report',p)}
    assert 'dependency_install_concurrency' not in raw['execution']
