"""Audit a single Full 1280 arm from its event stream. Times are in seconds."""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import json
import math
from pathlib import Path

DIVERGENCES = {'harmful_replay_tool_divergence', 'replay_workload_unverified'}
LIFECYCLE = {'sandbox_created': 'create', 'sandbox_paused': 'checkpoint',
             'sandbox_restored': 'restore', 'sandbox_destroyed': 'destroy'}
SWAP_KINDS = ('checkpoint', 'restore')
PHASES = ('llm', 'tool', 'queue', 'vm')


def distribution(values):
    items = sorted(v for v in values if v is not None)
    if not items:
        return {'n': 0}
    return dict(n=len(items), mean=sum(items) / len(items), max=items[-1],
                **{f'p{p}': items[math.ceil(len(items)*p/100) - 1] for p in (50, 95, 99)})


def covered(intervals, start, end):
    cursor, total = start, 0.
    for left, right in sorted(intervals):
        if left >= end:
            break
        total += max(0., min(right, end) - max(cursor, left))
        cursor = max(cursor, right)
    return total


def extra_between(start, end, intervals):
    """Locate residual time between adjacent operations without attributing its cause."""
    spans = sorted((left, right, phase) for phase in ('llm', 'tool')
                   for left, right in intervals[phase] if start < right and left < end and left < right)
    excluded = intervals['queue'] + intervals['vm']
    result = Counter()
    cursor, previous = start, 'dispatch'
    for left, right, phase in [*spans, (end, end, 'final')]:
        if left > cursor:
            seconds = left - cursor - covered(excluded, cursor, left)
            if seconds > 0:
                result[previous + '_to_' + phase] += seconds
        if right > cursor:
            cursor, previous = right, phase
    return dict(result)


def breakdown(start, end, spans, queue):
    """Clip to dispatch through final response. Attribute each instant exactly once."""
    if end <= start:
        raise ValueError('final response must follow dispatch')
    intervals = defaultdict(list)
    intervals['queue'].extend((left, right) for left, right in queue)
    for span in spans:
        name = span['name']
        if name in ('model.wait', 'tool.operation'):
            phase = 'llm' if name == 'model.wait' else 'tool'
        elif name.startswith('sandbox.') and (
            span.get('operation') in LIFECYCLE.values()
            or name in ('sandbox.tool.create', 'sandbox.runtime.create',
                        'sandbox.tool.destroy', 'sandbox.runtime.destroy')
        ):
            phase = 'vm'
        else:
            continue
        intervals[phase].append((span['start_unix_s'], span['end_unix_s']))
    result = {'e2e': end-start, 'tool_operations': len(intervals['tool'])}
    union, previous = [], 0.
    for phase in PHASES:
        union.extend(intervals[phase])
        current = covered(union, start, end)
        result[phase] = current-previous
        previous = current
    result['extra'] = max(0., end-start-previous)
    result['extra_between'] = extra_between(start, end, intervals)
    return result


def cohort(rows):
    rows = list(rows)
    if not rows:
        return {'n': 0}
    means = {key: sum(row[key] for row in rows)/len(rows)
             for key in ('e2e', *PHASES, 'extra')}
    other = means['e2e'] - means['queue']
    gaps = Counter()
    if all('extra_between' in row for row in rows):
        for row in rows:
            gaps.update(row['extra_between'])
    return dict(n=len(rows), mean_seconds=means, extra_share=means['extra']/means['e2e'],
                extra_share_excluding_queue=means['extra']/other if other > 0 else None,
                mean_extra_between={k: v/len(rows) for k, v in gaps.items()},
                extra_share_by_task=distribution(r['extra']/r['e2e'] for r in rows),
                e2e=distribution(r['e2e'] for r in rows),
                tool_operations=sum(r['tool_operations'] for r in rows))


def tool_evidence(root: Path, report):
    """Cross-check completed timelines with the matching native validation receipts."""
    root = root.resolve(strict=True)
    counts, matched, strict = Counter(), [], []
    failed = set(report['request_failure_sessions'])
    for position, row in report['rows'].items():
        sid = row['session']
        receipt = (root / sid / 'validation.json').resolve()
        if receipt.parent.parent != root or receipt.parent.name != sid:
            raise ValueError('invalid native artifact session path')
        if not receipt.is_file():
            counts['missing'] += 1
            continue
        v = json.loads(receipt.read_text(encoding='utf-8'))
        n = row['tool_operations']
        ids = v.get('expected_execution_ids')
        loss = v.get('telemetry_loss_total')
        if not (n > 0 and v.get('valid') is True and v.get('exact_id_join_rate') == 1.
                and v.get('duplicate_tool_execution_count') == v.get('wrong_session_routing') == 0
                and n == v.get('policy_execution_count') == v.get('runtime_envelope_execution_count')
                and isinstance(ids, list) and all(isinstance(i, str) and i for i in ids)
                and len(set(ids)) == len(ids) == n
                and type(loss) is int and loss >= 0):
            counts['unmatched'] += 1
            continue
        counts['matched_sessions'] += 1
        counts['matched_operations'] += n
        counts['loss_counter_total'] += loss
        counts['sessions_reporting_loss'] += int(loss > 0)
        if row['flagged'] or sid in failed or v.get('preflight_rejected_execution_count') != 0:
            continue
        matched.append(position)
        if (not loss and v.get('runtime_trace_recovered_execution_count') == 0
                and v.get('backend_maintenance_cgroup_fallback_execution_count') == 0
                and type(v.get('runtime_trace_execution_count')) is int
                and type(v.get('runtime_trace_exempt_execution_count')) is int
                and 0 <= v['runtime_trace_execution_count'] == v.get('runtime_trace_expected_execution_count')
                and v['runtime_trace_exempt_execution_count'] >= 0
                and v['runtime_trace_execution_count'] + v['runtime_trace_exempt_execution_count'] == n):
            strict.append(position)
    def group(positions):
        return dict(positions=positions, **cohort(report['rows'][p] for p in positions))
    return dict(counts=dict(counts), matched_unflagged=group(matched),
                without_reported_loss_or_recovery=group(strict))


