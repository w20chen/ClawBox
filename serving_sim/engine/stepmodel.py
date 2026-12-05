"""Dense step costs: additive, mixed and XQA aggregate/tail models.

Prefill work is pt tokens plus attn attention pairs; decode work uses request count,
sum/maximum context and native graph launch size. The fluid KV form integrates bandwidth
sharing over the sorted live contexts; mixed batches use its aggregate/tail approximation.
Constants are measured on the hardware/version named in the stack file. Domain extension
continues the same formulas and is recorded in validity.json.
"""
from __future__ import annotations

import math
import random

FORMS = ("additive", "mixed", "e3", "hybrid_op")
KV_COMBINE = ("max", "pnorm", "phase", "fluid")


def xqa_splits(m: dict, n: int) -> int:
    """Sub-sequences per request of the XQA decode grid at launch batch size n (mha.cu:3043-3049)."""
    return max(1, m["xqa_sms"] // (n * m["xqa_kv_heads"]))


def decode_launch_size(m: dict, n_dec: int, npf: int) -> int:
    """The batch size the decode kernel runs at: a decode-only step's CUDA-graph size, else n_dec."""
    if npf:
        return n_dec
    return next((g for g in m["decode_graph_sizes"] if g >= n_dec), n_dec)


def kvread_ms(m: dict, n_dec: int, dctx: int, dmax: int, splits: int, ctxs=None) -> float:
    """e3's KV-read time, ms, of a decode batch (module docstring: `kv_combine`). `ctxs`, the batch's decode contexts,
    is read by 'fluid' only; without it 'fluid' reads by 'phase' (a prefill-bearing step: step_ms)."""
    how = m.get("kv_combine", "max")
    agg, tail = m["k_ctx"] * dctx, m["k_tail"] * (dmax / splits)     # as first written: same bits for max
    if how == "max":
        return max(agg, tail) / 1000.0
    if how == "pnorm":
        p = m["kv_p"]
        return (agg ** p + tail ** p) ** (1.0 / p) / 1000.0
    if how == "fluid" and ctxs is not None:
        if len(ctxs) != n_dec:
            raise ValueError(f"{len(ctxs)} decode contexts for a batch of {n_dec}")
        lone = m["k_tail"] / splits
        t, prev, left = 0.0, 0, n_dec
        for c in sorted(ctxs):
            t += (c - prev) * max(lone, m["k_ctx"] * left)
            prev, left = c, left - 1
        return t / 1000.0
    if how not in ("phase", "fluid"):
        raise ValueError(f"unknown kv_combine {how!r}; known: {KV_COMBINE}")
    s = dmax if n_dec <= 1 else min(dmax, max(0.0, (dctx - dmax) / (n_dec - 1)))
    both = max(m["k_ctx"] * n_dec * s, m["k_tail"] * s / splits)
    alone = max(m["k_ctx"], m["k_tail"] / splits) * (dmax - s)
    return (both + alone) / 1000.0


def step_ms(m: dict, n_dec: int, dctx: int, pt: int, attn: float, npf: int, dmax: int | None = None,
            attn_self: float | None = None, ctxs=None, context_max: int | None = None) -> float:
    """Predict one scheduled dense batch in milliseconds; no tier-copy cost is included."""
    from serving_sim.engine.validity import note
    context_limit = m.get('measured_context_limit', 131072)
    if (context_max is not None and context_max > context_limit) or (n_dec and ((dmax or 0) > context_limit or dctx / n_dec > context_limit)) or (pt and attn / pt > context_limit):
        note(f'dense step context exceeds measured {context_limit}: continue fitted formula')
    if m["form"] == "e3":
        kvread = 0.0
        if n_dec:
            if dmax is None:
                raise ValueError("step form e3 needs the batch's longest decode context (dmax)")
            if npf:
                ctxs = None             # fluid: a prefill-bearing step reads by phase (module docstring)
            elif ctxs is None and m.get("kv_combine") == "fluid":
                raise ValueError("kv_combine 'fluid' needs a decode-only step's decode contexts (ctxs)")
            kvread = kvread_ms(m, n_dec, dctx, dmax, xqa_splits(m, decode_launch_size(m, n_dec, npf)), ctxs)
        if npf:
            short = math.exp(-(pt / npf) / m["m_short_p0"])
            ms = (m["m0"] + m["m_tok"] * pt + (m["m_attn"] + m["m_short"] * short) * attn / 1e6
                  + m["c_req"] * n_dec + kvread)
            if "m_attn_self" in m:
                ms += m["m_attn_self"] * (pt * pt / (2.0 * npf) if attn_self is None else attn_self) / 1e6
            return ms * m.get("scale_pf", 1.0)
        return (m["d0"] + m["c_req"] * n_dec + kvread) * m.get("scale_dec", 1.0)
    if m["form"] == "mixed":
        # once a prefill is in the batch the decode tokens go through the mixed-batch attention path, with its own
        # (higher) cost per context token
        if npf:
            return (m["m0"] + m["m_mix"] * (n_dec > 0) + m["m_tok"] * pt + m["m_attn"] * attn / 1e6
                    + m["m_dctx"] * dctx / 1000.0) * m.get("scale_pf", 1.0)
        return (m["d0"] + m["d_ctx"] * dctx / 1000.0) * m.get("scale_dec", 1.0)
    if m["form"] != "additive":
        raise ValueError(f"unknown step form {m['form']!r}; known: {FORMS}")
    ms = (m["c0"] + m["c_dec"] * n_dec + m["c_dctx_k"] * dctx / 1000.0) * m.get("scale_dec", 1.0)
    if npf:
        ms += (m["pf0"] + m["pf_tok"] * pt + m["pf_attn"] * attn / 1e6) * m.get("scale_pf", 1.0)
    return ms


def noise_factor(rng: random.Random, m: dict, npf: int) -> float:
    """One step's multiplicative noise: the fitted model's own residual spread (a replicate, not a correction)."""
    return max(0.2, 1.0 + rng.gauss(0.0, m["step_noise_pf"] if npf else m["step_noise_dec"]))
