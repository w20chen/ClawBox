"""Reading a run: per-call latencies, the per-run row of the throughput-interactivity frontier, and frontier readings.

A run directory holds calls.npz, tasks.npz and config.json (serving_sim.run). Every metric uses the calls sent in
the run's measurement window [w0, w1). A call without a first token or end counts as +inf latency.
"""
from __future__ import annotations

import json
import math
from pathlib import Path

import numpy as np
import pandas as pd


def _q(x, p: float) -> float:
    return float(np.quantile(x, p, method='inverted_cdf')) if len(x) else float('nan')


def calls(d: Path) -> pd.DataFrame:
    """A run's calls as the client sees them: a call ends when the client has its last token
    (t_send + client_latency_s); a call the client timed out ends when its session ended, with 0 tokens; TTFT
    includes the return of the first streamed token."""
    with np.load(d / 'calls.npz', allow_pickle=True) as z:
        c = pd.DataFrame({k: z[k] for k in z.files})
    lat = pd.to_numeric(c['client_latency_s'], errors='coerce')
    if 'aborted' in c and c['aborted'].astype(bool).any():
        with np.load(d / 'tasks.npz', allow_pickle=True) as z:
            end = pd.Series(z['terminal_s'].astype(float), index=z['run_instance_id'].astype(str))
        ab = c['aborted'].astype(bool)
        lat = lat.where(~ab, c['run_instance_id'].astype(str).map(end) - c['t_send'].astype(float))
        c['completion_tokens'] = c['completion_tokens'].where(~ab, 0)
    out = pd.DataFrame({
        'session': c['run_instance_id'].astype(str), 'turn': c['iteration'].astype(int),
        't_start': c['t_send'].astype(float), 't_end': c['t_send'].astype(float) + lat,
        'ttft_s': pd.to_numeric(c['first_token'], errors='coerce') - c['t_send'].astype(float),
        'out_tokens': c['completion_tokens'].astype(float), 'prompt_tokens': c['prompt_tokens'].astype(float),
        'cached_tokens': c['cached_prompt_tokens'].astype(float)})
    if 'reasoning_output_tokens' in c:
        from serving_sim.client.timing import return_delay
        config = json.loads((d / 'config.json').read_text())
        out['ttft_s'] += return_delay(config['params'], config['cfg'], c.prompt_tokens.astype(float), stream=True,
                                      terminal=(c.output_tokens == 1))
    return out


def run_row(d: Path, window: tuple[float, float], gpus: int = 8) -> dict:
    """One run's point: interactivity P90 (1 / the P90 of seconds per returned token, send to last token, queueing
    included), total tokens per GPU-second (prompt + output tokens of calls ending in the window), TTFT, the
    unfinished share, the first- and last-quarter TTFT medians (equal when the queue is steady) and the prefix hit
    rate."""
    w0, w1 = window
    c = calls(d)
    ended_all = c.t_end.notna() & (c.t_end >= w0) & (c.t_end < w1)
    total = float((c.prompt_tokens + c.out_tokens)[ended_all].sum())
    c = c[(c.t_start >= w0) & (c.t_start < w1)]
    done = c.t_end.notna() & (c.out_tokens > 0)
    ttft = c.ttft_s.where(done & c.ttft_s.notna(), np.inf).to_numpy()
    spt = ((c.t_end - c.t_start) / c.out_tokens).where(done, np.inf).to_numpy()
    t = c.t_start.to_numpy()
    q1, q4 = (_q(ttft[(t >= a) & (t < b)], .5) for a, b in ((w0, w0 + (w1 - w0) / 4), (w1 - (w1 - w0) / 4, w1)))
    return dict(calls=len(c), unfinished=float((~done).mean()), ttft_p50=_q(ttft, .5), ttft_p90=_q(ttft, .9),
                interactivity_p90=1 / _q(spt, .9), interactivity_p50=1 / _q(spt, .5),
                total_tok_s_per_gpu=total / (w1 - w0) / gpus, ttft_q1_p50=q1, ttft_q4_p50=q4,
                hit_rate=float(c.cached_tokens.sum() / c.prompt_tokens.sum()))


def steady(frame: pd.DataFrame) -> pd.Series:
    """A run is steady when at most 1% of its window's calls are unfinished and its last-quarter TTFT median is at
    most twice its first-quarter median plus 5 s."""
    return (frame.unfinished <= .01) & (frame.ttft_q4_p50 <= 2 * frame.ttft_q1_p50 + 5)


def frontier(frame: pd.DataFrame) -> pd.DataFrame:
    """Steady runs that no other steady run of the same arm beats on both interactivity and throughput."""
    frame = frame[steady(frame)]
    rows = []
    for _, r in frame.groupby('arm'):
        x, y = r.interactivity_p90.to_numpy(), r.total_tok_s_per_gpu.to_numpy()
        keep = [not any(x[j] >= x[i] and y[j] >= y[i] and (x[j] > x[i] or y[j] > y[i]) for j in range(len(r)))
                for i in range(len(r))]
        rows.append(r[keep])
    return pd.concat(rows) if rows else frame


def throughput_at(arm_frontier: pd.DataFrame, x: float) -> dict:
    """One arm's frontier throughput at interactivity x: linear between adjacent frontier points, no
    extrapolation; below the whole frontier its point of lowest interactivity above x; past its highest
    interactivity nothing (0, 'uncovered'). The endpoint rates give the reading's resolution."""
    f = arm_frontier.sort_values(['interactivity_p90', 'total_tok_s_per_gpu', 'rate'], ascending=[True, False, False])
    f = f.drop_duplicates('interactivity_p90')
    if f.empty or x > float(f.interactivity_p90.max()):
        return dict(throughput=0., kind='uncovered')
    xs = f.interactivity_p90.to_numpy()
    right = int(np.searchsorted(xs, x, side='left'))
    hi = f.iloc[right]
    if right == 0 or float(hi.interactivity_p90) == x:
        lo, y, kind = hi, float(hi.total_tok_s_per_gpu), 'point'
    else:
        lo = f.iloc[right - 1]
        w = (x - float(lo.interactivity_p90)) / (float(hi.interactivity_p90) - float(lo.interactivity_p90))
        y = float(lo.total_tok_s_per_gpu) + w * (float(hi.total_tok_s_per_gpu) - float(lo.total_tok_s_per_gpu))
        kind = 'interpolated'
    return dict(throughput=y, kind=kind, left_rate=float(lo.rate), right_rate=float(hi.rate),
                rate_span_log2=abs(math.log2(float(hi.rate) / float(lo.rate))))
