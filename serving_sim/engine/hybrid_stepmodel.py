"""Table-only Qwen3.6 operator model, in microseconds per layer except whole-step maintenance/residual.

16 full-attention + 48 GDN + 64 dense MLP layers. Decode attention uses the larger of the mean-context
batch curve and a measured long-context tail curve at the real request count; padded seq_lens are zero.
GDN decode tables use (batch, launch): padded state slots are NULL_BLOCK_ID
(gdn_attn.py:523-529); causal_conv1d.py:834-839 and third_party/flash_linear_attention/ops/fused_recurrent.py:299-303
return before state access for null slots. Projections still run on launch rows. MLP also runs on launch rows. No assumed XQA split constant. GDN prefill interpolates
in batch size, mean query length and the fraction resuming an existing state. Those batching approximations
must pass the end-to-end calibration; they are not observations. The residual curves charge KV writes,
projections, norms, head and launch work not included in the operator benches, fitted on development steps
only. Decode and prefill-bearing curves are separate; mixed batches use the prefill-bearing curve.

Every reachable table cell is required, nonnegative, finite and bounded by measured axes. A predeclared
physical/context bound can mask unreachable corners; interpolation stays within measured vertices.
No extrapolation, guessed rates,
zero defaults, or reuse of an old model's constants. Zero work skips its operator. Checkpoint copy and block
zeroing use the native scheduler's actual maintenance counts and the measured layout's physical page size.
"""
from __future__ import annotations

import itertools
import math
import heapq
from bisect import bisect_left
from collections import Counter, defaultdict
from statistics import median

import numpy as np

from serving_sim.engine.runtime_model import RuntimeModel

TABLE_AXES = {
    "fa_decode": ("batch", "context"), "fa_tail": ("batch", "context"),
    "fa_prefill": ("batch", "query", "cached"), "gdn_decode": ("batch", "launch"),
    "gdn_prefill": ("batch", "query", "state_fraction"), "mlp": ("tokens",),
    "checkpoint_copy": ("copies",), "cache_zero": ("pages",),
    "residual": ("tokens", "prefill"),
}