def window(path, seconds):
    opened = closed = last = None
    with path.open('rb') as stream:
        for line in stream:
            last = line
            if b'measurement_window_' not in line:
                continue
            event = json.loads(line)
            if event['event'] == 'measurement_window_open':
                if opened is not None:
                    raise ValueError('expected a single arm and attempt')
                opened = event
            if event['event'] == 'measurement_window_closed':
                closed = event
    if opened is None:
        raise ValueError('missing measurement window')
    duration = seconds if seconds is not None else opened['measurement_window_seconds']
    if not math.isfinite(duration) or duration <= 0:
        raise ValueError('a closed window and positive finite duration are required')
    if closed is None:
        # Historical operator aborts lack a close event. Only audit an explicit
        # prefix covered by the stream and never treat it as a finished run.
        if seconds is None or int(json.loads(last)['wall_time_ns'])/1e9 < opened['origin_unix_s']+seconds:
            raise ValueError('missing closed window or insufficient evidence for requested prefix')
        closed = dict(actual_observed_seconds=seconds, reason='missing_close', cutoff_reached=None)
    observed = min(closed['actual_observed_seconds'], duration)
    if observed <= 0:
        raise ValueError('empty measurement window')
    return dict(origin=opened['origin_unix_s'], seconds=observed, requested=duration,
                close_reason=closed['reason'], cutoff_reached=closed['cutoff_reached'],
                offered=sum(s['scheduled_offset_seconds'] <= observed for s in opened['offered_schedule']))


def inflight(starts, ends, origin, cutoff):
    # An Agent counts from runnable through its final response or explicit failure,
    # including all intermediate checkpointed periods.
    changes = Counter(starts.values())
    changes.subtract(ends[sid] for sid in starts if sid in ends)
    series, active, peak, area, last = [], 0, 0, 0., origin
    for t, delta in sorted(changes.items()):
        area += active*(t-last)
        active += delta
        peak = max(peak, active)
        series.append((t-origin, active))
        last = t
    area += active*(cutoff-last)
    return dict(peak=peak, at_cutoff=active, mean=area/(cutoff-origin), series=series)


def early_residency(ready, response, terminal, origin, cutoff):
    """Count ready VM pairs awaiting model responses, coalescing requests per session."""
    starts, ends, latest = {}, {}, {}
    for key, t in sorted(ready.items(), key=lambda item: item[1]):
        sid = key[0]
        t = max(t, origin)
        end = min(response.get(key, math.inf), terminal.get(sid, math.inf))
        if t >= min(end, cutoff):
            continue
        previous = latest.get(sid)
        if previous is not None and t <= ends[previous]:
            ends[previous] = max(ends[previous], end)
        else:
            latest[sid] = key
            starts[key], ends[key] = t, end
    return inflight(starts, {k: t for k, t in ends.items() if t <= cutoff}, origin, cutoff)


def _finite_time(value):
    return type(value) in (int, float) and math.isfinite(value)


def swap_latency_gate(operations, anomalies, bounds):
    """Check individual lifecycle durations on all operations and the same-generation subset."""
    limit = 1.0

    def measure(values):
        stats = distribution(values)
        return dict(stats, passed=stats.get('p50', math.inf) < limit)

    # Successful saves near cutoff need not have a restore yet. Keep their cost
    # in the all-operation check, even when all matched generations are fast.
    complete, indexed, concurrency = {}, {}, {}
    for kind in SWAP_KINDS:
        items = [item for item in operations[kind] if item['timed']]
        complete[kind] = measure(item['service'] for item in items)
        indexed[kind] = {}
        changes = []
        for item in items:
            changes.extend(((item['start'], 1), (item['end'], -1)))
            key = item['session'], item['role'], item['generation']
            if None in key or not item['session'] or not item['role']:
                anomalies['missing_identity.'+kind] += 1
            elif key in indexed[kind]:
                anomalies['duplicate_identity.'+kind] += 1
                indexed[kind][key] = None
            else:
                indexed[kind][key] = item['service']
        active = peak = 0
        for _, delta in sorted(changes):  # end precedes start at a shared boundary
            active += delta
            peak = max(peak, active)
        duration = sum(item['end']-item['start'] for item in items)
        concurrency[kind] = dict(mean=duration/bounds['seconds'], peak=peak)

    shared = [key for key, value in indexed['checkpoint'].items()
              if value is not None and indexed['restore'].get(key) is not None]
    paired = {k: measure(indexed[k][key] for key in shared) for k in SWAP_KINDS}
    missing = {key: n for key, n in anomalies.items() if key.endswith(SWAP_KINDS)
               and key.startswith(('missing_timing.', 'missing_identity.', 'duplicate_identity.'))}
    window_complete = (bounds['seconds'] >= bounds.get('requested', bounds['seconds'])
                       and bounds.get('close_reason') != 'missing_close')
    passed = window_complete and not missing and all(
        group[k]['passed'] for group in (complete, paired) for k in SWAP_KINDS)
    return dict(limit_seconds=limit, passed=passed, window_complete=window_complete,
                all=complete, paired=paired, concurrency=concurrency, evidence_errors=missing,
                unmatched={k: complete[k]['n']-len(shared) for k in SWAP_KINDS})


