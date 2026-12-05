"""Public TraceLab coding workload: seeded ordinary token ids, exact lengths and shared-prefix boundaries.

Codex by default, or Claude with its approved row-owned timing; exclude whole sessions above 262144 tokens.
Claude also excludes zero-input/positive-output, positive-input/zero-output, and invalid-timing sessions.
Unknown Claude reasoning is stored as -1 and decoded as None. Zero-usage rows contribute no calls,
reasoning counts are capped at output length, and empty sessions produce no arrival pieces.
Gaps over 3600 seconds create isolated arrival pieces with 16-token replacement markers.
The source uses overlapping segment slices in a separate read-only uint32 token array.
`derive` writes a versioned source (v3) adding cross-session shared prefixes.
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import gzip
import hashlib
import json
from pathlib import Path

import numpy as np


ARRIVAL_SEED = 0
SESSION_HORIZON_S = 12600.0
WINDOW = (2700.0, 5400.0)
from serving_sim.workload.tracelab_calls import session_calls, claude_session_calls

MODEL = "Qwen/Qwen3.6-27B"
MAX_CONTEXT = 262_144
VOCAB = 248_320
ORDINARY_VOCAB = 248_044
TOKENIZER_CONFIG = "https://huggingface.co/Qwen/Qwen3.6-27B-FP8/raw/e89b16ebf1988b3d6befa7de50abc2d76f26eb09/tokenizer_config.json"
PIECE_GAP_S = 3600.0
MARKER_TOKENS = 16
SOURCE = "tracelab-codex-v2.npz"
TOKEN_SOURCE = "tracelab-codex-v2_tokens.npy"


def source_files(provider: str = "codex") -> tuple[str, str]:
    """Separate immutable provider sources; legacy Codex names stay unchanged."""
    if provider == 'codex':
        return SOURCE, TOKEN_SOURCE
    if provider == 'claude':
        return 'tracelab-claude.npz', 'tracelab-claude_tokens.npy'
    raise ValueError(f'unsupported provider {provider!r}')


def reasoning_tokens(value: int) -> int | None:
    """Decode the source's explicit unknown sentinel, preserving known counts."""
    return None if value == -1 else int(value)


