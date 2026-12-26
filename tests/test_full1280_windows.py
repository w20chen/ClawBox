import pytest

from scripts.report_full1280_windows import summarize


def event(name, t, session='a', **kwargs):
    return dict(event=name, wall_time_ns=int((100 + t) * 1e9), session_id=session, **kwargs)


def tool(name, t, key, scope='agent-tool'):
    return event('tool_' + name, t, execution_id=key, execution_scope=scope, case_id='project__repo-1')


def test_bins_clip_concurrent_commands_and_include_the_censored_session():
    rows = [
        event('session_dispatched', 0), event('session_dispatched', 1, 'b'),
        event('agent_runnable', 2), event('agent_runnable', 5, 'b'),
        tool('admitted', 3, 'x'), tool('admitted', 4, 'y'),
        tool('admitted', 1, 'other', 'maintenance'),
        tool('completed', 5, 'x'), tool('completed', 7, 'y'),
        tool('admitted', 7, 'pending'),
        event('final_response_observed', 9, observed_unix_s=108.),
        event('session_complete', 10, valid=True),
        tool('completed', 13, 'pending'),
    ]
    report = dict(window=dict(origin=100., seconds=12., cutoff_reached=True, offered=2),
                  rows={'0': {'session': 'a'}}, agent_tools={'completed': 2},
                  inflight={'mean': 13/12})
    result = summarize(rows, report, 5, 'project')
    first, mid, tail = result['bins']
    assert first['tool_mean'] == .4 and mid['tool_mean'] == mid['owner_tool_mean'] == .6
    assert mid['agent_tools'] == 2 and tail['valid_complete'] == 1
    assert tail['start_s'] == 10 and tail['end_s'] == 12 and tail['inflight_mean'] == 1
    assert result['mean_time_to_final_or_cutoff_s'] == 9.5
    assert result['censored_tool_calls'] == 1 and result['unmatched_tool_completions'] == 0
    with pytest.raises(ValueError, match='duplicate'):
        summarize([*rows, tool('completed', 9, 'x')], report)
    with pytest.raises(ValueError, match='do not match'):
        summarize(rows, {**report, 'rows': {'0': {'session': 'missing'}}})
    with pytest.raises(ValueError, match='positive'):
        summarize(rows, report, 0)
