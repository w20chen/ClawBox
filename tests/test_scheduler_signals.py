import pytest

from serving_sim.signals.scheduler_signals import (
    SchedulerSignalError,
    SchedulerSignalStore,
    request_metadata,
)
from serving_sim.policies.config import configure_policy


def signal(revision=1, event='tool.progress', **fields):
    value = dict(protocol=1, event=event, program_id='p0', turn_id=2,
                 revision=revision, observed_at=10.0)
    if event.startswith('tool.'):
        value.update(tool_call_id=2, tool_names=['search'])
    value.update(fields)
    return value


def test_monotonic_revision_duplicate_and_conflict():
    store = SchedulerSignalStore()
    first = signal(remaining_s=3.0, valid_for_s=1.0)
    assert store.observe(first, 10.0)['duplicate'] is False
    assert store.observe(dict(first), 10.0)['duplicate'] is True
    with pytest.raises(SchedulerSignalError, match='different contents') as exc:
        store.observe(dict(first, remaining_s=2.0), 10.0)
    assert exc.value.status_code == 409
    store.observe(signal(3, event='tool.finished'), 11.0)
    with pytest.raises(SchedulerSignalError, match='stale revision'):
        store.observe(signal(2, event='tool.started'), 11.0)


def test_forecast_expires_without_erasing_audit():
    store = SchedulerSignalStore()
    store.observe(signal(remaining_s=3.0, valid_for_s=1.0), 10.0)
    assert store.snapshot('p0', 10.5)['remaining_s'] == 3.0
    expired = store.snapshot('p0', 11.0)
    assert expired['forecast_expired'] is True
    assert 'remaining_s' not in expired
    assert 'remaining_s' in store.audit[0]


def test_terminal_is_final_and_future_observation_is_rejected():
    store = SchedulerSignalStore()
    terminal = signal(event='program.finished', completed=True)
    assert store.observe(terminal, 10.0)['terminal'] is True
    with pytest.raises(SchedulerSignalError, match='already terminal'):
        store.observe(signal(2, event='turn.started'), 11.0)
    with pytest.raises(SchedulerSignalError, match='ahead'):
        SchedulerSignalStore().observe(signal(observed_at=12.0), 11.0)


def test_event_specific_fields_are_required():
    value = signal(event='handoff.forecast')
    with pytest.raises(SchedulerSignalError, match='handoff.forecast requires'):
        SchedulerSignalStore().observe(value, 10.0)
    value = signal(event='tool.started')
    del value['tool_names']
    with pytest.raises(SchedulerSignalError, match='tool.started requires'):
        SchedulerSignalStore().observe(value, 10.0)


def test_request_metadata_is_strict_and_causal_fields_are_explicit():
    value = request_metadata(dict(protocol=1, program_id='p', turn_id=1,
                                  final=False, tool_names=['search']))
    assert value['tool_names'] == ['search']
    with pytest.raises(SchedulerSignalError, match='unknown'):
        request_metadata(dict(value, remaining_s=1.0))
    with pytest.raises(SchedulerSignalError, match='positive integer'):
        request_metadata(dict(value, turn_id=0))


def policy_cfg(cards=2):
    return dict(router='dynamo', layout=[dict(role='A', overlays=[]) for _ in range(cards)],
                topology=dict(router=dict(affinity_s=0)), validity={})


def test_policy_configuration_records_implementation_and_digests(tmp_path):
    native = policy_cfg()
    configure_policy(native, 'native')
    assert native['router_policy'] == 'kv'
    assert native['policy']['name'] == 'native'

    thunder = policy_cfg()
    configure_policy(thunder, 'thunderagent')
    assert thunder['router_policy'] == 'thunderagent'
    assert thunder['topology']['router']['affinity_s'] == 1800
    assert len(thunder['policy']['policy_yaml_sha256']) == 64

    profile = tmp_path / 'profile.json'
    profile.write_text('{}')
    continuum = policy_cfg()
    configure_policy(continuum, 'continuum', profile)
    assert continuum['layout'][0]['overlays'] == ['continuum']
    assert continuum['policy']['profile_sha256'] == continuum['layout'][0]['continuum_profile_sha256']