def swap_summary(operations, model):
    overlap, stages, tiers = {}, defaultdict(list), defaultdict(list)
    for kind in SWAP_KINDS:
        total = hidden = 0.
        for item in operations[kind]:
            begin, end = item['start'], item['end']
            total += end-begin
            hidden += covered(model[item['session']], begin, end)
            tiers[kind+'.'+(item['role'] or 'unknown')+'.'+item['tier']].append(item['service'])
            for key, value in item['stages'].items():
                if isinstance(value, (float, int)):
                    stages[kind+'.'+key].append(value)
        overlap[kind] = dict(operation_s=total, overlapped_s=hidden,
                             share=hidden/total if total else None)
    keys = ('session', 'role', 'generation')
    restores = {}
    for item in operations['restore']:
        key = tuple(item[k] for k in keys)
        if key in restores and None not in key:
            raise ValueError('duplicate restore generation')
        restores[key] = item if key not in restores else None
    released, matched, pairs = [], [], []
    for ck in operations['checkpoint']:
        r = restores.pop(tuple(ck[k] for k in keys), None)
        victim = ck['victim']
        drop = victim.get('local_anon_drop_bytes')
        populated = victim.get('after', {}).get('populated')
        before = victim.get('before', {}).get('anon_bytes')
        after = victim.get('after', {}).get('anon_bytes')
        # The lifecycle publishes local drop only for the same, emptied cgroup.
        total_drop = before-after if None not in (drop, before, after) else None
        if drop is not None:
            released.append(drop/2**20)
        idle = None if r is None else r['start'] - ck['end']
        if idle is not None:
            if idle < 0:
                raise ValueError('restore before checkpoint completion')
            matched.append(idle)
        pairs.append(dict(session=ck['session'], role=ck['role'], tier=ck['tier'],
                          generation=ck['generation'], after_populated=populated,
                          checkpoint_s=ck['service'], local_anon_drop_bytes=drop, anon_drop_bytes=total_drop,
                          restore_s=r['service'] if r else None, released_s=idle))
    return dict(
        service={k: distribution(v['service'] for v in values) for k, values in operations.items()},
        by_role_tier={k: distribution(v) for k, v in tiers.items()},
        stages={k: distribution(v) for k, v in stages.items()}, overlap=overlap,
        victim_empty=sum(p['after_populated'] == 0 for p in pairs),
        local_anon_drop_mib=distribution(released), matched_release_s=distribution(matched),
        matched_local_gib_seconds=sum(max(0, p['local_anon_drop_bytes'])*p['released_s']/2**30
                                     for p in pairs if p['released_s'] is not None
                                     and p['local_anon_drop_bytes'] is not None),
        shorter_than_second=sum(t < 1. for t in matched),
        longer_than_roundtrip=sum(p['released_s'] > p['checkpoint_s']+p['restore_s']
                                  for p in pairs if p['released_s'] is not None),
        unmatched_at_cutoff=len(pairs)-len(matched), pairs=pairs)


def _sample_integrals(samples, fields, start, end):
    """Trapezoids between samples, nearest observation on the two window edges."""
    samples.sort(key=lambda s: s[0])
    times = [t for t, _ in samples]
    gaps = [b-a for a, b in zip([start, *times], [*times, end])]
    result = dict(samples=len(times), max_gap_s=max(gaps), leading_s=gaps[0], trailing_s=gaps[-1])
    weights = [(a+b)/2 for a, b in zip(gaps, gaps[1:])]
    if weights:
        weights[0] += gaps[0]/2
        weights[-1] += gaps[-1]/2
    covered_interval = len(times) >= 2 and times[0] < times[-1]
    for field in fields:
        values = [v.get(field) for _, v in samples]
        result[field.removesuffix('_bytes')+'_gib_s'] = (
            math.fsum(v*w for v, w in zip(values, weights))/2**30
            if covered_interval and None not in values else None)
    return result


def memory_balance(pairs, warm, store, start, end):
    """Match observed anonymous release against the window's sampled snapshot footprint."""
    w = _sample_integrals(warm, ('warm_growth_bytes', 'warm_committed_bytes'), start, end)
    s = _sample_integrals(store, ('local_allocated_bytes', 'shared_allocated_bytes',
                                  'ssd_cached_bytes', 'workspace_reserved_bytes'), start, end)
    # The shared store is on the WARM mount. Its pinned subset, pool reservations
    # and the VMs' borrowed live pages must not be added to the mount growth.
    costs = (w['warm_growth_gib_s'], s['local_allocated_gib_s'], s['ssd_cached_gib_s'])
    backing = sum(costs) if None not in costs else None
    workspace = s['workspace_reserved_gib_s']
    matched = [p for p in pairs if p['released_s'] is not None]
    result = dict(warm=w, store=s, backing_gib_s=backing, matched=len(matched),
                  unmatched=len(pairs)-len(matched))
    for scope in ('local_anon', 'anon'):
        key = scope+'_drop_bytes'
        missing = sum(p[key] is None for p in matched)
        gross = None if missing else math.fsum(p[key]*p['released_s'] for p in matched)/2**30
        net = gross-backing if None not in (gross, backing) else None
        result[scope] = dict(missing=missing, gross_gib_s=gross, after_backing_gib_s=net,
                             after_reservation_gib_s=net-workspace if None not in (net, workspace) else None)
    return result


