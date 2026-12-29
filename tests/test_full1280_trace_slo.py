import hashlib
import json
from io import BytesIO

import pytest

from scripts.report_full1280_trace_slo import observations, references, score


def test_case_deadline_uses_planned_arrival_and_one_slot_per_dispatch():
    refs = {'slow': {'elapsed_s': 20}, 'fast': {'elapsed_s': 2}}
    offered = {
        '0': dict(case='fast', arrival=1, answer=7),
        '1': dict(case='fast', arrival=2, dispatched=5, answer=8.1),
        '2': dict(case='fast', arrival=54),
        '3': dict(case='slow', arrival=1, answer=60),
        '4': dict(case='slow', arrival=2),
    }
    r = score(offered, refs, 60)
    assert r['due'] == 3 and r['due_met'] == 1 and r['due_fraction'] == pytest.approx(1/3)
    assert r['on_time'] == r['goodput_per_min'] == 2
    assert r['pending'] == r['overdue'] == r['late'] == 1
    assert r['rows']['1']['status'] == 'late'
    assert r['rows']['3']['status'] == 'on_time' and not r['rows']['3']['due']


def test_early_answers_contribute_goodput_when_no_deadline_has_matured():
    result = score({'0': dict(case='A', arrival=1, answer=6)}, {'A': dict(elapsed_s=20)}, 30)
    assert result['goodput_per_min'] == 2 and result['due_fraction'] is None
    with pytest.raises(ValueError, match='original GPU bundle'):
        score({'0': dict(case='A', arrival=1)}, {}, 30)


def test_late_publication_does_not_change_host_receipt_time():
    audit = dict(window=dict(cutoff_reached=True, origin=100, seconds=10, offered=1),
                 startup={'0000': dict(case='task', dispatched=3)})
    events = [dict(event='session_dispatched', case_id='task', session_id='test-0000',
                   scheduled_offset_seconds=1, wall_time_ns=103*10**9),
              dict(event='final_response_observed', session_id='test-0000',
                   observed_unix_s=110, wall_time_ns=111*10**9)]

    def load(items):
        return observations(BytesIO(b'\n'.join(json.dumps(x).encode() for x in items)), audit)

    actual, _ = load(events)
    assert actual['0000'] == dict(case='task', arrival=1, answer=10)
    with pytest.raises(ValueError, match='duplicate final'):
        load(events + [events[1]])
    with pytest.raises(ValueError, match='dispatch counts'):
        load([])
    audit['window']['cutoff_reached'] = False
    with pytest.raises(ValueError, match='finalized'):
        load(events)


@pytest.mark.parametrize('duration', [0, -1, None, True, '3', 2.5])
def test_reference_uses_only_the_verified_original_summary(tmp_path, duration):
    source = tmp_path / 'task.trace.jsonl'
    source.write_bytes(b'{"type":"trace_metadata","instance_id":"x"}\n' +
                       json.dumps(dict(type='summary', elapsed_s=duration)).encode())
    entry = dict(case_id='x', source_path=str(source), source_sha256=hashlib.sha256(source.read_bytes()).hexdigest())
    (tmp_path / 'gpu-provenance.json').write_text(json.dumps(dict(cases=[entry])))
    if duration == 2.5:
        assert references(tmp_path)['x']['elapsed_s'] == 2.5
    else:
        with pytest.raises(ValueError, match='elapsed_s'):
            references(tmp_path)
    source.write_bytes(source.read_bytes() + b'\n')
    with pytest.raises(ValueError, match='wrong original trace'):
        references(tmp_path)