def validate_tables(model: dict) -> None:
    """Reject incomplete or malformed calibration, including missing physical layout and graph metadata."""
    if model.get("layers") != {"full_attention": 16, "linear_attention": 48, "mlp": 64}:
        raise ValueError("hybrid_op requires the declared 16/48/64 layer composition")
    if not model.get("cache_page_bytes", 0) > 0:
        raise ValueError("hybrid_op requires measured-layout cache_page_bytes")
    if model.get("physical_layout") not in ("LBNHC", "LBHNC"):
        raise ValueError("hybrid_op requires its measured physical_layout; connector layouts cannot share tables")
    graph = model.get("decode_graph_sizes", [])
    if not graph or any(n <= 0 for n in graph) or sorted(set(graph)) != graph:
        raise ValueError("hybrid_op requires the deployment's decode graph sizes")
    if "xqa_work" in model:
        work = model["xqa_work"]
        if model.get("decode_graph_padding") or "decode_skew_alpha" in model:
            raise ValueError("xqa_work replaces the decode mean/max and padding blend")
        for key in ("sm_count", "kv_heads", "head_dim", "kv_bytes", "tile_tokens", "max_seq_len"):
            if type(work[key]) is not int or work[key] <= 0:
                raise ValueError(f"xqa_work/{key} must be a positive source-derived integer")
        for key in ("sm_tokens_per_us", "hbm_bytes_per_us"):
            if not math.isfinite(work[key]) or work[key] <= 0:
                raise ValueError(f"xqa_work/{key} must be a positive fitted rate")
        if not math.isfinite(work["launch_us"]) or work["launch_us"] < 0:
            raise ValueError("xqa_work/launch_us must be a nonnegative fitted cost")
    if "xqa_sharing" in model:
        work = model["xqa_sharing"]
        if any(k in model for k in ("xqa_work", "decode_skew_alpha")) or model.get("decode_graph_padding"):
            raise ValueError("xqa_sharing replaces other FA decode forms")
        for key in ("sm_count", "resident_ctas_per_sm", "kv_heads", "head_dim", "kv_bytes", "tile_tokens", "max_seq_len"):
            if type(work[key]) is not int or work[key] <= 0:
                raise ValueError(f"xqa_sharing/{key} must be a positive source-derived integer")
        for key in ("cta_bytes_per_us", "hbm_bytes_per_us"):
            if not math.isfinite(work[key]) or work[key] <= 0:
                raise ValueError(f"xqa_sharing/{key} must be a positive fitted rate")
        if not math.isfinite(work["launch_us"]) or work["launch_us"] < 0:
            raise ValueError("xqa_sharing/launch_us must be nonnegative")
    if "decode_graph_padding" in model and type(model["decode_graph_padding"]) is not bool:
        raise ValueError("decode_graph_padding must be boolean")
    alpha = model.get("decode_skew_alpha")
    if alpha is not None and (not math.isfinite(alpha) or not -.2 <= alpha <= 1.):
        raise ValueError("decode_skew_alpha must be finite and within LLMServingSim's [-0.2, 1] range")
    tables = model.get("tables", {})
    for name, names in TABLE_AXES.items():
        if name not in tables:
            raise ValueError(f"hybrid_op unfilled calibration table: {name}")
        t = tables[name]
        if name == "residual" and "curves" in t:
            if set(t["curves"]) != {"0", "1"}:
                raise ValueError("residual needs observed decode and prefill-bearing curves")
            for curve in t["curves"].values():
                x, y = np.asarray(curve["tokens"],float), np.asarray(curve["us"],float)
                if (x.ndim != 1 or not len(x) or y.shape != x.shape or np.any(np.diff(x) <= 0)
                        or not np.all(np.isfinite(x)) or not np.all(np.isfinite(y)) or np.any(y < 0)):
                    raise ValueError("invalid residual calibration curve")
            continue
        if set(t.get("axes", {})) != set(names):
            raise ValueError(f"{name}: expected axes {names}")
        shape = []
        for axis in names:
            xs = np.asarray(t["axes"][axis], dtype=float)
            if xs.ndim != 1 or not len(xs) or not np.all(np.isfinite(xs)) or np.any(np.diff(xs) <= 0):
                raise ValueError(f"{name}/{axis}: need a finite increasing measured grid")
            shape.append(len(xs))
        y = np.asarray(t["us"], dtype=float)
        reachable = np.asarray(t.get("reachable", np.ones(shape, dtype=bool)), dtype=bool)
        if (y.shape != tuple(shape) or reachable.shape != y.shape or not reachable.any()
                or not np.all(np.isfinite(y[reachable])) or np.any(y[reachable] < 0)
                or not np.all(np.isnan(y[~reachable]))):
            raise ValueError(f"{name}: missing, negative, nonfinite or mis-shaped timing cells")


class _PreparedTable(dict):
    """Runtime grid with memoized knots; the finite axes bound the cache size."""

    def __init__(self, table: dict):
        values = np.array(table["us"], dtype=float, copy=True)
        values.flags.writeable = False
        axes = {axis: tuple(xs) for axis, xs in table["axes"].items()}
        super().__init__(table, axes=axes, us=values)
        self.knots = {axis: frozenset(xs) for axis, xs in axes.items()}
        self.cache: dict[tuple, tuple[float, tuple[str, ...]]] = {}


def prepare_model(model: dict) -> dict:
    """Copy timing grids into runtime arrays without changing serializable run parameters.

    The engine reuses these constant grids at every step. Raw table dictionaries
    remain supported by lookup for fitting and diagnostics.
    """
    if isinstance(model, RuntimeModel):
        return model
    tables = {}
    for name, table in model["tables"].items():
        if "us" in table:
            tables[name] = _PreparedTable(table)
        else:
            tables[name] = table
    return RuntimeModel(model, tables)