def storage_summary(events):
    """Measure work observed inside the window, including failed and skipped work."""
    commits = events['snapshot_object_committed']
    encoded = [r for r in commits if r['encoding'] == 'zstd']
    data = sum(r['data_bytes'] for r in encoded)
    stored = sum(r['stored_bytes'] for r in encoded)
    ready = events['snapshot_lineage_encode_ready']
    cancelled = events['snapshot_lineage_encode_cancelled']
    moves = events['snapshot_object_tier_changed']
    aborted = events['snapshot_object_move_aborted']
    waits = events['snapshot_lineage_encode_wait']
    plans = events['snapshot_hot_prefetch_planned']
    observations = events['snapshot_hot_prefetch_observed']
    sampled = sum(r['sampled_planned_pages'] for r in observations)
    used = sum(r['used_prefetched_pages'] for r in observations)
    samples = events['restore_fault_sample']
    faults = {}
    for role in sorted({r['role'] for r in samples}):
        group = [r for r in samples if r['role'] == role]
        faults[role] = dict(
            samples=len(group), with_layers=sum(r['attached_layers'] > 0 for r in group),
            with_prefetch=sum(r['prefetch_ranges'] > 0 for r in group),
            with_packed_layers=sum(r.get('packed_layers', 0) > 0 for r in group),
            demand_decode_s=distribution(r['demand_decode_s'] for r in group if 'demand_decode_s' in r),
            prefetch_decode_s=distribution(r['prefetch_decode_s'] for r in group if 'prefetch_decode_s' in r),
            **{key: distribution(r[key] for r in group) for key in (
                'demand_faults', 'demand_service_s', 'demand_read_bytes',
                'prefetch_ranges', 'prefetch_service_s', 'prefetch_read_bytes')})
    return dict(
        skipped=dict(Counter(r['reason'] for r in events['snapshot_lineage_encode_skipped'])),
        submitted=len(events['snapshot_lineage_encode_submitted']),
        failed=len(events['snapshot_lineage_encode_failed']),
        cancelled=len(cancelled),
        cancelled_by_reason=dict(Counter(r.get('reason', 'unspecified') for r in cancelled)),
        cancelled_cpu_seconds=distribution(r['cpu_seconds'] for r in cancelled if 'cpu_seconds' in r),
        ready_seconds=distribution(r['service_seconds'] for r in ready),
        wait_seconds={why: distribution(r['wait_seconds'] for r in waits if r['reason'] == why)
                      for why in sorted({r['reason'] for r in waits})},
        objects=dict(Counter(f"{r['tier']}.{r['encoding']}" for r in commits)),
        encode_cpu_seconds=sum(r['encode_cpu_seconds'] for r in commits),
        zstd=dict(objects=len(encoded), data_bytes=data, stored_bytes=stored,
                  stored_to_increment=stored/data if data else None),
        transitions=dict(Counter(f"{r['tier_from']}->{r['tier_to']}" for r in moves)),
        aborted_moves=dict(Counter(r['reason'] for r in aborted)),
        movement={kind: dict(samples=len(group),
                             measured=sum('moved_bytes' in r for r in group),
                             bytes=sum(r.get('moved_bytes', 0) for r in group),
                             cpu_seconds=sum(r.get('cpu_seconds', 0.) for r in group),
                             elapsed_seconds=sum(r.get('seconds', 0.) for r in group))
                  for kind, group in [('published', moves), ('aborted', aborted)]},
        prefetch_planned_bytes=distribution(r['planned_bytes'] for r in plans),
        prefetch_planned_read_bytes=distribution(r['planned_read_bytes'] for r in plans
                                                 if 'planned_read_bytes' in r),
        prefetch_sampled=dict(observations=len(observations), sampled=sampled, used=used,
                              unused=sampled-used, hit_rate=used/sampled if sampled else None),
        prefetch_planning_seconds=distribution(r['planning_s'] for r in plans),
        restore_faults=faults)


def native_summary(events, bounds):
    """Keep native attempts started in the window, even if they finish in teardown."""
    start = bounds['origin']
    end = start + bounds['seconds']
    phases = defaultdict(list)
    requests = defaultdict(dict)
    for event in events:
        phase = event['phase']
        if not (phase.startswith(('cubelet.', 'vm.')) or phase in (
                'memory.lineage_publish', 'memory.lineage_inherit', 'memory.send_total',
                'memory.sync_all', 'memory.drop_cache', 'memory.restore_lineage_load',
                'memory.restore_anon_map', 'memory.restore_lineage_mmap')):
            continue
        t = event['started_unix_s']
        elapsed = event['duration_seconds']
        if not math.isfinite(t) or not math.isfinite(elapsed) or elapsed < 0:
            raise ValueError('invalid native timing')
        if not start <= t < end:
            continue
        phases[phase].append((elapsed, event['status'], t + elapsed > end))
        if phase in ('cubelet.prepare', 'cubelet.total'):
            key = event.get('request_id')
            if not key or phase in requests[key]:
                raise ValueError('missing or duplicate native checkpoint request ID for ' + phase)
            requests[key][phase] = event
    report = {}
    for phase, rows in sorted(phases.items()):
        report[phase] = dict(seconds=distribution(t for t, _, _ in rows),
                             statuses=dict(Counter(s for _, s, _ in rows)),
                             after_cutoff=sum(late for _, _, late in rows),
                             ok_in_window=distribution(t for t, s, late in rows if s == 'ok' and not late))
    exceptions = []
    for key, entry in sorted(requests.items()):
        total = entry.get('cubelet.total')
        first = entry.get('cubelet.prepare', total)
        duration = total['duration_seconds'] if total else None
        late = total['started_unix_s'] + duration > end if total else None
        if len(entry) < 2 or late or any(e['status'] != 'ok' for e in entry.values()):
            exceptions.append(dict(request_id=key, sandbox_id=first.get('sandbox_id'),
                                   snapshot_id=first.get('snapshot_id'),
                                   offset_seconds=first['started_unix_s'] - start,
                                   prepare_status=entry.get('cubelet.prepare', {}).get('status'),
                                   total_status=total['status'] if total else None,
                                   duration_seconds=duration, after_cutoff=late))
    return dict(phases=report, checkpoint_requests=len(requests), exceptions=exceptions,
                missing_total=sum('cubelet.total' not in r for r in requests.values()),
                missing_prepare=sum('cubelet.prepare' not in r for r in requests.values()))


