"""Native simulation interface."""
from bisect import bisect_left, bisect_right
from datetime import datetime

INPUTS = {"user_message", "tool_result"}
OUTPUTS = {"reasoning", "text", "tool_call"}
SELF_S = 0.5


def ts(s: str) -> float:
    return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()


def session_calls(rows: list[dict]) -> list[tuple[float, float, int, int, bool, str | None]]:
    """(send, finish, input tokens, output tokens, emitted a tool call, first tool name) per row, by round_index."""
    rows = sorted(rows, key=lambda r: r["round_index"])
    names = {t.get("tool_call_id"): t["tool_name"] for r in rows for t in r["tools"]}  # timing events carry ids only
    outs = sorted((ts(e["timestamp"]), e["event_type"] == "tool_call", e.get("tool_call_id"))
                  for r in rows for e in r["timing_events"] if e["event_type"] in OUTPUTS)
    ins = sorted(ts(e["timestamp"]) for r in rows for e in r["timing_events"] if e["event_type"] in INPUTS)
    out_t = [x for x, *_ in outs]
    us, firsts, selfc = [], [], []
    for r in rows:
        t = [ts(e["timestamp"]) for e in r["timing_events"]]
        rep = [ts(e["timestamp"]) for e in r["timing_events"] if e["event_type"] == "usage_report"]
        us.append(max(max(rep) if rep else max(t), us[-1] if us else float("-inf")))
        inp = [ts(e["timestamp"]) for e in r["timing_events"] if e["event_type"] in INPUTS]
        res = [ts(e["timestamp"]) for e in r["timing_events"] if e["event_type"] == "tool_result"]
        firsts.append(min(inp) if inp else None)
        selfc.append(bool(res) and us[-1] - max(res) <= SELF_S)
    bound = []
    for i, u in enumerate(us):
        if i + 1 == len(rows):
            b = float("inf")
        elif not selfc[i + 1] and firsts[i + 1] is not None:
            b = max(firsts[i + 1], u)
        else:
            b = u
        bound.append(max(b, bound[-1]) if bound else b)
    out, u_prev, f_prev = [], float("-inf"), None
    for r, u, b in zip(rows, us, bound):
        lo, hi = bisect_right(out_t, u_prev), bisect_right(out_t, b)       # outputs with B_{i-1} < time <= B_i
        fin = outs[hi - 1][0] if hi > lo else u
        first = outs[lo][0] if hi > lo else u
        k = bisect_left(ins, fin)                           # latest input strictly before finish (ties: next call)
        send = ins[k - 1] if k and (f_prev is None or ins[k - 1] >= f_prev) else (
            f_prev if f_prev is not None else first)
        call = next((i for x, is_call, i in outs[lo:hi] if is_call and x > send), False)    # the resumed call only
        out.append((send, fin, r["input_tokens_total"] or 0, r["output_tokens"] or 0, call is not False,
                    names.get(call) if call is not False else None))
        u_prev, f_prev = b, fin
    return out


def claude_session_calls(rows: list[dict]) -> tuple[list, str | None, list[dict]]:
    """Claude row-owned outputs and inputs before the FIRST output (2026-11-09 rule).

    Zero-usage rows remain placeholders, not calls. An approved whole-session timing
    exclusion returns its counter name; other malformed states fail rather than impute.
    """
    calls, observations = [], []
    previous = None
    names = {t.get('tool_call_id'): t['tool_name'] for r in rows for t in r['tools']}
    for r in rows:
        if r['input_tokens_total'] == r['output_tokens'] == 0:
            calls.append(None); observations.append(None)
            continue
        outputs = [ts(e['timestamp']) for e in r['timing_events'] if e['event_type'] in OUTPUTS]
        if not outputs:
            raise ValueError(f"{r['session_id']} round {r['round_index']}: Claude call has no output event")
        first, finish = min(outputs), max(outputs)
        if previous is not None and previous > first:
            return [], 'interleaved_output_sessions', []
        inputs = [ts(e['timestamp']) for e in r['timing_events']
                  if e['event_type'] in INPUTS and ts(e['timestamp']) <= first]
        own = max(inputs) if inputs else None
        if previous is None and own is None:
            return [], 'missing_first_input_sessions', []
        send = previous if own is None else own if previous is None else max(own, previous)
        assert send <= first <= finish and (previous is None or send >= previous)
        tool = next((e.get('tool_call_id') for e in r['timing_events'] if e['event_type'] == 'tool_call'), None)
        calls.append((send,finish,r['input_tokens_total'],r['output_tokens'],tool is not None,names.get(tool)))
        observations.append(dict(first_output=first,send_clamp_s=(send-own) if own is not None else float('nan'),
                                 send_input_missing=own is None))
        previous = finish
    return calls, None, observations
