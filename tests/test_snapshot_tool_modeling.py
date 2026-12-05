import json

from scripts.analyze_snapshot_tool_modeling import markdown, summarize


def test_tool_modeling_summary_separates_same_and_cross_key_reuse(tmp_path):
    rows = [
        dict(event='snapshot_tool_access', run_id='run', tool_profile_key='exec:pytest',
             accessed_pages=2, same_key_history_available=False,
             previous_window_available=False, previous_window_same_key=False),
        dict(event='snapshot_tool_access', run_id='run', tool_profile_key='exec:git',
             accessed_pages=2, same_key_history_available=False,
             previous_window_available=True, previous_window_profile_key='exec:pytest',
             previous_window_same_key=False, previous_window_reused_pages=1),
        dict(event='snapshot_tool_access', run_id='run', tool_profile_key='exec:pytest',
             accessed_pages=2, same_key_history_available=True, same_key_reused_pages=2,
             previous_window_available=True, previous_window_profile_key='exec:git',
             previous_window_same_key=False, previous_window_reused_pages=0),
        dict(event='snapshot_hot_prefetch_planned', run_id='run',
             tool_profile_key='exec:pytest', hot_pages=2, private_hot_pages=1,
             planned_pages=16, predicted_planned_pages=1,
             spatial_prefetch_pages=15, planned_bytes=65536),
        dict(event='snapshot_hot_prefetch_observed', run_id='run',
             actual_tool_profile_key='exec:pytest', sampled_planned_pages=2,
             unobserved_planned_pages=14, used_prefetched_pages=1,
             sampled_predicted_pages=1, used_predicted_pages=1,
             sampled_spatial_pages=1, used_spatial_pages=0),
        # run_id has a different meaning in unrelated Agent event families and
        # must not leak into the experiment identity reported here.
        dict(event='model_response_timing', run_id='agent-internal'),
    ]
    source = tmp_path/'events.jsonl'
    source.write_text('\n'.join(json.dumps(row) for row in rows)+'\n')
    result = summarize(source, min_samples=1)
    assert result['modeling_evidence']['same_key_previous_occurrence'] == {
        'pairs': 1, 'weighted_current_page_coverage': 1.0}
    assert result['modeling_evidence']['adjacent_different_key'] == {
        'pairs': 2, 'weighted_current_page_coverage': .25}
    assert result['source']['run_ids'] == ['run']
    assert result['prefetch_evidence'] == {
        'sampled_planned_pages': 2,
        'used_prefetched_pages': 1,
        'sampled_prefetch_hit_rate': .5,
        'unobserved_planned_pages': 14,
        'planned_pages': 16,
        'private_hot_pages': 1,
        'predicted_planned_pages': 1,
        'spatial_prefetch_pages': 15,
        'spatial_page_fraction': 15/16,
        'spatial_expansion_factor': 16,
        'spatial_hit_attribution_available': True,
        'sampled_predicted_pages': 1,
        'used_predicted_pages': 1,
        'sampled_predicted_hit_rate': 1,
        'sampled_spatial_pages': 1,
        'used_spatial_pages': 0,
        'sampled_spatial_hit_rate': 0,
        'by_profile_source': {
            'unknown': {
                'prefetch_plans': 1,
                'nonempty_prefetch_plans': 1,
                'prefetch_observations': 1,
                'sampled_planned_pages': 2,
                'used_prefetched_pages': 1,
                'sampled_prefetch_hit_rate': .5,
                'sampled_predicted_pages': 1,
                'used_predicted_pages': 1,
                'sampled_predicted_hit_rate': 1,
                'sampled_spatial_pages': 1,
                'used_spatial_pages': 0,
                'sampled_spatial_hit_rate': 0,
            },
        },
    }
    pytest = result['tools']['exec:pytest']
    assert pytest['private_hot_page_fraction'] == .5
    assert pytest['spatial_expansion_factor'] == 16
    assert pytest['sampled_prefetch_hit_rate'] == .5
    assert pytest['sampled_predicted_hit_rate'] == 1
    assert pytest['sampled_spatial_hit_rate'] == 0
    report = markdown(result)
    assert 'same-category coverage' in report
    assert 'exec:pytest' in report
    assert '1 of 2 sampled planned pages' in report
    assert 'predicted-page hit rate is 100.0%' in report