def thunderagent_summary(path, start, end):
    """Router records are in cluster virtual seconds. A yield can involve several programs."""
    if not path.is_file():
        return None
    data = json.loads(path.read_text())
    transitions = Counter(kind for t, kind, _ in data['transitions'] if start <= t <= end)
    yields = forced = programs = 0
    for t, _, fields in data['log']:
        if start <= t <= end:
            values = dict(fields)
            forced += values.get('forced_resumes', 0)
            if 'cpu_yielded_programs' in values:
                yields += 1
                programs += values['cpu_yielded_programs']
    return dict(pauses=transitions['pause'], resumes=transitions['resume'],
                forced_resumes=forced, cpu_yield_decisions=yields, cpu_yielded_programs=programs,
                closed_wait_seconds=distribution(b-a for _, a, b in data['waits'] if start <= a <= b <= end),
                held_at_service_close=data['held_at_close'],
                engine_lifetime_counts=data['engine_lifetime_counts'])


def runtime_signal_summary(path, turns, config, start, end):
    """Check receipt and remaining delay independently of engine acceptance."""
    if not path.is_file():
        return None
    ready, forecasts = defaultdict(list), defaultdict(list)
    with path.open('rb') as stream:
        for line in stream:
            signal = json.loads(line)
            if not start <= signal['received_at'] <= end:
                continue
            if signal['event'] in ('runtime.restore_eta', 'runtime.ready'):
                key = signal['program_id'], signal['turn_id']
                (ready if signal['event'] == 'runtime.ready' else forecasts)[key].append(signal)
    counts, delivery, exposed = Counter(), [], []
    for key, entries in forecasts.items():
        counts['received'] += len(entries)
        if len(entries) != 1 or len(ready[key]) > 1:
            counts['ambiguous'] += len(entries)
            continue
        event = entries[0]
        observed, received = event['observed_at'], event['received_at']
        delivery.append(received-observed)
        turn = turns.get(key)
        if not turn or turn.get('finish') is None or turn['finish'] > end:
            counts['no_finished_turn'] += 1
            continue
        finish = turn['finish']
        phase = ('before_finish' if received < finish else
                 'with_tools' if turn['scheduler']['tool_names'] else 'no_tools')
        counts[phase] += 1
        due = observed + event['remaining_s']
        expires = observed + min(event['valid_for_s'], config['ready_grace_s'])
        if min(due-config['pause_horizon_s'], expires) > received:
            counts[phase+'_far_at_receipt'] += 1
        if not ready[key] or ready[key][0]['observed_at'] < observed:
            counts['missing_or_earlier_ready'] += 1
            continue
        exposed.append(max(0., ready[key][0]['observed_at'] - finish))
    return dict(counts=dict(counts), delivery_seconds=distribution(delivery),
                finish_to_ready_seconds=distribution(exposed),
                ready_without_forecast=sum(len(v) for k, v in ready.items() if k not in forecasts))


def gpu_summary(root: Path, bounds):
    """Read joined, real-time simulator output for the same wall-clock window."""
    clusters = sorted(root.glob('clusters/*/output'))
    if len(clusters) != 2:
        raise ValueError('expected two Full 1280 clusters')
    start, end = bounds['origin'], bounds['origin'] + bounds['seconds']
    settings, queued, ttft, delays = [], [], [], []
    submitted = completed = output = prompts = cached = local = preemptions = 0
    for path in clusters:
        config = json.loads((path/'config.json').read_text())
        validity = json.loads((path/'validity.json').read_text())
        clock = validity['clock']
        if clock['k'] != 1 or clock.get('warmup_k') is not None:
            raise ValueError('expected unscaled clock with no warmup')
        offset = clock['wall_epoch0'] - clock['v0']
        if len(config['layout']) != 6:
            raise ValueError('expected six engines per cluster')
        cluster = dict(cluster=path.parent.name, engines=len(config['layout']),
                       policy=config['collaboration_policy'],
                       lifetime_counts=validity.get('collaboration', {}).get('counts'),
                       thunderagent=thunderagent_summary(path/'thunderagent.json', start-offset, end-offset))
        settings.append(cluster)
        turns = {}
        for row in json.loads((path/'realized.json').read_text()):
            sent = row['t_send']
            if not start <= offset + sent <= end:
                continue
            if cluster['policy'] == 'cpu-kv' and 'scheduler' in row:
                identity = row['scheduler']
                key = identity['program_id'], identity['turn_id']
                if key in turns:
                    raise ValueError('duplicate realized GPU program and turn')
                turns[key] = row
            submitted += 1
            if row.get('finish') is None or offset + row['finish'] > end:
                continue
            kv = row['kv']
            completed += 1
            queued.append(kv['first_scheduled'] - sent)
            ttft.append(row['first_token'] - sent)
            delays.append(kv['preempt_wait_s'])
            preemptions += kv['preemptions']
            prompts += kv['prompt_tokens']
            cached += kv['cached_tokens']
            local += kv['local_tokens']
            output += row['output_tokens']
        if cluster['policy'] == 'cpu-kv' and (path/'scheduler-signals.jsonl').is_file():
            cluster['runtime_signals'] = runtime_signal_summary(
                path/'scheduler-signals.jsonl', turns, config['collaboration']['cpu_kv'],
                start-offset, end-offset)
    if settings[0]['policy'] != settings[1]['policy']:
        raise ValueError('inconsistent collaboration policies')
    return dict(clusters=settings, submitted=submitted, completed=completed,
                incomplete=submitted-completed, scheduling_wait=distribution(queued),
                time_to_first_token=distribution(ttft), preemptions=preemptions,
                preempt_wait=distribution(delays), prompt_tokens=prompts, cached_tokens=cached,
                local_tokens=local, cached_share=cached/prompts if prompts else None,
                local_share=local/prompts if prompts else None, output_tokens=output)