def reconstruct(sessions: dict[str, list[dict]], excluded: Counter | None = None,
                provider: str = "codex") -> tuple[dict, dict]:
    """Call/segment/piece arrays before token allocation; session_calls sees even the dropped zero-usage rows."""
    counts = Counter(excluded or {})
    if provider not in ("codex", "claude"):
        raise ValueError(f"unsupported provider {provider!r}")
    cols = defaultdict(list)
    segment_length, segment_keep, segment_parent, segment_session = [], [], [], []
    piece_off, piece_name = [0], []
    kept_sessions = 0
    for sid in sorted(sessions):
        rows = sorted(sessions[sid], key=lambda r: r["round_index"])
        if any(r["input_tokens_total"] + r["output_tokens"] > MAX_CONTEXT for r in rows):
            counts["over_cap_sessions"] += 1
            counts["over_cap_rows"] += len(rows)
            continue
        zero_output = sum(r["input_tokens_total"] > 0 and r["output_tokens"] == 0 for r in rows)
        if provider == "claude" and zero_output:
            counts["zero_output_sessions"] += 1
            counts["zero_output_session_rows"] += len(rows)
            counts["zero_output_calls"] += zero_output
            continue
        zero_input = sum(r["input_tokens_total"] == 0 and r["output_tokens"] > 0 for r in rows)
        if provider == "claude" and zero_input:
            counts["zero_input_sessions"] += 1
            counts["zero_input_session_rows"] += len(rows)
            counts["zero_input_calls"] += zero_input
            continue
        timing = None
        if provider == 'claude':
            calls, reason, timing = claude_session_calls(rows)
            if reason:
                counts[reason] += 1
                counts[reason.removesuffix('_sessions')+'_rows'] += len(rows)
                continue
        else:
            calls = session_calls(rows)
        keep = []
        for i, r in enumerate(rows):
            p, o, h, reasoning = (r[k] for k in ("input_tokens_total", "output_tokens", "prefix_tokens",
                                                "reasoning_output_tokens"))
            if reasoning is None and provider != "claude":
                raise ValueError(f"{sid} round {r['round_index']}: unknown reasoning is only supported for Claude")
            if (min(p, o, h) < 0 or (reasoning is not None and reasoning < 0)
                    or h > p or (p == 0) != (o == 0)):
                raise ValueError(f"{sid} round {r['round_index']}: invalid token accounting")
            if p == o == 0:
                counts["zero_usage_rows_dropped"] += 1
            else:
                keep.append(i)
        kept_sessions += 1
        if not keep:
            counts["sessions_with_no_call_after_zero_usage_drop"] += 1
            continue
        previous_p, previous_segment, piece = 0, -1, 0
        piece_name.append(f"{sid}__piece-{piece}")
        for j, i in enumerate(keep):
            r = rows[i]
            send, finish, p, o, _, func = calls[i]
            if finish < send:
                raise ValueError(f"{sid} round {r['round_index']}: negative call duration")
            shrink = j > 0 and p < previous_p
            shared = r["prefix_tokens"] if shrink else previous_p
            if j == 0 or shrink:
                segment_length.append(p)
                segment_keep.append(shared)
                segment_parent.append(previous_segment)
                segment_session.append(sid)
                previous_segment = len(segment_length) - 1
                counts["context_shrinks"] += int(shrink)
            else:
                segment_length[-1] = p
            gap, kind = 0.0, ""
            if j + 1 < len(keep):
                nxt = keep[j + 1]
                gap = calls[nxt][0] - finish
                kind = "human" if any(rows[k]["first_input_event_type"] == "user_message"
                                      for k in range(i + 1, nxt + 1)) else "tool"
                if gap < 0:
                    raise ValueError(f"{sid} round {r['round_index']}: negative gap")
            for key, value in dict(segment=previous_segment, input=p, output=o, shared=shared,
                                   provider_prefix=r["prefix_tokens"],
                                   reasoning=-1 if r["reasoning_output_tokens"] is None else min(r["reasoning_output_tokens"], o),
                                   duration=finish - send, gap=gap, gap_kind=kind, func=func or "",
                                   round_index=r["round_index"]).items():
                cols[key].append(value)
            if timing is not None:
                for key, value in dict(source_send_s=send,source_finish_s=finish,**timing[i]).items():
                    cols[key].append(value)
            if r["reasoning_output_tokens"] is None:
                counts["reasoning_unknown_calls"] += 1
            else:
                counts["reasoning_clamped"] += int(r["reasoning_output_tokens"] > o)
            previous_p = p
            if gap > PIECE_GAP_S:
                piece_off.append(len(cols["input"]))
                piece += 1
                piece_name.append(f"{sid}__piece-{piece}")
        piece_off.append(len(cols["input"]))
    arrays = {k: np.asarray(v) for k, v in cols.items()}
    arrays.update(segment_length=np.asarray(segment_length, dtype=np.int64),
                  segment_keep=np.asarray(segment_keep, dtype=np.int64),
                  segment_parent=np.asarray(segment_parent, dtype=np.int64),
                  segment_session=np.asarray(segment_session), piece_off=np.asarray(piece_off, dtype=np.int64),
                  piece_name=np.asarray(piece_name))
    stats = dict(sessions=kept_sessions, pieces=len(piece_name), calls=len(cols["input"]),
                 segments=len(segment_length), counts=dict(counts))
    return arrays, stats


def token_ids(src: dict, seed: int, ordinary_vocab: int) -> tuple[np.ndarray, np.ndarray]:
    """Allocate each segment once, retaining only its prescribed prefix from the previous segment."""
    if ordinary_vocab < 2:
        raise ValueError("ordinary vocabulary needs at least two ids for exact prefix boundaries")
    offsets = np.concatenate(([0], np.cumsum(src["segment_length"], dtype=np.int64)))
    ids = np.empty(int(offsets[-1]), dtype=np.uint32)
    rng = np.random.default_rng(seed)
    first_blocks: dict[bytes, tuple[str, int]] = {}
    group = src.get("segment_group_prefix")      # derived sources only (shared_prefix_groups)
    group_ids: dict[int, np.ndarray] = {}
    group_next: dict[int, set[int]] = defaultdict(set)
    session_group: dict[str, int] = {}
    for n, (a, b) in enumerate(zip(offsets[:-1], offsets[1:])):
        h, parent = int(src["segment_keep"][n]), int(src["segment_parent"][n])
        g = 0 if group is None else int(group[n])
        cur = ids[a:b]
        sid = str(src["segment_session"][n])
        if g:
            # One random prefix per group; the next token differs between members, so they share exactly g tokens.
            if g not in group_ids:
                group_ids[g] = rng.integers(0, ordinary_vocab, size=g, dtype=np.uint32)
            cur[:g] = group_ids[g]
            cur[g:] = rng.integers(0, ordinary_vocab, size=len(cur) - g, dtype=np.uint32)
            if g < len(cur):
                while int(cur[g]) in group_next[g]:
                    cur[g] = rng.integers(0, ordinary_vocab)
                group_next[g].add(int(cur[g]))
            session_group[sid] = g
        else:
            prev = ids[offsets[parent]:offsets[parent + 1]] if parent >= 0 else ids[:0]
            cur[:h] = prev[:h]
            cur[h:] = rng.integers(0, ordinary_vocab, size=len(cur) - h, dtype=np.uint32)
            if h < len(cur) and h < len(prev):
                while cur[h] == prev[h]:
                    cur[h] = rng.integers(0, ordinary_vocab)
        if len(cur) >= 16:
            block = cur[:16].tobytes()
            owner = (sid, session_group.get(sid, 0))
            prior = first_blocks.setdefault(block, owner)
            if prior[0] != sid and not prior[1] == owner[1] >= 16:
                raise ValueError("random first-block collision across sessions")
    return ids, offsets


