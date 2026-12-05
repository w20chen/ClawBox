"""The prefill -> decode flow of the PD router (routers/dynamo.py).

A routed call r that goes to a prefill engine P is split: its prefill leg q (call.Call.leg: the same prompt, one
output token, kind 'prefill') is submitted to P; when q finishes there, P's response reaches the router pd_hop_s
later (P response -> router -> D dispatch, a READING), with P's kv_transfer_params. The router picks D and the
params D gets (P's, for D's NIXL pull of q's blocks), then r is submitted to D
as 'decode'. P frees q's blocks when D's read is done or at once without NIXL (the engines' connector side).
"""
from __future__ import annotations


def start_prefill(front, p, r) -> None:
    """Send r's prompt to prefill engine p as its leg."""
    sim = front.sim
    sim.uid += 1
    q = r.leg(sim.uid, sim.t)
    p.submit(q, "prefill")


def on_leg_finish(front, q, kv_transfer_params) -> None:
    """q's prefill finished on P: its response reaches the router pd_hop_s later."""
    sim = front.sim
    sim.push(sim.t + sim.cfg["pd_hop_s"], "call", lambda: on_p_done(front, q, kv_transfer_params))


def on_p_done(front, q, kv_transfer_params) -> None:
    """q's response reached the router: submit the call to the router's D, also when the client has gone in the
    meantime (Dynamo 1.5.0 lib/llm/src/kv_router/prefill_router/mod.rs:548-558: decode routing proceeds so the KV
    transfer is not orphaned)."""
    r = q.parent
    r.d_wait = front.sim.t
    routed = front.decode_engine(r, q, kv_transfer_params)
    d, params = routed
    r.engine_arrival = front.sim.t
    d.submit(r, "decode", params)
    if r.aborted:                         # its response stream ends at once on the stopped context
        front.release_booking(d, r)