def runtime_queue_summary(streams):
    """Price only the reservation wait between forecast and relay readiness.

    Runtime restores are serialized per session by the model wait lock. The
    restore event lacks a request ID. Reject overlapping attempts instead of
    giving one wait to multiple forecasts.
    """
    counts = Counter()
    samples = defaultdict(list)
    for stream in streams.values():
        outstanding = Counter()
        current = None
        waits = []
        for e in stream:
            name = e['event']
            rid = e.get('request_id')
            if name == 'runtime_restore_forecast':
                counts['forecasts'] += 1
                current = e if not outstanding and rid is not None else None
                outstanding[rid] += 1
                waits = []
            elif name == 'sandbox_restored':
                counts['restores'] += 1
                if current is not None:
                    waits.append(e)
            else:
                counts['relays'] += 1
                if outstanding[rid]:
                    outstanding[rid] -= 1
                    if not outstanding[rid]:
                        del outstanding[rid]
                f, current = current, None
                if f is None or rid != f['request_id'] or len(waits) != 1:
                    continue
                restore = waits[0]
                predicted = f.get('seconds', {}).get('queue')
                stamps = [int(x['monotonic_time_ns']) for x in (f, restore, e)]
                if predicted is None or not stamps[0] < stamps[1] < stamps[2]:
                    continue
                kind = {True: 'prewarm', False: 'demand', None: 'unspecified'}[f.get('speculative')]
                samples[kind].append((predicted, restore['materialization_reservation_wait_seconds']))
                counts['matched'] += 1
    groups = {kind: dict(predicted=distribution(p for p, _ in values),
                         observed=distribution(o for _, o in values),
                         error=distribution(p-o for p, o in values),
                         absolute_error=distribution(abs(p-o) for p, o in values))
              for kind, values in samples.items()}
    return dict(matched=counts['matched'], by_admission=groups,
                unmatched={k: counts[k]-counts['matched'] for k in ('forecasts', 'restores', 'relays')})