def render_variant(source: Path, out: Path, tokenizer_config: Path, model: str, seed: int = 0) -> dict:
    """Retokenize a rendered reconstruction; check all call/piece arrays and exact retained prefixes.

    Lengths are prescribed by the trace, not a text tokenizer. Only the ordinary random ids change.
    The input's reconstruction arrays remain authoritative; no new content or file fingerprints are made.
    """
    config = json.loads(tokenizer_config.read_text())
    ordinary_vocab = min(int(k) for k in config["added_tokens_decoder"])
    with np.load(source) as z:
        src = {k: z[k] for k in z.files if k != "meta"}
        original = json.loads(str(z["meta"]))
    ids, offsets = token_ids(src, seed, ordinary_vocab)
    if not np.array_equal(src["tok_off"], offsets[src["segment"]]):
        raise ValueError("variant segment offsets differ from v2")
    for i, (a, b) in enumerate(zip(offsets[:-1], offsets[1:])):
        h, parent = int(src["segment_keep"][i]), int(src["segment_parent"][i])
        if parent >= 0:
            prev = ids[offsets[parent]:offsets[parent + 1]]
            if not np.array_equal(ids[a:a + h], prev[:h]):
                raise ValueError(f"variant segment {i}: retained prefix differs")
            if h < b - a and h < len(prev) and ids[a + h] == prev[h]:
                raise ValueError(f"variant segment {i}: accidental extra prefix")
    if int(ids.max()) >= ordinary_vocab:
        raise ValueError("variant contains a nonordinary token id")
    out.parent.mkdir(parents=True, exist_ok=True)
    token_path = out.with_name(out.stem + "_tokens.npy")
    if out.exists() or token_path.exists():
        raise FileExistsError(out)
    np.save(token_path, ids)
    meta = dict(model=model, seed=seed, ordinary_vocab=ordinary_vocab,
                tokenizer_config=str(tokenizer_config), parent_source=str(source),
                token_file=token_path.name, marker_tokens=original["marker_tokens"],
                max_context=original["max_context"], piece_gap_s=original["piece_gap_s"], stats=original["stats"])
    np.savez(out, **src, meta=json.dumps(meta, sort_keys=True))
    with np.load(out) as z:
        if any(not np.array_equal(src[k], z[k], equal_nan=True) if src[k].dtype.kind in "fc"
               else not np.array_equal(src[k], z[k]) for k in src):
            raise ValueError("variant reconstruction arrays differ from v2")
    return dict(ordinary_vocab=ordinary_vocab, arrays_checked=len(src),
                calls=len(src["input"]), segments=len(src["segment_length"]), pieces=len(src["piece_name"]),
                sessions=original["stats"]["sessions"], identical_call_piece_segment_arrays=True,
                exact_prefix_boundaries_checked=True, tokens=len(ids), token_bytes=ids.nbytes,
                calls_above_131k=float(np.mean(src["input"] > 131072)),
                prompt_tokens_above_131k=float(src["input"][src["input"] > 131072].sum() / src["input"].sum()))


