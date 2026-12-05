#!/usr/bin/env python3
"""Build paper-ready Tool-specific snapshot access evidence from one event log."""

from __future__ import annotations

import argparse
from collections import defaultdict
import hashlib
import json
import math
from pathlib import Path
import statistics


def percentile(values, q):
    values = sorted(float(value) for value in values)
    if not values:
        return None
    position = (len(values)-1)*q
    left, right = math.floor(position), math.ceil(position)
    if left == right:
        return values[left]
    return values[left]*(right-position)+values[right]*(position-left)


def weighted_coverage(rows, overlap):
    denominator = sum(int(row.get('accessed_pages') or 0) for row in rows)
    numerator = sum(int(row.get(overlap) or 0) for row in rows)
    return numerator/denominator if denominator else None


def sampled_hit_rate(rows):
    denominator = sum(int(row.get('sampled_planned_pages') or 0) for row in rows)
    numerator = sum(int(row.get('used_prefetched_pages') or 0) for row in rows)
    return numerator/denominator if denominator else None


def sampled_subset_hit_rate(rows, prefix):
    denominator = sum(int(row.get(f'sampled_{prefix}_pages') or 0) for row in rows)
    numerator = sum(int(row.get(f'used_{prefix}_pages') or 0) for row in rows)
    return numerator/denominator if denominator else None


def ratio(numerator, denominator):
    return numerator/denominator if denominator else None


def read_events(path):
    events = []
    with path.open(encoding='utf-8') as stream:
        for line_number, line in enumerate(stream, 1):
            if not line.strip():
                continue
            try:
                events.append(json.loads(line))
            except json.JSONDecodeError as exc:
                raise RuntimeError(f'{path}:{line_number}: invalid JSON event') from exc
    return events