def analyze(events, bounds):
    origin = bounds['origin']
    cutoff = origin + bounds['seconds']
    counts, workload = Counter(), Counter()
    excluded, valid, affected, request_failures = set(), set(), set(), set()
    at_pause, runtime_affected, reconnected = set(), set(), {}
    incomplete_queue, dropped_details = set(), Counter()
    dispatch, cases, ends, terminal, runnable, spans = {}, {}, {}, {}, {}, {}
    queues, timings, operations = defaultdict(list), defaultdict(list), defaultdict(list)
    forecast, requests, response, pair_ready, model = {}, {}, {}, {}, defaultdict(list)
    responses, errors, anomalies = {}, [], Counter()
    eta_samples = defaultdict(list)
    runtime_streams = defaultdict(list)
    storage_events = defaultdict(list)
    warm_samples, store_samples = [], []
    first_checkpoint = None
    post_window_failures = []
    agent_tools = 0
    for e in events:
        name, sid = e['event'], e.get('session_id')
        t = int(e['wall_time_ns'])/1e9
        key = (sid, e.get('request_id'))
        if t > cutoff and name in ('policy_executor_failed', 'memory_watermark_controller_failed',
                                   'snapshot_preparation_failed', 'snapshot_lineage_encode_failed'):
            post_window_failures.append(dict(event=name, seconds_after_window=t-cutoff))
        if name == 'session_timing':
            # Final timing is flushed after cleanup, possibly beyond the cutoff.
            spans[sid] = e['time_spans']
        if name == 'model_response_ready':
            mono = int(e['monotonic_time_ns'])/1e9
            response[key] = t+(e.get('response_received_monotonic_s', mono)-mono)
        if name == 'final_response_observed':
            if origin <= e['observed_unix_s'] <= cutoff:
                ends[sid] = e['observed_unix_s']
        if name in LIFECYCLE:
            lt = e.get('lifecycle_timing') or {}
            kind = LIFECYCLE[name]
            service = e.get('service_seconds', lt.get('service_seconds'))
            start, end = lt.get('started_unix_s'), lt.get('completed_unix_s')
            timed = start is not None and end is not None
            # Event emission can be delayed until both VMs finish. Keep the
            # existing fallback for diagnostics only, never for acceptance.
            if (not _finite_time(service) or any(not _finite_time(v) for v in (start, end) if v is not None)
                    or service < 0 or (timed and start > end)):
                if any(_finite_time(v) and origin <= v <= cutoff for v in (t, start, end)):
                    reason = 'failed.' if lt.get('status', 'ok') != 'ok' else 'missing_timing.'
                    anomalies[reason+kind] += 1
                continue
            start = start if start is not None else t-service
            end = end if end is not None else t
            if kind in SWAP_KINDS and not timed and origin <= t <= cutoff:
                anomalies['missing_timing.'+kind] += 1
            if start > end:
                continue
            if kind == 'checkpoint' and origin <= start <= cutoff:
                # Include service that ends after the window. The completion
                # event itself can be logged well after the first intervention.
                if first_checkpoint is None or start < first_checkpoint:
                    first_checkpoint = start
            if start < cutoff < end:
                anomalies['spans_cutoff.'+kind] += 1
            if start < origin < end:
                anomalies['spans_origin.'+kind] += 1
            if not origin <= start <= end <= cutoff:
                continue
            if lt.get('status', 'ok') != 'ok':
                anomalies['failed.'+kind] += 1
                continue
            if kind in SWAP_KINDS and timed and (
                    start == end or service == 0 or lt.get('service_seconds', service) != service
                    or lt.get('operation', kind) != kind):
                timed = False
                anomalies['missing_timing.'+kind] += 1
            operations[kind].append(dict(
                session=sid, role=e.get('role'), tier=e.get('snapshot_tier') or lt.get('tier_from') or 'unknown',
                generation=lt.get('snapshot_generation'), service=service, timed=timed,
                start=start, end=end, stages=lt.get('stage_seconds') or {}, victim=lt.get('victim_memory') or {}))
            if kind == 'checkpoint':
                # Response publication removes the live wait while a checkpoint
                # is still running. Use the frozen selection at claim time.
                live = e.get('request_ids') or ()
                claimed = (e.get('victim_selection') or {}).get('request_ids') or ()
                at_pause.update((sid, request) for request in live)
                for request in claimed or live:
                    affected.add((sid, request))
                    if e.get('role') == 'runtime':
                        runtime_affected.add((sid, request))
            if kind == 'restore':
                timings['restore_wait_total'].append(e.get('materialization_reservation_wait_seconds'))
                a = e.get('restore_admission') or {}
                if a.get('speculative') is False and 'granted_monotonic_s' in a:
                    demand = a.get('promoted_monotonic_s') or a['started_monotonic_s']
                    timings['restore_wait_after_demand'].append(max(0., a['granted_monotonic_s']-demand))
        if not origin <= t <= cutoff:
            continue
        counts[name] += 1
        if name == 'model_relay_reconnected':
            reconnected[key] = t
        if name == 'native_ssh_identity_ready' and e.get('execution_id') != 'startup-warmup':
            source = ('response' if e.get('on_response') else
                      'prewarm' if e.get('request_id') is not None else 'admission')
            timings['ssh_identity_' + source].append(e['service_seconds'])
        if name == 'response_tool_restore_ready':
            timings['response_tool_restore_ready'].append(e['elapsed_seconds'])
        if name in ('runtime_restore_forecast', 'model_relay_reconnected') or (
                name == 'sandbox_restored' and e.get('role') == 'runtime'):
            runtime_streams[sid].append(e)
        if name == 'memory_sample':
            used = e.get('warm_allocated_bytes')
            external = e.get('warm_external_allocated_bytes')
            growth = max(0, used-external) if None not in (used, external) else None
            warm_samples.append((t, dict(warm_growth_bytes=growth,
                                         warm_committed_bytes=e.get('warm_committed_bytes'))))
        elif name == 'snapshot_storage_usage':
            store_samples.append((t, e))
        if e.get('dropped_spans'):
            dropped_details[name] += e['dropped_spans']
            if not e.get('resource_queue_accounting_complete'):
                incomplete_queue.add(sid)
        if name == 'tool_completed' and e.get('execution_scope') == 'agent-tool':
            agent_tools += 1
        if name.startswith(('snapshot_lineage_encode_', 'snapshot_object_')) or name in (
                'snapshot_hot_prefetch_planned', 'snapshot_hot_prefetch_observed', 'restore_fault_sample'):
            storage_events[name].append(e)
        if 'resource_queue_intervals' in e:
            queues[sid].extend(e['resource_queue_intervals'])
        if name.endswith('_gate_acquired') and 'wait_seconds' in e:
            queues[sid].append((t-e['wait_seconds'], t))
        if name == 'native_ssh_warmup_finished':
            timings['ssh_warmup'].append(e['warmup_execution_seconds'])
            if 'submitted_monotonic_s' in e:
                offset = t-int(e['monotonic_time_ns'])/1e9
                queues[sid].append((offset+e['submitted_monotonic_s'], offset+e['worker_started_monotonic_s']))
        if name == 'session_dispatched':
            dispatch[sid], cases[sid] = t, e['case_id']
        elif name == 'agent_runnable':
            runnable[sid] = t
        elif name == 'session_complete':
            if e['valid']:
                valid.add(sid)
            else:
                anomalies['invalid_completion'] += 1
        elif name == 'session_failed':
            terminal[sid] = t
        elif name == 'runtime_tool_request_failed':
            request_failures.add(sid)
        elif name in DIVERGENCES:
            excluded.add(sid)
            for item in e['divergences']:
                evidence = item.get('workload_assessment') or {}
                workload[evidence.get('workload_reason') or item.get('workload_reason')
                         or item.get('reason') or name] += 1
        elif name == 'model_wait_started':
            requests[key] = e.get('request_started_at', t)
        elif name == 'snapshot_response_timing':
            responses[key] = e
        elif name == 'gpu_pair_prewarm_ready':
            pair_ready[key] = min(t, pair_ready.get(key, t))
        elif name == 'runtime_restore_forecast':
            forecast[key] = e
        elif name == 'model_relay_reconnected' and key in forecast:
            f = forecast.pop(key)
            actual = (int(e['monotonic_time_ns'])-int(f['monotonic_time_ns']))/1e9
            error = f['remaining_s']-actual
            errors.append(error)
            kind = {True: 'prewarm', False: 'demand', None: 'unspecified'}[f.get('speculative')]
            eta_samples[kind].append((f['remaining_s'], actual))
            timings['runtime_ready'].append(actual)
            timings['relay_command'].append(e['service_seconds'])
            timings['pid_check'].append(e.get('pid_check_seconds'))

    terminal.update(ends)
    for key, start in requests.items():
        sid = key[0]
        model[sid].append((start, min(response.get(key, cutoff), terminal.get(sid, cutoff))))
    rows = {}
    for sid in sorted(valid & dispatch.keys() & ends.keys() & spans.keys()):
        index = sid.rsplit('-', 1)[-1]
        if index in rows:
            raise ValueError('duplicate workload position')
        row = breakdown(dispatch[sid], ends[sid], spans[sid], queues[sid])
        row.update(session=sid, case=cases[sid], flagged=sid in excluded)
        rows[index] = row
    prewarm = [v for k, v in responses.items() if k in affected]
    runtime_responses = runtime_affected.intersection(responses)
    runtime_matched = runtime_responses.intersection(response, reconnected)
    ready = [v for v in prewarm if v.get('prewarm_ready_before_response')]
    timings['response_to_runtime_ready_affected'] = [
        v['response_to_runtime_ready_seconds'] for v in prewarm]
    timings['prewarm_ready_lead'] = [v['ready_lead_seconds'] for v in ready]
    timings['runtime_eta_error'] = errors
    timings['runtime_eta_absolute_error'] = [abs(v) for v in errors]
    uncertain = [p for p, row in rows.items() if row['session'] in incomplete_queue]
    swap = swap_summary(operations, model)
    swap['latency_gate'] = swap_latency_gate(operations, anomalies, bounds)
    swap['memory_balance'] = memory_balance(swap['pairs'], warm_samples, store_samples, origin, cutoff)
    startup = {}
    for sid, dispatched in dispatch.items():
        position = sid.rsplit('-', 1)[-1]
        if position in startup:
            raise ValueError('duplicate workload position')
        startup[position] = dict(case=cases[sid], dispatched=dispatched-origin,
                                 runnable=runnable[sid]-origin if sid in runnable else None)
    return dict(window=bounds, counts=dict(counts), anomalies=dict(anomalies),
                post_window_failures=post_window_failures, startup=startup,
                first_checkpoint_s=first_checkpoint-origin if first_checkpoint is not None else None,
                queue_evidence=dict(dropped_details=dict(dropped_details),
                                    affected_completed_positions=uncertain,
                                    without_reported_truncation=cohort(
                                        row for row in rows.values() if row['session'] not in incomplete_queue)),
                request_failure_sessions=sorted(request_failures),
                agent_tools=dict(completed=agent_tools, per_second=agent_tools/bounds['seconds']),
                flagged_workload_reasons=dict(workload), valid_missing_timing=sorted(
                    valid-{r['session'] for r in rows.values()}),
                completed=cohort(rows.values()),
                unflagged=cohort(r for r in rows.values() if not r['flagged']),
                inflight=inflight(runnable, terminal, origin, cutoff),
                early_residency=early_residency(pair_ready, response, terminal, origin, cutoff),
                timings={k: distribution(v) for k, v in timings.items()},
                runtime_queue_eta=runtime_queue_summary(runtime_streams),
                runtime_eta_by_admission={
                    kind: dict(predicted=distribution(p for p, _ in samples),
                               observed=distribution(o for _, o in samples),
                               absolute_error=distribution(abs(p-o) for p, o in samples))
                    for kind, samples in eta_samples.items()},
                affected_responses=len(prewarm),
                affected_from_claim_only=len((affected - at_pause).intersection(responses)),
                affected_missing_response_timing=len(affected.difference(responses)),
                affected_runtime_responses=len(runtime_responses),
                runtime_relay_matched=len(runtime_matched),
                runtime_relay_in_time=sum(reconnected[k] <= response[k] for k in runtime_matched),
                affected_prewarm_started=sum(bool(v.get('prewarm_started')) for v in prewarm),
                affected_ready_in_time=len(ready),
                runtime_eta_under_by_over_5s=sum(v < -5 for v in errors),
                runtime_eta_over_by_over_5s=sum(v > 5 for v in errors),
                swap=swap, storage=storage_summary(storage_events), rows=rows)