def stats_text(src: dict, stats: dict) -> str:
    """The requested source statistics, including raw gaps at piece boundaries."""
    def quantiles(x: np.ndarray) -> str:
        return "none" if not len(x) else " / ".join(f"{v:.6g}" for v in (*np.quantile(x, [0.5, 0.9]), x.max()))
    n = int(src["segment_length"].sum())
    c = stats["counts"]
    piece_shared = src["shared"].copy()
    piece_shared[src["piece_off"][:-1]] = 0
    lost = int((src["shared"] - piece_shared).sum())
    lines = [f"sessions kept: {stats['sessions']}; pieces: {stats['pieces']}; calls: {stats['calls']}",
             f"exclusions and adjustments: {json.dumps(c, sort_keys=True)}",
             f"calls per piece p50 / p90 / max: {quantiles(np.diff(src['piece_off']))}",
             f"context tokens p50 / p90 / max: {quantiles(src['input'])}",
             f"new / output tokens (content): {(src['input'] - src['shared']).sum() / src['output'].sum():.6f}",
             f"new / output tokens (isolated pieces, before markers): {(src['input'] - piece_shared).sum() / src['output'].sum():.6f}; cross-piece shared tokens removed: {lost}",
             f"new / output tokens (provider cache): {(src['input'] - src['provider_prefix']).sum() / src['output'].sum():.6f} (prior full-cohort reference: 12.6)"]
    for kind in ("tool", "human"):
        gap = src["gap"][src["gap_kind"] == kind]
        lines.append(f"{kind} gaps seconds: n={len(gap)}; p50 / p90 / max: {quantiles(gap)}")
    lines += [f"segments: {stats['segments']}; context shrinks: {c.get('context_shrinks', 0)}",
              f"token array: {n} tokens; {n * 4} bytes (uint32)"]
    return "\n".join(lines)


def render(trace: Path, cache: Path, seed: int = 0, provider: str = 'codex') -> None:
    """Render the complete source once; stop on unapproved anomalies and record every exclusion."""
    sessions = defaultdict(list)
    counts = Counter()
    source, token_source = source_files(provider)
    with gzip.open(trace, "rt") as stream:
        for line in stream:
            row = json.loads(line)
            if row["provider"] != provider:
                counts[f"non_{provider}_rows"] += 1
            else:
                sessions[row["session_id"]].append(row)
    label = 'Codex' if provider == 'codex' else 'Claude'
    print(f"read {len(sessions)} {label} sessions; reconstructing call boundaries", flush=True)
    src, stats = reconstruct(sessions, counts) if provider == 'codex' else reconstruct(sessions,counts,provider=provider)
    sessions.clear()
    print(stats_text(src, stats), flush=True)
    ids, offsets = token_ids(src, seed, ORDINARY_VOCAB)
    src.update(tok_off=offsets[src["segment"]])
    meta = dict(trace=str(trace), model=MODEL, seed=seed, vocab=VOCAB,
                ordinary_vocab=ORDINARY_VOCAB, tokenizer_config=TOKENIZER_CONFIG, piece_gap_s=PIECE_GAP_S,
                max_context=MAX_CONTEXT, marker_tokens=MARKER_TOKENS, stats=stats,
                rules="zero-usage rows excluded; reasoning capped by output; empty pieces excluded; isolated piece markers")
    d = cache / "workloads"
    d.mkdir(parents=True, exist_ok=True)
    np.save(d / token_source, ids)
    meta.update(token_file=token_source)
    if provider == 'claude':
        with (d/token_source).open('rb') as stream:
            token_md5 = hashlib.file_digest(stream,'md5').hexdigest()
        meta.update(provider=provider,reasoning='unknown: null in all Claude rows',
                    timing='row-owned outputs; latest own input before first output, bounded by previous finish',
                    trace_md5=hashlib.md5(trace.read_bytes()).hexdigest(),
                    token_md5=token_md5)
    np.savez(d / source, **src, meta=json.dumps(meta, sort_keys=True))
    print(f"saved {d / source} ({(d / source).stat().st_size} bytes)", flush=True)


HOLE_MIN_TOKENS = 128
TIMINGLESS_DURATION_S = 0.1
TIMINGLESS_SHARE = 0.9


def kept_pieces(src: dict, exclude_timingless: bool) -> tuple[list[int], dict]:
    """Piece indices to replay and the excluded counts, before any arrival permutation. A session is timing-less (a
    data-quality rule on the trace alone) when at least TIMINGLESS_SHARE of its calls have a recorded duration below
    TIMINGLESS_DURATION_S; with `exclude_timingless`, its pieces are dropped."""
    names = [str(n) for n in src["piece_name"]]
    session = src["segment_session"][src["segment"]]
    ids, inverse = np.unique(session, return_inverse=True)
    drop = set()
    if exclude_timingless:
        share = np.bincount(inverse, weights=src["duration"] < TIMINGLESS_DURATION_S) / np.bincount(inverse)
        drop = set(ids[share >= TIMINGLESS_SHARE].tolist())
    keep = [i for i, n in enumerate(names) if n.rsplit("__piece-", 1)[0] not in drop]
    counts = dict(sessions=len(drop), pieces=sum(n.rsplit("__piece-", 1)[0] in drop for n in names),
                  calls=int(np.isin(session, list(drop)).sum()))
    return keep, counts


