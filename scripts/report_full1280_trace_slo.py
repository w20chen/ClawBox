"""Score Paper12 final answers against three times each original trace's elapsed time."""
from __future__ import annotations

import argparse
import hashlib
import json
import math
from pathlib import Path


def references(bundle: Path) -> dict:
    """Only read the original recording offline. A GPU-only trace omits tool time."""
    cases = json.loads((bundle / 'gpu-provenance.json').read_bytes())['cases']
    refs = {}
    for case in cases:
        cid = case['case_id']
        source = Path(case['source_path'])
        if cid in refs or not source.is_file():
            raise ValueError(f'check unique cases and original source paths in {bundle} for {cid}')
        digest = hashlib.sha256()
        summaries, identities = [], []
        with source.open('rb') as stream:
            for line in stream:
                digest.update(line)
                record = json.loads(line)
                if record.get('type') == 'trace_metadata':
                    identities.append(record.get('instance_id'))
                elif record.get('type') == 'summary':
                    summaries.append(record.get('elapsed_s'))
        if digest.hexdigest() != case['source_sha256'] or identities != [cid]:
            raise ValueError(f'wrong original trace for {cid}, check the bundle and source hashes')
        elapsed = summaries[0] if len(summaries) == 1 else None
        if type(elapsed) not in (int, float) or elapsed <= 0 or not math.isfinite(3 * elapsed):
            raise ValueError(f'expected one positive finite summary.elapsed_s in {source}')
        refs[cid] = dict(elapsed_s=elapsed, source_sha256=case['source_sha256'])
    return refs


def observations(stream, audit):
    """Use host receipt time even if event publication crosses the cutoff."""
    window = audit['window']
    origin, seconds = window['origin'], window['seconds']
    if not window['cutoff_reached'] or not seconds > 0:
        raise ValueError('use a finalized, positive-duration full1280_audit window')
    digest, rows = hashlib.sha256(), {}
    for line in stream:
        digest.update(line)
        if b'session_dispatched' not in line and b'final_response_observed' not in line:
            continue
        event = json.loads(line)
        kind = event['event']
        if kind not in ('session_dispatched', 'final_response_observed'):
            continue
        sid = event['session_id']
        if kind == 'session_dispatched':
            dispatch = int(event['wall_time_ns']) / 1e9 - origin
            if not 0 <= dispatch < seconds:
                continue
            position = sid.rsplit('-', 1)[-1]
            known = audit['startup'].get(position)
            if (sid in rows or not known or known['case'] != event['case_id']
                    or abs(known['dispatched'] - dispatch) > 1e-5):
                raise ValueError(f'dispatch mismatch for {sid}, check report and events')
            rows[sid] = dict(case=event['case_id'], arrival=event['scheduled_offset_seconds'])
        else:
            observed = event['observed_unix_s'] - origin
            if 0 <= observed <= seconds:
                if sid not in rows or 'answer' in rows[sid]:
                    raise ValueError(f'unmatched or duplicate final answer for {sid}')
                rows[sid]['answer'] = observed
    offered = {sid.rsplit('-', 1)[-1]: row for sid, row in rows.items()}
    if (not offered or len(rows) != window['offered'] or len(offered) != len(rows)
            or offered.keys() != audit['startup'].keys()):
        raise ValueError('dispatch counts differ, match the event file to its audit')
    return offered, digest.hexdigest()


def score(offered: dict, refs: dict, seconds: float) -> dict:
    """Per-position deadlines. Count early answers in goodput, even if not yet due."""
    rows = {}
    for position, item in sorted(offered.items()):
        case, arrival = item['case'], item['arrival']
        if case not in refs:
            raise ValueError(f'missing {case}, use the original GPU bundle for this workload')
        trace_s = refs[case]['elapsed_s']
        budget = 3 * trace_s
        answer = item.get('answer')
        if not 0 <= arrival < seconds or (answer is not None and not arrival <= answer <= seconds):
            raise ValueError(f'check planned arrival and observed reply for {position}')
        latency = None if answer is None else answer - arrival
        due = arrival + budget <= seconds
        if latency is None:
            status = 'overdue' if due else 'pending'
        else:
            status = 'on_time' if latency <= budget else 'late'
        rows[position] = dict(case=case, arrival_s=arrival, trace_s=trace_s, budget_s=budget,
                              deadline_s=arrival + budget, due=due, latency_s=latency, status=status)
    due = sum(r['due'] for r in rows.values())
    due_met = sum(r['due'] and r['status'] == 'on_time' for r in rows.values())
    on_time = sum(r['status'] == 'on_time' for r in rows.values())
    pending = sum(r['status'] == 'pending' for r in rows.values())
    return dict(window_s=seconds, offered=len(rows), on_time=on_time, goodput_per_min=on_time*60/seconds,
                due=due, due_met=due_met, due_fraction=due_met/due if due else None,
                late=sum(r['status'] == 'late' for r in rows.values()),
                overdue=sum(r['status'] == 'overdue' for r in rows.values()), pending=pending,
                rows=rows)


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument('reports', type=Path, nargs='+', help='finalized full1280_audit JSON files')
    cli.add_argument('--bundle', type=Path, required=True, help='trusted directory with gpu-provenance.json')
    cli.add_argument('--out', type=Path, required=True, help='new JSON file')
    args = cli.parse_args()
    if args.out.exists():
        cli.error('choose an unused --out path to preserve earlier results')
    refs = references(args.bundle)
    runs = []
    for report in args.reports:
        data = report.read_bytes()
        audit = json.loads(data)
        with Path(audit['events']).open('rb') as stream:
            observed, digest = observations(stream, audit)
        runs.append(dict(report=str(report), report_sha256=hashlib.sha256(data).hexdigest(),
                         events_sha256=digest, **score(observed, refs, audit['window']['seconds'])))
    with args.out.open('x', encoding='utf-8') as out:
        json.dump(dict(references=refs, runs=runs), out, indent=2, allow_nan=False)


if __name__ == '__main__':
    main()