def before_first_checkpoint(reference, current):
    """Compare all arrivals before either arm starts a recorded checkpoint."""
    starts = [r['first_checkpoint_s'] for r in (reference, current) if r['first_checkpoint_s'] is not None]
    if not starts:
        return None
    stop = min(starts)
    if stop > min(r['window']['seconds'] for r in (reference, current)):
        raise ValueError('checkpoint is outside the common observation window')
    a, b = reference['startup'], current['startup']
    if any(a[i]['case'] != b[i]['case'] for i in a.keys() & b.keys()):
        raise ValueError('workload position maps to different cases')

    def counts(rows):
        return {key: sum(r[key] is not None and r[key] < stop for r in rows.values())
                for key in ('dispatched', 'runnable')}

    return dict(seconds=stop, reference=counts(a), current=counts(b))


def paired(reference, current):
    if abs(reference['window']['seconds']-current['window']['seconds']) > .001:
        raise ValueError('paired reports need equal observation windows')
    a, b = reference['rows'], current['rows']
    common = sorted(a.keys() & b.keys())
    if any(a[i]['case'] != b[i]['case'] for i in common):
        raise ValueError('workload position maps to different cases')
    ids = [i for i in common if not a[i]['flagged'] and not b[i]['flagged']]
    return dict(positions=ids, reference=cohort(a[i] for i in ids),
                current=cohort(b[i] for i in ids))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('events', type=Path, help='one arm JSONL, including final cleanup events')
    parser.add_argument('--seconds', type=float, help='limit observation to a common prefix')
    parser.add_argument('--gpu-root', type=Path, help='matching finalized gpu-service directory')
    parser.add_argument('--native-phases', type=Path, help='matching isolated native JSONL through cleanup')
    parser.add_argument('--tool-artifacts', type=Path, help='matching finalized tool-artifacts directory')
    parser.add_argument('--reference', type=Path, help='prior report on the same workload and window')
    parser.add_argument('--require-swap-p50', action='store_true',
                        help='After writing the report, require checkpoint and restore p50 each <1 s '
                             'on both complete and paired operations. Omit for resident arms.')
    parser.add_argument('--out', required=True, type=Path)
    args = parser.parse_args()
    bounds = window(args.events, args.seconds)
    with args.events.open('rb') as stream:
        report = analyze(map(json.loads, stream), bounds)
    report['events'] = str(args.events)
    if args.tool_artifacts:
        report['tool_evidence'] = tool_evidence(args.tool_artifacts, report)
    if args.gpu_root:
        report['gpu'] = gpu_summary(args.gpu_root, bounds)
    if args.native_phases:
        with args.native_phases.open('rb') as stream:
            report['native'] = native_summary(map(json.loads, stream), bounds)
    if args.reference:
        reference = json.loads(args.reference.read_text())
        report['paired_unflagged'] = paired(reference, report)
        report['before_first_checkpoint'] = before_first_checkpoint(reference, report)
    with args.out.open('x', encoding='utf-8') as stream:
        json.dump(report, stream, indent=2, allow_nan=False)
        stream.write('\n')
    print(json.dumps({k: report[k] for k in ('window', 'completed', 'unflagged', 'anomalies')}))
    if args.require_swap_p50 and not report['swap']['latency_gate']['passed']:
        parser.exit(1, f'Swap p50 requirement unmet. Inspect swap.latency_gate and anomalies in {args.out}.\n')


if __name__ == '__main__':
    main()