def history_tokens(src: dict) -> np.ndarray:
    """Per call, the provider's cached prompt tokens when rounds absent from the trace precede it, else 0.

    A hole call is not the first of its piece, follows the piece's previous call by two or more rounds, and has a
    provider cache hit more than HOLE_MIN_TOKENS beyond the prefix it shares with that call: the missing rounds
    computed KV the replay never computes (kv_pool/history.py seeds it).
    """
    n = len(src["input"])
    first = np.zeros(n, dtype=bool)
    first[src["piece_off"][:-1]] = True
    jump = np.zeros(n, dtype=bool)
    jump[1:] = np.diff(src["round_index"]) >= 2
    hole = ~first & jump & (src["provider_prefix"] > src["shared"] + HOLE_MIN_TOKENS)
    return np.where(hole, src["provider_prefix"], 0).astype(np.int64)


def shared_prefix_groups(src: dict) -> np.ndarray:
    """Per segment, the length of a prefix shared across sessions (0 for none).

    A session's first segment starts with one group-wide random prefix of its first call's provider hit L whenever
    another session's first call also hit exactly L: round-0 hits cluster at fixed values (system prompt and tools),
    and grouping globally by L agreed best with the trace (T0b). Every user's first session already hits, so groups
    are warm and their earliest member belongs to them; the provider hit is a lower bound on shared content.
    """
    start = np.r_[True, np.diff(src["segment"]) != 0]
    hit = np.zeros(len(src["segment_length"]), dtype=np.int64)
    hit[src["segment"][start]] = src["provider_prefix"][start]
    hit[src["segment_parent"] >= 0] = 0
    values, counts = np.unique(hit[hit > 0], return_counts=True)
    return np.where(np.isin(hit, values[counts >= 2]), hit, 0)


def derive(source: Path, out: Path) -> dict:
    """Write a new versioned source from a rendered Codex one with cross-session shared prefixes
    (shared_prefix_groups) and freshly allocated token ids. All other arrays are unchanged except tok_off, and the
    parent source stays as it was."""
    with np.load(source) as z:
        src = {k: z[k] for k in z.files if k != "meta"}
        meta = json.loads(str(z["meta"]))
    token_path = out.with_name(out.stem + "_tokens.npy")
    if out.exists() or token_path.exists():
        raise FileExistsError(out)
    src["segment_group_prefix"] = g = shared_prefix_groups(src)
    ids, offsets = token_ids(src, int(meta["seed"]), int(meta["ordinary_vocab"]))
    if not np.array_equal(src["tok_off"], offsets[src["segment"]]):
        raise ValueError("derived segment offsets differ from the parent source")
    np.save(token_path, ids)
    derived = dict(shared_prefix_groups=len(np.unique(g[g > 0])), sessions_in_groups=int((g > 0).sum()),
                   group_prefix_tokens_per_session=int(g.sum()))
    meta.pop("token_md5", None)   # the parent's digest does not describe the re-drawn ids
    meta.update(parent_source=source.name, token_file=token_path.name, derived=derived,
                rules=meta["rules"] + "; sessions whose first call hit the same length share one random prefix of it")
    np.savez(out, **src, meta=json.dumps(meta, sort_keys=True))
    return derived