def lookup(name: str, table: dict, **point: float) -> float:
    """Interpolate the grid, reusing exact knot evaluations in prepared runtime tables."""
    if isinstance(table, _PreparedTable) and all(point[axis] in table.knots[axis] for axis in TABLE_AXES[name]):
        from serving_sim.engine.validity import current, note
        key = (name, *(point[axis] for axis in TABLE_AXES[name]))
        cached = table.cache.get(key)
        if cached is None:
            # Even a measured knot can use masked-grid continuation. Replay its
            # provenance for each simulation, including when first queried without one.
            record = {"warnings": []}
            token = current.set(record)
            try:
                value = _lookup(name, table, **point)
            finally:
                current.reset(token)
                for message in record["warnings"]:
                    note(message)
            cached = value, tuple(record["warnings"])
            table.cache[key] = cached
        else:
            for message in cached[1]:
                note(message)
        return cached[0]
    return _lookup(name, table, **point)


def _lookup(name: str, table: dict, **point: float) -> float:
    """Interpolate measured cells; continue fitted forms outside their measured hull."""
    if name == "residual" and "curves" in table:
        mode = point["prefill"]
        if mode not in (0, 1):
            raise ValueError("residual mode must be decode or prefill-bearing")
        curve = table["curves"][str(int(mode))]
        x = point["tokens"]
        if not math.isfinite(x):
            raise ValueError('residual tokens must be finite')
        xs, ys = curve['tokens'], curve['us']
        if x < xs[0] or x > xs[-1]:
            from serving_sim.engine.validity import note
            note(f'residual mode {mode}: extend nearest fitted linear segment beyond measured tokens')
            i, j = (0, 1) if x < xs[0] else (-2, -1)
            if len(xs) == 1:
                return float(ys[0])
            return max(0., ys[i] + (x-xs[i]) * (ys[j]-ys[i]) / (xs[j]-xs[i]))
        return float(np.interp(x, xs, ys))
    edges = []
    for axis in TABLE_AXES[name]:
        xs = table["axes"][axis]
        x = point[axis]
        if not math.isfinite(x):
            raise ValueError(f'{name}/{axis} must be finite')
        if not xs[0] <= x <= xs[-1]:
            from serving_sim.engine.validity import note
            note(f'{name}/{axis}: fitted multilinear extension beyond measured [{xs[0]}, {xs[-1]}]')
        if len(xs) == 1:
            edges.append([(0, 1.)])
            continue
        i = min(len(xs)-1, max(1, bisect_left(xs, x)))
        if i < len(xs) and xs[i] == x:
            edges.append([(i, 1.0)])
        else:
            w = (x - xs[i - 1]) / (xs[i] - xs[i - 1])
            edges.append([(i - 1, 1.0 - w), (i, w)])
    y = np.asarray(table["us"], dtype=float)
    corners = list(itertools.product(*edges))
    if all(np.isfinite(y[tuple(i for i, _ in c)]) for c in corners):
        return max(0., sum(float(y[tuple(i for i, _ in c)]) * math.prod(w for _, w in c) for c in corners))
    # Capacity/context bounds make the predeclared grid nonrectangular. Interpolate only inside a simplex
    # of measured local vertices; unmeasured corners use the documented nearest measured simplex continuation.
    active = [j for j, e in enumerate(edges) if len(e) == 2]
    target = np.asarray([edges[j][1][1] for j in active] + [1.0])
    vertices = [(np.asarray([float(c[j][0] == edges[j][1][0]) for j in active] + [1.0]),
                 float(y[tuple(i for i, _ in c)])) for c in corners if np.isfinite(y[tuple(i for i, _ in c)])]
    for simplex in itertools.combinations(vertices, len(active) + 1):
        matrix = np.column_stack([v for v, _ in simplex])
        if abs(float(np.linalg.det(matrix))) < 1e-12:
            continue
        weights = np.linalg.solve(matrix, target)
        if np.all(weights >= -1e-12):
            return float(weights @ np.asarray([v for _, v in simplex]))
    # Use the affine continuation of the nearest measured simplex where the rectangular
    # cell has unreachable corners. The rule and its use remain visible in validity.json.
    from serving_sim.engine.validity import note
    note(f'{name}: affine continuation of nearest measured simplex outside reachable hull')
    candidates = []
    for simplex in itertools.combinations(vertices, len(active) + 1):
        matrix = np.column_stack([v for v, _ in simplex])
        if abs(float(np.linalg.det(matrix))) > 1e-12:
            weights = np.linalg.solve(matrix, target)
            candidates.append((float(np.maximum(-weights, 0).sum()), float(weights @ np.asarray([v for _, v in simplex]))))
    if candidates:
        return max(0., min(candidates)[1])
    # At a masked boundary the containing rectangular cell may have too few vertices.
    # Continue the closest affinely independent measured simplex on the same table.
    axes = TABLE_AXES[name]
    varying = [a for a in axes if len(table['axes'][a]) > 1]
    scales = np.array([table['axes'][a][-1]-table['axes'][a][0] for a in varying])
    target = np.array([point[a] for a in varying]) / scales
    indices = np.argwhere(np.isfinite(y))
    coords = np.array([[table['axes'][a][idx[axes.index(a)]] for a in varying] for idx in indices]) / scales
    ordered = np.argsort(np.square(coords-target).sum(axis=1), kind='stable')
    chosen = []
    for j in ordered:
        row = np.append(coords[j], 1.)
        if np.linalg.matrix_rank(np.array([v[0] for v in chosen] + [row])) > len(chosen):
            chosen.append((row, float(y[tuple(indices[j])])))
        if len(chosen) == len(varying)+1:
            weights = np.linalg.solve(np.column_stack([v[0] for v in chosen]), np.append(target, 1.))
            return max(0., float(weights @ [v[1] for v in chosen]))
    raise ValueError(f'{name}: calibration has no full-dimensional measured simplex')


