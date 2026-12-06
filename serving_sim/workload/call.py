"""Client-owned call identity, prefix keys and native execution/delivery observations.

PD adds a prefill leg with the same prompt and logical request identity; the parent
continues on decode. Prompt block identities are encoded into synthetic ids only for
native scheduler hashing, never passed to a model runner.
"""
from __future__ import annotations

from serving_sim.workload.workload import block_keys
from serving_sim.workload.workload import PromptState
import numpy as np

TAIL_BASE = 1 << 40       # partial-tail tokens: TAIL_BASE + uid; outputs: OUT_BASE + uid
OUT_BASE = 1 << 41
KEY_LO = 1 << 31


class Call:
    """One LLM call (module docstring)."""
    __slots__ = ("uid", "job", "session", "step", "pkeys", "whole", "P", "O", "func", "is_last_step", "continuum",
                 "chars", "before_prior_done", "request_id",
                 "t_send", "arrival", "engine_arrival", "router_hold", "engine", "kind", "aborted",
                 "n_out", "first_token", "last_out", "finish", "num_cached", "first_sched", "n_preempt", "preempt_t",
                 "reasoning_output_tokens", "first_visible_token",
                 "preempt_wait", "local_hit", "nixl_tokens", "tier_tokens",
                 "pk", "p_req", "parent", "bypass", "d_wait", "final", "rejected", "history_tokens",
                 "collaboration_planned", "collaboration_counterfactual", "collaboration_returned")

    def __init__(self, uid: int, job: str, session, step: int, pkeys, whole, P: int, O: int, func, t_send: float,
                 engine_arrival: float, chars: int | None = None, reasoning_output_tokens: int | None = None):
        self.uid = uid
        self.job = job
        self.session = session
        self.step = step
        self.pkeys = pkeys
        self.whole = whole
        self.P = P
        self.O = O
        self.func = func
        self.is_last_step = False
        self.continuum = None
        self.collaboration_planned = None
        self.collaboration_counterfactual = None
        self.collaboration_returned = False
        self.chars = chars
        self.before_prior_done = False
        self.request_id = f"{job}:{step}"
        self.t_send = t_send
        self.arrival = t_send
        self.engine_arrival = engine_arrival
        self.router_hold = 0.0
        self.engine = None
        self.kind = "agg"                   # until a front submits it otherwise
        self.aborted = False
        self.n_out = 0
        self.first_token = None
        if reasoning_output_tokens is not None and not 0 <= reasoning_output_tokens <= O:
            raise ValueError("reasoning_output_tokens must be between zero and output length")
        self.reasoning_output_tokens = reasoning_output_tokens
        self.first_visible_token = None
        self.last_out = t_send
        self.finish = None
        self.num_cached = -1
        self.first_sched = None
        self.n_preempt = 0
        self.preempt_t = None
        self.preempt_wait = 0.0
        self.local_hit = -1
        self.nixl_tokens = 0
        self.tier_tokens = 0
        self.pk = None
        self.p_req = None
        self.parent = None
        self.bypass = False
        self.d_wait = None
        self.final = False
        self.rejected = False
        self.history_tokens = 0             # tokens kv_pool/history.py seeds into the pool at send

    def keys(self, B: int) -> list:
        """The prompt's block keys; answered calls recreate released keys on demand."""
        if self.pk is None:
            if self.pkeys is None:
                keys, whole, length = self.engine.sim.wl.prompt(self.session.task, self.step, self.session.salt)
                if whole != self.whole or length != self.P:
                    raise RuntimeError('recreated prompt identity differs from the answered call')
                self.pkeys = keys
            self.pk = block_keys(self.pkeys, B)
        return self.pk

    def leg(self, uid: int, t: float) -> "Call":
        """The prefill leg of this call, sent at t: the same prompt, one output token."""
        q = Call(uid, self.job, self.session, self.step, self.pkeys, self.whole, self.P, 1, None, self.t_send, t)
        q.pk = self.pk
        q.continuum = self.continuum               # Dynamo's prefill request is a clone with its annotations
        q.request_id = self.request_id
        q.final = self.final
        q.parent = self
        self.p_req = q
        return q


def prompt_tokens(pk, P: int, B: int, uid: int, state: PromptState | None = None) -> list[int]:
    """Token ids whose B-token block hashes are equal exactly when the block keys `pk` are (module docstring)."""
    if state is not None:
        count = P // B
        keys = np.asarray(pk[:count], dtype=np.uint64)
        headers = np.empty((count, 2), dtype=np.uint64)
        reuse = 0
        if state.token_block == B and state.token_keys is not None:
            limit = min(count, len(state.token_keys))
            changed = np.flatnonzero(keys[:limit] != state.token_keys[:limit])
            reuse = int(changed[0]) if len(changed) else limit
            headers[:reuse] = state.token_headers[:reuse]
        headers[reuse:, 0] = keys[reuse:] & np.uint64(KEY_LO - 1)
        headers[reuse:, 1] = keys[reuse:] >> np.uint64(31)
        ids = np.zeros(P, dtype=np.uint64)
        ids[:count * B].reshape(count, B)[:, :2] = headers
        ids[count * B:] = TAIL_BASE + uid
        state.token_block, state.token_keys, state.token_headers = B, keys, headers
        state.token_reused = reuse
        return ids.tolist()
    toks: list[int] = []
    pad = [0] * (B - 2)
    for k in pk[:P // B]:
        k = int(k)
        toks.append(k & (KEY_LO - 1))
        toks.append(k >> 31)
        toks.extend(pad)
    toks.extend([TAIL_BASE + uid] * (P - len(toks)))
    return toks


def block_key(tokens) -> object:
    """The simulator's key of one block from its synthesized tokens; a tail or output block gets a key no prompt has."""
    t0 = tokens[0]
    if t0 >= KEY_LO:
        return ("o", t0, tokens[-1])
    return t0 | (tokens[1] << 31)