def generate(src: dict, rate: float, duration_s: float = SESSION_HORIZON_S, seed: int = ARRIVAL_SEED,
             window: tuple[float, float] = WINDOW, stop_s: float = SESSION_HORIZON_S,
             model: str = MODEL, exclude_timingless_sessions: bool = True) -> tuple[np.ndarray, dict]:
    """Poisson arrival pieces in fresh permutation cycles over the kept pieces (kept_pieces); copies use Workload's
    existing marker semantics."""
    from serving_sim.workload.generators import poisson
    if rate <= 0 or not 0 <= window[0] < window[1] <= duration_s <= stop_s:
        raise ValueError("need rate > 0 and 0 <= window start < window end <= duration <= stop")
    arrivals = poisson(np.random.default_rng(seed), rate, duration_s)
    perm_rng = np.random.default_rng(seed + 1)
    keep, excluded = kept_pieces(src, exclude_timingless_sessions)
    names, off = [str(src["piece_name"][k]) for k in keep], src["piece_off"]
    order = np.concatenate([perm_rng.permutation(len(names)) for _ in range(len(arrivals) // len(names) + 1)])
    history = history_tokens(src)
    pool = []
    for a, b in ((off[k], off[k + 1]) for k in keep):
        pool.append([dict(tok_off=int(src["tok_off"][j]), prompt_tokens=int(src["input"][j]),
                          output_tokens=int(src["output"][j]), reasoning_output_tokens=reasoning_tokens(src["reasoning"][j]),
                          provider_duration_s=float(src["duration"][j]),
                          gap_s=float(src["gap"][j]) if j + 1 < b else 0.0,
                          gap_kind=str(src["gap_kind"][j]), func=str(src["func"][j]),
                          history_tokens=int(history[j]))
                     for j in range(a, b)])
    tasks = []
    for i, arrival in enumerate(arrivals):
        j, cycle = int(order[i]), i // len(names)
        marked = cycle or int(not names[j].endswith("__piece-0"))
        tasks.append(dict(task=names[j] if cycle == 0 else f"{names[j]}__copy-{cycle}", copy=marked,
                          marker_tokens=MARKER_TOKENS, manifest={"poisson": i}, arrival_s={"poisson": arrival},
                          steps=pool[j]))
    return src["ids"], dict(tasks=tasks, served_model=model, rate=rate, seed=seed, duration_s=duration_s,
                            window=list(window), stop_s=stop_s, timingless_excluded=excluded)


def prep(rate: float, cache: Path, duration_s: float = SESSION_HORIZON_S, seed: int = ARRIVAL_SEED,
         window: tuple[float, float] = WINDOW, stop_s: float = SESSION_HORIZON_S,
         provider: str = 'codex') -> str:
    """Write one generated spec; defaults use the session horizon, analysis window and stop constants."""
    from serving_sim.workload.generators import write_spec
    source, _ = source_files(provider)
    name = f"tracelab-{provider}-r{rate:g}"
    with np.load(cache / "workloads" / source) as z:
        model = json.loads(str(z["meta"]))["model"]
    write_spec(cache / "workloads", name, "tracelab", source, model=model, rate=rate, duration_s=duration_s,
               seed=seed, window=list(window), stop_s=stop_s)
    print(name)
    return name


def main() -> None:
    from serving_sim.core.paths import DEFAULT_CACHE
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cache", type=Path, default=DEFAULT_CACHE)
    sub = parser.add_subparsers(dest="command", required=True)
    render_parser = sub.add_parser("render")
    render_parser.add_argument("trace", type=Path)
    render_parser.add_argument("--seed", type=int, default=0)
    render_parser.add_argument('--provider', choices=['codex','claude'], default='codex')
    render_parser.add_argument('--model', choices=['qwen3-32b', 'qwen36-lbhnc'], default='qwen36-lbhnc')
    prep_parser = sub.add_parser("prep")
    prep_parser.add_argument("rate", type=float)
    prep_parser.add_argument("--duration-s", type=float, default=SESSION_HORIZON_S)
    prep_parser.add_argument("--window", type=float, nargs=2, default=WINDOW)
    prep_parser.add_argument("--stop-s", type=float, default=SESSION_HORIZON_S)
    prep_parser.add_argument("--seed", type=int, default=ARRIVAL_SEED)
    prep_parser.add_argument('--provider', choices=['codex','claude'], default='codex')
    derive_parser = sub.add_parser("derive")
    derive_parser.add_argument("source", type=Path)
    derive_parser.add_argument("out", type=Path)
    args = parser.parse_args()
    if args.command == "derive":
        print(json.dumps(derive(args.source, args.out)))
    elif args.command == "render":
        global MODEL, ORDINARY_VOCAB, VOCAB, TOKENIZER_CONFIG
        if args.model == 'qwen3-32b':
            MODEL = 'Qwen/Qwen3-32B-FP8'
            ORDINARY_VOCAB, VOCAB = 151643, 151936
            TOKENIZER_CONFIG = 'https://huggingface.co/Qwen/Qwen3-32B-FP8/raw/aa55da1ecc13d006e8b8e4f54579b1ea8c3db2df/tokenizer_config.json'
        render(args.trace, args.cache, args.seed, args.provider)
    else:
        prep(args.rate, args.cache, args.duration_s, args.seed, args.window, args.stop_s, args.provider)


if __name__ == "__main__":
    main()