def skew_blend(mean_us: float, maximum_us: float, alpha: float) -> float:
    """LLMServingSim dense-attention blend; nonpositive endpoint gaps have no correction.

    Source: v1.3.0 serving/core/trace_generator.py:936-1000. The blend retains
    its one-nanosecond floor (0.001 microseconds), including negative fitted alpha.
    """
    return mean_us if maximum_us <= mean_us else max(.001, mean_us + alpha * (maximum_us - mean_us))


def xqa_work(decode_contexts: list[int], launch: int, geometry: dict) -> tuple[float, int, int]:
    """Maximum SM KV-token work, logical KV bytes, and source-derived split count.

    mha.cu:3123-3135 gives grid=(split,KV head,sequence); x is fastest.
    Assign consecutive CTAs to consecutive SMs, wrapping for subsequent waves.
    Padding follows the real requests and has zero work. This wave assignment is
    the declared CPU model, not a claim of observing physical CUDA SM placement.
    """
    sms, heads = geometry["sm_count"], geometry["kv_heads"]
    if not decode_contexts or launch < len(decode_contexts) or min(decode_contexts) <= 0:
        raise ValueError("XQA needs positive real contexts and enough launch slots")
    if max(decode_contexts) > geometry["max_seq_len"]:
        raise ValueError("XQA context exceeds its declared block-table extent")
    splits = min(max(1, sms // (launch * heads)),
                 math.ceil(geometry["max_seq_len"] / geometry["tile_tokens"]))
    work = np.repeat(np.asarray(decode_contexts, dtype=float) / splits, heads * splits)
    loads = np.bincount(np.arange(len(work)) % sms, weights=work, minlength=sms)
    kv_bytes = sum(decode_contexts) * heads * 2 * geometry["head_dim"] * geometry["kv_bytes"]
    return float(loads.max()), kv_bytes, splits


def xqa_decode_us(decode_contexts: list[int], launch: int, parameters: dict) -> float:
    """One FA layer: max(SM wave makespan, logical KV bytes / HBM rate) plus launch."""
    sm_tokens, kv_bytes, _ = xqa_work(decode_contexts, launch, parameters)
    return parameters["launch_us"] + max(sm_tokens / parameters["sm_tokens_per_us"],
                                         kv_bytes / parameters["hbm_bytes_per_us"])


def xqa_valid_bytes(contexts: list[int], launch: int, geometry: dict) -> list[int]:
    """Exact interleaved tile work in XQA's split-fastest, head, sequence grid order.

    Closed form of the verbatim CPU replay in calibrate.xqa_partition:
    mha.cu:3123-3135 and the seqIterInit/seqStrideIters device loop. Padded
    sequences have zero valid KV bytes and follow all real sequences.
    """
    if not contexts or launch < len(contexts) or min(contexts) <= 0:
        raise ValueError("XQA requires positive contexts and enough captured rows")
    if max(contexts) > geometry["max_seq_len"]:
        raise ValueError("XQA context exceeds its block-table extent")
    tile, heads = geometry["tile_tokens"], geometry["kv_heads"]
    splits = min(max(1, geometry["sm_count"] // (launch * heads)),
                 math.ceil(geometry["max_seq_len"] / tile))
    width = 2 * geometry["head_dim"] * geometry["kv_bytes"]
    weights = []
    for length in contexts:
        full, tail = divmod(length, tile * splits)
        pieces = [(full * tile + min(tile, max(0, tail - j * tile))) * width
                  for j in range(splits)]
        weights.extend(pieces * heads)
    return weights + [0] * ((launch - len(contexts)) * heads * splits)


def sharing_segments(weights: list[int], capacity: int) -> tuple[np.ndarray, np.ndarray]:
    """Exact service-clock intervals (active CTA count, bytes served per CTA).

    Every resident CTA receives equal service. Its virtual completion deadline
    is admission service + work. Deadlines and FIFO admission order therefore
    do not depend on the rates. Zero-work CTAs finish instantly under this form.
    The single-wave path sorts weights; the finite-residency path uses a heap.
    """
    if capacity <= 0 or any(w < 0 for w in weights):
        raise ValueError("positive residency and nonnegative work required")
    jobs = [w for w in weights if w]
    if not jobs:
        return np.empty(0, dtype=int), np.empty(0, dtype=float)
    if len(jobs) <= capacity:
        counts = Counter(jobs)
        active, previous = len(jobs), 0
        active_counts, deltas = [], []
        for value in sorted(counts):
            active_counts.append(active)
            deltas.append(value - previous)
            previous = value
            active -= counts[value]
        return np.asarray(active_counts, dtype=int), np.asarray(deltas, dtype=float)
    heap = jobs[:capacity]
    heapq.heapify(heap)
    cursor, service = capacity, 0
    segments = defaultdict(int)
    while heap:
        following = heap[0]
        segments[len(heap)] += following - service
        service = following
        # Complete the entire tied group before admitting waiting grid entries.
        while heap and heap[0] == service:
            heapq.heappop(heap)
        while len(heap) < capacity and cursor < len(jobs):
            heapq.heappush(heap, service + jobs[cursor])
            cursor += 1
    return np.fromiter(segments, dtype=int), np.fromiter(segments.values(), dtype=float)


def xqa_sharing_us(contexts: list[int], launch: int, parameters: dict) -> float:
    """One FA layer under finite-residency, equal-bandwidth-sharing pricing."""
    from serving_sim.native import lib
    return lib.xqa_sharing_us(contexts, launch, parameters)


def predict_ms(model: dict, decode_contexts: list[int], prefills: list[tuple[int, int]],
               copies: int, zero_pages: int) -> float:
    """Predict one batch; prefills are (scheduled query tokens, already-computed context)."""
    if any(c <= 0 for c in decode_contexts) or any(q <= 0 or c < 0 for q, c in prefills) or min(copies, zero_pages) < 0:
        raise ValueError("invalid hybrid batch features")
    n, npf = len(decode_contexts), len(prefills)
    if not n and not npf:
        raise ValueError("hybrid_op needs a nonempty scheduled batch")
    tables = model["tables"]
    def at(name: str, **point: float) -> float:
        return lookup(name, tables[name], **point)
    launch = n
    if n and not npf:
        launch = next((g for g in model["decode_graph_sizes"] if g >= n), None)
        if launch is None:
            from serving_sim.engine.validity import note
            note('decode batch exceeds measured graphs; eager launch with fitted-form extension')
            launch = n
    attention, gdn = 0.0, 0.0
    if n:
        # Full graphs capture padded query rows. XQA chooses its split count
        # from that launch batch (mha.cu:3123-3135), even though padded
        # seq_lens are zero. Query that measured table row, retaining zero KV
        # for padding, rather than interpolating across a split discontinuity.
        attention_batch = launch if model.get("decode_graph_padding") and not npf else n
        mean_context, max_context = sum(decode_contexts) / attention_batch, max(decode_contexts)
        if "xqa_sharing" in model:
            attention = xqa_sharing_us(decode_contexts, launch, model["xqa_sharing"])
        elif "xqa_work" in model:
            attention = xqa_decode_us(decode_contexts, launch, model["xqa_work"])
        elif "decode_skew_alpha" in model:
            # Only full attention depends on decode context. Preserve GDN, MLP,
            # residual and prefill costs. Unpadded uniform batches retain their cost.
            mean = max(at("fa_decode", batch=attention_batch, context=mean_context),
                       at("fa_tail", batch=attention_batch, context=mean_context))
            maximum = mean if mean_context == max_context else max(
                at("fa_decode", batch=attention_batch, context=max_context),
                at("fa_tail", batch=attention_batch, context=max_context))
            attention = skew_blend(mean, maximum, model["decode_skew_alpha"])
        else:
            attention = max(at("fa_decode", batch=attention_batch, context=mean_context),
                            at("fa_tail", batch=attention_batch, context=max_context))
        gdn = at("gdn_decode", batch=n, launch=launch)
    if npf:
        from collections import Counter
        # Homogeneous runs share one measured attention launch. Heterogeneous groups remain additive
        # and are checked by the mixed end-to-end profile, not hidden in the per-request table.
        attention += sum(at("fa_prefill", batch=count, query=q, cached=c)
                         for (q, c), count in Counter(prefills).items())
        gdn += at("gdn_prefill", batch=npf, query=sum(q for q, _ in prefills) / npf,
                  state_fraction=sum(c > 0 for _, c in prefills) / npf)
    pt = sum(q for q, _ in prefills)
    tokens = pt + n if npf else launch
    total = 16 * attention + 48 * gdn + 64 * at("mlp", tokens=tokens)
    total += at("residual", tokens=tokens, prefill=float(bool(npf)))
    if copies:
        total += at("checkpoint_copy", copies=copies)
    if zero_pages:
        total += at("cache_zero", pages=zero_pages)
    return total / 1000.0


def scheduled_step_ms(model: dict, scheduler, out, pairs: list[tuple[str, int]],
                      decode_time: tuple[str, float] | None = None) -> float:
    """Extract native scheduling/maintenance facts, without modifying scheduler or cache-manager decisions.

    `decode_time` (engine_real's non-physical decode_time_scale / tpot_ms switches, ('decode_time_scale', s) or
    ('tpot_ms', t)): the step's decode part (the step minus the same step without its decode rows; a decode-only
    step entirely except its block copy/zero work) is multiplied by s, or replaced by t x the mean tokens a decode
    row emits per step (1 without MTP; with MTP 1 + mtp.mean_accepted() x the fraction of decode rows drafting)."""
    dec, pf = [], []
    spec = out.scheduled_spec_decode_tokens
    drafting = 0
    for rid, computed in pairs:
        n = out.num_scheduled_tokens[rid]
        req = scheduler.requests[rid]
        drafts = len(spec.get(rid, ()))
        if drafts and n == 1 + drafts and computed + 1 >= req.num_prompt_tokens:
            # MTP: one token plus its drafts is a decode, including the padded first step of a request whose
            # cache hit ends one token short (scheduler.py:1086-1108), which the runner runs as a decode.
            dec.append(computed + 1)
            drafting += 1
        elif computed < req.num_prompt_tokens or n > 1:
            pf.append((n, computed))
        elif n == 1:
            dec.append(computed + 1)
    kcc = scheduler.kv_cache_manager.kv_cache_config
    layout = scheduler.vllm_config.cache_config.get_resolved_kv_cache_layout().name
    if model["physical_layout"] != layout:
        raise ValueError(f"hybrid tables measured on {model['physical_layout']}, native layout is {layout}")
    page_bytes = kcc.kv_cache_tensors[0].size // kcc.num_blocks
    ratio = page_bytes / model['cache_page_bytes']
    if ratio != 1:
        from serving_sim.engine.validity import note
        note('maintenance page size differs: scale copy/zero work by physical bytes relative to measured pages')
    copies = ratio * len(out.kv_cache_block_copies or [])
    zero_pages = ratio * len(out.new_block_ids_to_zero or [])
    speculative = scheduler.vllm_config.speculative_config is not None
    memo = model.decode_costs if isinstance(model, RuntimeModel) else None
    if (memo is not None and len(dec) == 1 and not pf and not copies and not zero_pages
            and type(dec[0]) is int and 1 <= dec[0] <= memo.limit):
        ms = memo.get(dec[0], bool(speculative and drafting),
                      lambda: _feature_cost_ms(model, dec, pf, copies, zero_pages, speculative, drafting))
    else:
        ms = _feature_cost_ms(model, dec, pf, copies, zero_pages, speculative, drafting)
    if decode_time is not None and dec:
        if pf:
            # The same step without its decode rows keeps the prefill rows, their drafter pass and copy/zero work;
            # max() keeps a (table-interpolation) negative increment from shortening the prefill part.
            part = max(0.0, ms - _feature_cost_ms(model, [], pf, copies, zero_pages, speculative, 0))
        else:
            part = ms if not copies and not zero_pages else _feature_cost_ms(model, dec, [], 0, 0, speculative,
                                                                              drafting)
        kind, value = decode_time
        if kind == 'decode_time_scale':
            ms += (value - 1.0) * part
        else:
            from serving_sim.engine import mtp
            tokens = 1.0 + (mtp.mean_accepted() * drafting / len(dec) if speculative else 0.0)
            ms += value * tokens - part
    return ms


def _feature_cost_ms(model: dict, dec: list[int], pf: list[tuple[int, int]], copies: float,
                     zero_pages: float, speculative: bool, drafting: int) -> float:
    ms = predict_ms(model, dec, pf, copies, zero_pages)
    if speculative:
        from serving_sim.engine import mtp
        if drafting:
            ms += mtp.verify_ms(len(dec), sum(dec) / len(dec))
        if pf:                                    # the drafter also runs over every prefill token
            ms += (mtp.params()["prefill_ratio"] - 1) * predict_ms(model, [], pf, 0, 0)
    return ms


def fit_tables(rows: list[dict], grids: dict, metadata: dict) -> dict:
    """Median repeated operator measurements at every predeclared grid cell; missing cells are errors.

    Each row is {operator, us, <named coordinates>}. Callers must supply only development measurements.
    The predeclared grids prevent an incomplete GPU session from silently becoming a smaller calibration.
    """
    samples = defaultdict(list)
    for r in rows:
        name = r["operator"]
        if name not in TABLE_AXES or not math.isfinite(r["us"]) or r["us"] < 0:
            raise ValueError(f"invalid operator measurement: {r}")
        coord = tuple(r[a] for a in TABLE_AXES[name])
        axes = grids[name].get("axes", grids[name])
        if any(x not in axes[a] for a, x in zip(TABLE_AXES[name], coord)):
            raise ValueError(f"unplanned measurement {name}{coord}")
        samples[name, coord].append(r["us"])
    tables = {}
    for name, axes in TABLE_AXES.items():
        grid = grids[name].get("axes", grids[name])
        shape = tuple(len(grid[a]) for a in axes)
        reachable = np.asarray(grids[name].get("reachable", np.ones(shape, dtype=bool)), dtype=bool)
        if reachable.shape != shape:
            raise ValueError(f"{name}: reachable mask differs from the declared grid")
        y = np.full(shape, np.nan)
        for index in np.ndindex(shape):
            coord = tuple(grid[a][i] for a, i in zip(axes, index))
            if not reachable[index]:
                if (name, coord) in samples:
                    raise ValueError(f"measurement at an undeclared/unreachable cell: {name}{coord}")
                continue
            if (name, coord) not in samples:
                raise ValueError(f"unfilled calibration cell: {name}{coord}")
            y[index] = median(samples[name, coord])
        tables[name] = dict(axes=grid, us=np.where(reachable,y,None).tolist(), reachable=reachable.tolist())
    model = dict(metadata, form="hybrid_op", tables=tables)
    validate_tables(model)
    return model