def summarize(path, *, min_samples=3):
    events = read_events(path)
    access = [row for row in events
              if row.get('event') == 'snapshot_tool_access'
              and isinstance(row.get('tool_profile_key'), str)]
    plans = [row for row in events
             if row.get('event') == 'snapshot_hot_prefetch_planned']
    observed = [row for row in events
                if row.get('event') == 'snapshot_hot_prefetch_observed']
    access_by_key, plans_by_key, observed_by_key = defaultdict(list), defaultdict(list), defaultdict(list)
    for row in access:
        access_by_key[row['tool_profile_key']].append(row)
    for row in plans:
        key = row.get('tool_profile_key')
        if isinstance(key, str):
            plans_by_key[key].append(row)
    for row in observed:
        key = row.get('actual_tool_profile_key')
        if isinstance(key, str):
            observed_by_key[key].append(row)

    planned_pages = sum(int(row.get('planned_pages') or 0) for row in plans)
    private_hot_pages = sum(int(row.get('private_hot_pages') or 0) for row in plans)
    predicted_planned_pages = sum(int(row.get(
        'predicted_planned_pages', row.get('private_hot_pages')) or 0) for row in plans)
    spatial_pages = sum(int(row.get('spatial_prefetch_pages') or 0) for row in plans)
    sampled_pages = sum(int(row.get('sampled_planned_pages') or 0) for row in observed)
    used_pages = sum(int(row.get('used_prefetched_pages') or 0) for row in observed)
    unobserved_pages = sum(int(row.get('unobserved_planned_pages') or 0) for row in observed)
    attributed = [row for row in observed
                  if 'sampled_predicted_pages' in row and 'sampled_spatial_pages' in row]
    attribution_available = bool(observed) and len(attributed) == len(observed)
    sampled_predicted_pages = sum(int(row.get('sampled_predicted_pages') or 0)
                                  for row in attributed)
    used_predicted_pages = sum(int(row.get('used_predicted_pages') or 0)
                               for row in attributed)
    sampled_spatial_pages = sum(int(row.get('sampled_spatial_pages') or 0)
                                for row in attributed)
    used_spatial_pages = sum(int(row.get('used_spatial_pages') or 0)
                             for row in attributed)
    plans_by_source, observed_by_source = defaultdict(list), defaultdict(list)
    for row in plans:
        plans_by_source[str(row.get('profile_source') or 'unknown')].append(row)
    for row in observed:
        observed_by_source[str(row.get('profile_source') or 'unknown')].append(row)
    profile_sources = {}
    for source in sorted(set(plans_by_source) | set(observed_by_source)):
        source_plans = plans_by_source[source]
        source_observed = observed_by_source[source]
        profile_sources[source] = {
            'prefetch_plans': len(source_plans),
            'nonempty_prefetch_plans': sum(
                int(row.get('planned_pages') or 0) > 0 for row in source_plans),
            'prefetch_observations': len(source_observed),
            'sampled_planned_pages': sum(
                int(row.get('sampled_planned_pages') or 0)
                for row in source_observed),
            'used_prefetched_pages': sum(
                int(row.get('used_prefetched_pages') or 0)
                for row in source_observed),
            'sampled_prefetch_hit_rate': sampled_hit_rate(source_observed),
            'sampled_predicted_pages': sum(
                int(row.get('sampled_predicted_pages') or 0)
                for row in source_observed),
            'used_predicted_pages': sum(
                int(row.get('used_predicted_pages') or 0)
                for row in source_observed),
            'sampled_predicted_hit_rate': sampled_subset_hit_rate(
                source_observed, 'predicted'),
            'sampled_spatial_pages': sum(
                int(row.get('sampled_spatial_pages') or 0)
                for row in source_observed),
            'used_spatial_pages': sum(
                int(row.get('used_spatial_pages') or 0)
                for row in source_observed),
            'sampled_spatial_hit_rate': sampled_subset_hit_rate(
                source_observed, 'spatial'),
        }

    same_previous = [row for row in access if row.get('same_key_history_available')]
    adjacent_same = [row for row in access if row.get('previous_window_same_key')]
    adjacent_different = [row for row in access
                          if row.get('previous_window_available')
                          and isinstance(row.get('previous_window_profile_key'), str)
                          and not row.get('previous_window_same_key')]
    keys = {}
    for key, rows in sorted(access_by_key.items(), key=lambda item: (-len(item[1]), item[0])):
        if len(rows) < min_samples:
            continue
        key_same = [row for row in rows if row.get('same_key_history_available')]
        key_cross = [row for row in rows
                     if row.get('previous_window_available')
                     and isinstance(row.get('previous_window_profile_key'), str)
                     and not row.get('previous_window_same_key')]
        key_plans = plans_by_key.get(key, ())
        key_observed = observed_by_key.get(key, ())
        hot_total = sum(int(row.get('hot_pages') or 0) for row in key_plans)
        private_total = sum(int(row.get('private_hot_pages') or 0) for row in key_plans)
        keys[key] = {
            'access_samples': len(rows),
            'accessed_pages_p50': percentile((row.get('accessed_pages', 0) for row in rows), .5),
            'accessed_pages_p90': percentile((row.get('accessed_pages', 0) for row in rows), .9),
            'same_key_previous_pairs': len(key_same),
            'same_key_previous_weighted_current_coverage': weighted_coverage(
                key_same, 'same_key_reused_pages'),
            'cross_key_adjacent_pairs': len(key_cross),
            'cross_key_adjacent_weighted_current_coverage': weighted_coverage(
                key_cross, 'previous_window_reused_pages'),
            'prefetch_plans': len(key_plans),
            'private_hot_page_fraction': ratio(private_total, hot_total),
            'planned_kib_p50': (percentile(
                (row.get('planned_bytes', 0) for row in key_plans), .5)/1024
                if key_plans else None),
            'spatial_expansion_factor': ratio(
                sum(int(row.get('planned_pages') or 0) for row in key_plans),
                private_total),
            'prefetch_observations': len(key_observed),
            'sampled_prefetch_hit_rate': sampled_hit_rate(key_observed),
            'sampled_predicted_hit_rate': sampled_subset_hit_rate(
                key_observed, 'predicted'),
            'sampled_spatial_hit_rate': sampled_subset_hit_rate(
                key_observed, 'spatial'),
        }

    # Other event families may use run_id for an Agent-internal execution.  The
    # snapshot evidence rows use it for the experiment and are authoritative
    # for this report.
    run_ids = sorted({str(row['run_id']) for row in (*access, *plans, *observed)
                      if row.get('run_id')})
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    return {
        'schema_version': 2,
        'source': {'event_log': str(path.resolve()), 'sha256': digest, 'run_ids': run_ids},
        'scope': {
            'access_samples': len(access),
            'tool_profile_keys': len(access_by_key),
            'reported_keys': len(keys),
            'minimum_samples_per_reported_key': min_samples,
            'prefetch_plans': len(plans),
            'nonempty_prefetch_plans': sum(
                int(row.get('planned_pages') or 0) > 0 for row in plans),
            'prefetch_observations': len(observed),
        },
        'modeling_evidence': {
            'same_key_previous_occurrence': {
                'pairs': len(same_previous),
                'weighted_current_page_coverage': weighted_coverage(
                    same_previous, 'same_key_reused_pages'),
            },
            'adjacent_same_key': {
                'pairs': len(adjacent_same),
                'weighted_current_page_coverage': weighted_coverage(
                    adjacent_same, 'previous_window_reused_pages'),
            },
            'adjacent_different_key': {
                'pairs': len(adjacent_different),
                'weighted_current_page_coverage': weighted_coverage(
                    adjacent_different, 'previous_window_reused_pages'),
            },
        },
        'prefetch_evidence': {
            'sampled_planned_pages': sampled_pages,
            'used_prefetched_pages': used_pages,
            'sampled_prefetch_hit_rate': ratio(used_pages, sampled_pages),
            'unobserved_planned_pages': unobserved_pages,
            'planned_pages': planned_pages,
            'private_hot_pages': private_hot_pages,
            'predicted_planned_pages': predicted_planned_pages,
            'spatial_prefetch_pages': spatial_pages,
            'spatial_page_fraction': ratio(spatial_pages, planned_pages),
            'spatial_expansion_factor': ratio(planned_pages, predicted_planned_pages),
            'spatial_hit_attribution_available': attribution_available,
            'sampled_predicted_pages': sampled_predicted_pages,
            'used_predicted_pages': used_predicted_pages,
            'sampled_predicted_hit_rate': ratio(
                used_predicted_pages, sampled_predicted_pages),
            'sampled_spatial_pages': sampled_spatial_pages,
            'used_spatial_pages': used_spatial_pages,
            'sampled_spatial_hit_rate': ratio(used_spatial_pages, sampled_spatial_pages),
            'by_profile_source': profile_sources,
        },
        'tools': keys,
        'measurement_limits': [
            'Page access is measured on the bounded page-idle address sample, not every guest page.',
            'Prefetch hit rate covers planned pages present in that sample; unobserved planned pages are reported separately.',
            'Same-key previous occurrence may be separated by other tools; adjacent same/different rows provide the equal-distance comparison.',
            ('Predicted and same-block spatial pages have separate sampled hit attribution.'
             if attribution_available else
             'This input predates separate predicted and same-block spatial hit attribution.'),
        ],
    }


