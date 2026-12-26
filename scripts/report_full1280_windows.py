"""Review how offered load, completions and tool occupancy change within a Full 1280 run."""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import json
import math
from pathlib import Path

from clawbox.experiments.full1280_audit import covered


def summarize(events, audit, width=900, owner='PennyLaneAI'):
    bounds = audit['window']
    origin, duration = bounds['origin'], bounds['seconds']
    if width <= 0 or duration <= 0 or not bounds['cutoff_reached']:
        raise ValueError('expected a positive interval and a finalized fixed window')
    bins = [Counter() for _ in range(math.ceil(duration / width))]
    targets = {row['session'] for row in audit['rows'].values()}
    dispatch, runnable, terminal, final, starts, stops = {}, {}, {}, {}, {}, {}
    for event in events:
        name, sid = event['event'], event.get('session_id')
        if name == 'final_response_observed':
            observed = event['observed_unix_s'] - origin
            if 0 <= observed <= duration:
                final[sid] = observed
        t = int(event['wall_time_ns']) / 1e9 - origin
        if not 0 <= t <= duration:
            continue
        row = bins[min(len(bins) - 1, int(t // width))]
        if name in ('session_dispatched', 'agent_runnable', 'session_failed', 'sandbox_paused', 'sandbox_restored'):
            row[name] += 1
        if name == 'session_dispatched':
            dispatch[sid] = t
        elif name == 'agent_runnable':
            runnable[sid] = t
        elif name == 'session_failed':
            terminal[sid] = t
        elif name == 'session_complete' and event['valid'] and sid in targets:
            row['valid_complete'] += 1
        elif name in ('tool_admitted', 'tool_completed') and event.get('execution_scope') == 'agent-tool':
            key = (sid, event['execution_id'])
            if name == 'tool_admitted':
                if key in starts:
                    raise ValueError('duplicate tool admission')
                starts[key] = (t, event['case_id'].split('__', 1)[0])
            else:
                if key in stops:
                    raise ValueError('duplicate tool completion')
                stops[key] = t
                row['agent_tools'] += 1

    terminal.update(final)
    if (len(dispatch) != bounds['offered'] or not dispatch or not targets <= dispatch.keys()
            or sum(row['valid_complete'] for row in bins) != len(targets)
            or sum(row['agent_tools'] for row in bins) != audit['agent_tools']['completed']):
        raise ValueError('run counts or sessions do not match the audit')
    intervals = defaultdict(lambda: defaultdict(list))
    for sid, start in runnable.items():
        intervals['inflight'][sid].append((start, terminal.get(sid, duration)))
    for (sid, key), (t, project) in starts.items():
        end = min(stops.get((sid, key), duration), terminal.get(sid, duration))
        if end < t:
            raise ValueError('agent tool ended before admission')
        intervals['tool'][sid].append((t, end))
        if project == owner:
            intervals['owner_tool'][sid].append((t, end))

    for i, row in enumerate(bins):
        start, end = i * width, min((i + 1) * width, duration)
        row.update(start_s=start, end_s=end, agent_tool_rate=row['agent_tools'] / (end - start))
        for name in ('inflight', 'tool', 'owner_tool'):
            # Concurrent commands in one session occupy one sandbox pair.
            area = sum(covered(spans, start, end) for spans in intervals[name].values())
            row[name + '_mean'] = area / (end - start)
    mean = sum(row['inflight_mean'] * (row['end_s'] - row['start_s']) for row in bins) / duration
    if not math.isclose(mean, audit['inflight']['mean'], abs_tol=1e-5):
        raise ValueError('inflight time does not match the audit')
    return dict(bins=bins, owner=owner, unmatched_tool_completions=len(stops.keys() - starts.keys()),
                censored_tool_calls=len(starts.keys() - stops.keys()),
                mean_time_to_final_or_cutoff_s=sum(final.get(s, duration) - t for s, t in dispatch.items())
                / len(dispatch))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('report', type=Path, help='JSON from full1280_audit')
    parser.add_argument('--events', type=Path, help='override the event path recorded in the audit')
    parser.add_argument('--width', type=int, default=900)
    parser.add_argument('--owner', default='PennyLaneAI', help='case ID prefix before the double underscore')
    parser.add_argument('--out', required=True, type=Path)
    args = parser.parse_args()
    audit = json.loads(args.report.read_text(encoding='utf-8'))
    with (args.events or Path(audit['events'])).open('rb') as stream:
        result = summarize(map(json.loads, stream), audit, args.width, args.owner)
    with args.out.open('x', encoding='utf-8') as output:
        json.dump(result, output, indent=2, allow_nan=False)


if __name__ == '__main__':
    main()