def percent(value):
    return 'n/a' if value is None else f'{100*value:.1f}%'


def number(value):
    return 'n/a' if value is None else f'{value:.1f}'


def markdown(summary):
    evidence = summary['modeling_evidence']
    previous = evidence['same_key_previous_occurrence']
    same = evidence['adjacent_same_key']
    different = evidence['adjacent_different_key']
    prefetch = summary['prefetch_evidence']
    sources = prefetch['by_profile_source']
    lines = [
        '# Tool-specific snapshot access evidence', '',
        f"Access samples: {summary['scope']['access_samples']}; "
        f"Tool categories: {summary['scope']['tool_profile_keys']}; "
        f"prefetch observations: {summary['scope']['prefetch_observations']}.", '',
        'The previous occurrence of the same Tool category covers '
        f"{percent(previous['weighted_current_page_coverage'])} of current sampled pages "
        f"across {previous['pairs']} comparable pairs. For immediately adjacent windows, "
        f"same-category coverage is {percent(same['weighted_current_page_coverage'])} "
        f"({same['pairs']} pairs), versus {percent(different['weighted_current_page_coverage'])} "
        f"after a category change ({different['pairs']} pairs).", '',
        f"Across {summary['scope']['prefetch_observations']} restore observations, "
        f"{prefetch['used_prefetched_pages']} of {prefetch['sampled_planned_pages']} "
        f"sampled planned pages were accessed ({percent(prefetch['sampled_prefetch_hit_rate'])}). "
        f"64 KiB block expansion added {prefetch['spatial_prefetch_pages']} pages "
        f"({percent(prefetch['spatial_page_fraction'])} of the plan). "
        f"Sampled predicted-page hit rate is {percent(prefetch['sampled_predicted_hit_rate'])}; "
        f"sampled same-block spatial-page hit rate is {percent(prefetch['sampled_spatial_hit_rate'])}.", '',
        *(f"{source}: {row['used_prefetched_pages']} of "
          f"{row['sampled_planned_pages']} sampled planned pages were accessed "
          f"({percent(row['sampled_prefetch_hit_rate'])}) across "
          f"{row['prefetch_observations']} observations."
          for source, row in sources.items()),
        '',
        '| Tool category | samples | accessed pages p50/p90 | same-key pairs | same-key coverage | cross-key pairs | cross-key coverage | private fraction | planned KiB p50 | sampled prefetch hit |',
        '|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|',
    ]
    for key, row in summary['tools'].items():
        label = key.replace('|', '\\|')
        p50 = row['accessed_pages_p50']
        p90 = row['accessed_pages_p90']
        lines.append(
            f"| {label} | {row['access_samples']} | {p50:.0f}/{p90:.0f} | "
            f"{row['same_key_previous_pairs']} | "
            f"{percent(row['same_key_previous_weighted_current_coverage'])} | "
            f"{row['cross_key_adjacent_pairs']} | "
            f"{percent(row['cross_key_adjacent_weighted_current_coverage'])} | "
            f"{percent(row['private_hot_page_fraction'])} | "
            f"{number(row['planned_kib_p50'])} | "
            f"{percent(row['sampled_prefetch_hit_rate'])} |"
        )
    lines.extend(['', 'Limits:', ''])
    lines.extend(f"- {value}" for value in summary['measurement_limits'])
    return '\n'.join(lines)+'\n'


def main():
    parser = argparse.ArgumentParser(
        description='Summarize Tool-specific hot-page reuse and prefetch evidence.')
    parser.add_argument('event_log', type=Path)
    parser.add_argument('--json', type=Path, required=True, dest='json_output')
    parser.add_argument('--markdown', type=Path, required=True)
    parser.add_argument('--min-samples', type=int, default=3)
    args = parser.parse_args()
    if args.min_samples < 1:
        parser.error('--min-samples must be at least 1')
    result = summarize(args.event_log, min_samples=args.min_samples)
    args.json_output.parent.mkdir(parents=True, exist_ok=True)
    args.markdown.parent.mkdir(parents=True, exist_ok=True)
    args.json_output.write_text(json.dumps(result, indent=2, sort_keys=True)+'\n', encoding='utf-8')
    args.markdown.write_text(markdown(result), encoding='utf-8')


if __name__ == '__main__':
    main()
