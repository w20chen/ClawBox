"""KV census: where each card's KV blocks are, what owns them, which other card holds the same content, and why a
prefill missed. On by default (every DEFAULT_S virtual seconds) on a layout of real vLLM cards it covers; switch
`kv_census_s` (SWITCHES) sets the period, 0 turns it off. It only reads vLLM state: on or off, a run's results are the
same (calls gain the pf_* columns, the run a census frame).

Runs on a layout of real vLLM cards (engine_real.RealEngine, 0.28.0 or 0.31.0) and reads their state only, never
writes it: the BlockPool (blocks, ref counts, prefix-cache map), the KV cache manager's request -> blocks map, the
requests' status, and the OffloadingConnector's CPU manager (its cache policy's key -> chunk map).

Block identity: vLLM's BlockHashWithGroupId (the chained block hash + the 4-byte group id). Every card in one process
hashes with the same function (the stack's prefix_caching_hash_algo) from the same NONE_HASH (a module global that
hash_block_tokens reads at call time, kv_cache_utils.py:709 on 0.31, so the last init_none_hash of the build serves
every card) at the same block size, so equal hashes mean equal content across cards (`_check_hashes`). The CPU tier's
OffloadKey is the block hash + the 4-byte group index (kv_offload/base.py make_offload_key), with one GPU block per
chunk when the tier's capacity in chunks equals the card's tier_blocks (checked), so it compares with the GPU key as
bytes.

1. The census (`sample`, every kv_census_s virtual seconds, frame `census`, one row per card and sample): the card's
   usable blocks (all but the null block) split into
     decode        in use by a running request past its prompt (on P: a prefill leg sampling its one output token)
     prefill       in use by a running request still in its prompt
     wait_remote   in use by a request WAITING_FOR_REMOTE_KVS (D: the NIXL read; any card: an async tier load)
     held          in use by a finished request whose blocks the connector holds (P: delay_free_blocks until D
                   pulled them, nixl/pull_scheduler.py)
     waiting       in use by a waiting or preempted request (e.g. 0.31's KV-holding waiting queue)
     deferred      in use, in the scheduler's deferred_frees: blocks a finished or preempted request gave back while an
                   in-flight step may still write them (async scheduling), returned to the pool after that step
     other_inuse   in use, none of the above
     cached        free, still carrying a prefix hash (evictable prefix cache)
     free_empty    free, no hash
   A block shared by several requests counts once, under the first of the order above. `usage` is the pool's own
   get_usage(). Duplication: of the card's hashed blocks in use (`dup_inuse_*`) and cached (`dup_cached_*`), how
   many have a hash present in the HBM (in use or cached) of at least one other card of role P, D, A, or any.
   CPU tier: `tier_capacity` chunks, `tier_entries` keys (stored or being stored), `tier_dup_own` of them also in
   this card's HBM, `tier_dup_*` also in another card's HBM or tier, by role. `node_distinct_hbm`: distinct hashes in
   all cards' HBM at the sample (repeated on each row of the sample).
2. The prefill decomposition (`on_schedule`, at a request's first schedule on a card, for aggregated calls, P's
   prefill legs and D's local (bypassed) prefills; not for D's decodes): the prompt's P tokens split into
     hbm           this card's prefix-cache hit (vLLM's num_local_cached_tokens)
     tier          loaded by the card's connector (num_cached_tokens - local: the CPU tier)
     here          missed full blocks present on this card (HBM beyond the request's own blocks, or stored in its
                   tier) but not used: their prefix chain was broken, or vLLM's recompute of the last block of a fully
                   cached prompt
     routing_hbm_same    missed full blocks present in the HBM of another card of this card's role
     routing_hbm_other   missed full blocks present in HBM only on cards of another role (P <-> D)
     routing_tier_same   missed full blocks in no other card's HBM, but in the CPU tier of another card of this role
     routing_tier_other  missed full blocks in no other card's HBM, in CPU tiers only on cards of another role
                         (on an all-aggregated layout every other card has the same role, so *_other stay 0)
     capacity      missed full blocks in no cache now, but in the prompt of an earlier prefill (evicted everywhere)
     cold          missed full blocks never seen, and the partial last block (per-call tokens by construction,
                   call.prompt_tokens)
   "Present" is the prefix-cache map's view at that instant: a block allocated for a prefill still in flight on the
   other card counts as present. The classes sum to P; hbm + tier is vLLM's usage cached_tokens (calls column
   cached_prompt_tokens / local_hit for the card that prefilled).
"""
from __future__ import annotations

from collections import Counter

import numpy as np

from serving_sim.core.tables import from_rows

SWITCHES = {
    "kv_census_s": "KV census (kvcensus.py): sample every card's HBM / CPU-tier composition and cross-card "
                   "duplication every this many virtual seconds (frame census) and decompose every prefill's prompt "
                   "tokens by where its blocks were (calls columns pf_*); real vLLM cards on a layout; default DEFAULT_S there, 0 off",
}

ROLES = ("P", "D", "A")
STATES = ("decode", "prefill", "wait_remote", "held", "waiting", "deferred", "other_inuse", "cached", "free_empty")
CLASSES = ("hbm", "tier", "here", "routing_hbm_same", "routing_hbm_other", "routing_tier_same", "routing_tier_other",
           "capacity", "cold")
COLUMNS = ["t_s", "engine", "role", "total", *STATES, "usage",
           *(f"dup_inuse_{r}" for r in (*ROLES, "any")), *(f"dup_cached_{r}" for r in (*ROLES, "any")),
           "tier_capacity", "tier_entries", "tier_dup_own", *(f"tier_dup_{r}" for r in (*ROLES, "any")),
           "node_distinct_hbm"]
# the CPU cache policy's key -> chunk map and the manager's capacity, per vLLM version (kv_offload/cpu)
TIER_ATTRS = {"0.31.0": ("chunks", "_num_chunks"), "0.28.0": ("blocks", "_num_blocks")}
_GROUP0 = (0).to_bytes(4, "big")                 # group id / index 0, as both key formats append it


DEFAULT_S = 10.0


def covered(cfg: dict) -> bool:
    """A layout of real vLLM cards whose version the census reads."""
    layout = cfg.get("layout") or []
    return bool(cfg.get("real_engine") and layout and all(e.get("engine_version") in TIER_ATTRS for e in layout))


def period(cfg: dict) -> float | None:
    """The run's census period: kv_census_s if set (0: off), else DEFAULT_S on a covered layout, else off."""
    if "kv_census_s" in cfg:
        return float(cfg["kv_census_s"]) or None
    return DEFAULT_S if covered(cfg) else None


def check(cfg: dict) -> None:
    """Refuse a run that sets kv_census_s the census cannot honour."""
    if cfg["kv_census_s"] == 0:
        return
    if not covered(cfg):
        raise ValueError(f"kv_census_s runs on a layout of real vLLM {sorted(TIER_ATTRS)} cards")
    if not cfg["kv_census_s"] > 0:
        raise ValueError(f"kv_census_s must be > 0 (or 0: off), got {cfg['kv_census_s']!r}")


class Census:
    """The census of one run (module docstring); `sim.engines` is read at the first sample or prefill."""

    def __init__(self, sim):
        self.sim = sim
        self.period = period(sim.cfg)
        self.next_t = 0.0
        self.rows: list = []
        self.seen: set = set()                   # hashes of the full prompt blocks of every classified prefill
        self.calls: dict = {}                    # call uid -> (engine idx, CLASSES token counts)
        self.cards = None

    # -- the cards ---------------------------------------------------------------------------------------------
    def _bind(self) -> None:
        from vllm.v1.request import RequestStatus
        self.status = RequestStatus
        cards = []
        for e in self.sim.engines:
            s = e.v.sched
            pool = s.kv_cache_manager.block_pool
            mgr = s.kv_cache_manager.coordinator.single_type_managers
            if len(mgr) != 1:
                raise ValueError(f"engine {e.idx}: {len(mgr)} KV cache groups, the census reads one")
            entries, cap = _tier(e)
            if entries is not None and cap != e.e["tier_blocks"]:
                raise ValueError(f"engine {e.idx}: CPU tier of {cap} chunks for {e.e['tier_blocks']} blocks: a chunk "
                                 "is not one GPU block, so tier keys do not compare with GPU block keys")
            cards.append((e, pool, mgr[0].req_to_blocks, pool.cached_block_hash_to_block._cache, entries, cap))
        self.cards = cards
        self.keylen = _check_hashes([e for e, *_ in cards]) + len(_GROUP0)

    # -- the periodic census -----------------------------------------------------------------------------------
    def advance(self, t: float) -> None:
        """Called before the event at `t` is processed: one sample per period boundary up to t (the state then is
        the state at the boundary)."""
        while self.next_t <= t:
            self.sample(self.next_t)
            self.next_t += self.period

    def sample(self, t: float) -> None:
        if self.cards is None:
            self._bind()
        RS = self.status
        rank = {s: i for i, s in enumerate(STATES)}
        per = []
        for e, pool, req_blocks, hmap, entries, cap in self.cards:
            owner: dict = {}                     # block id -> lowest STATES rank among its owners
            reqs = e.v.sched.requests
            for rid, blocks in req_blocks.items():
                r = reqs.get(rid)
                if r is None:
                    k = rank["other_inuse"]
                elif r.status == RS.RUNNING:
                    k = rank["decode" if r.num_computed_tokens >= r.num_prompt_tokens else "prefill"]
                elif r.status == RS.WAITING_FOR_REMOTE_KVS:
                    k = rank["wait_remote"]
                elif RS.is_finished(r.status):
                    k = rank["held"]
                else:
                    k = rank["waiting"]
                for b in blocks:
                    if b.ref_cnt > 0 and not b.is_null and owner.get(b.block_id, 99) > k:
                        owner[b.block_id] = k
            for _, blocks in e.v.sched.deferred_frees:
                for b in blocks:
                    if b.ref_cnt > 0 and not b.is_null and owner.get(b.block_id, 99) > rank["deferred"]:
                        owner[b.block_id] = rank["deferred"]
            n = Counter()
            inuse, cached = [], []
            for b in pool.blocks:
                if b.is_null:
                    continue
                h = b.block_hash
                if b.ref_cnt > 0:
                    n[STATES[owner.get(b.block_id, rank["other_inuse"])]] += 1
                    if h is not None:
                        inuse.append(h)
                elif h is not None:
                    n["cached"] += 1
                    cached.append(h)
                else:
                    n["free_empty"] += 1
            tier = self._ints(entries) if entries is not None else np.empty(0, np.int64)
            per.append((e, pool, entries, cap, n, self._ints(inuse), self._ints(cached), tier))
        # which cards hold each hash: in HBM, and in HBM or tier (bit i = card i)
        hbm = _holders([np.concatenate([a, b]) for *_, a, b, _ in per])
        both = _holders([np.concatenate([a, b, c]) for *_, a, b, c in per])
        role_bits = {r: sum(1 << e.idx for e, *_ in per if e.role == r) for r in ROLES}
        role_bits["any"] = sum(1 << e.idx for e, *_ in per)
        for e, pool, entries, cap, n, inuse, cached, tier in per:
            me = 1 << e.idx
            row = [t, e.idx, e.role, pool.num_gpu_blocks - 1, *(n[s] for s in STATES), pool.get_usage()]
            for a in (inuse, cached):
                other = _held(hbm, a) & ~me
                row += [int(np.count_nonzero(other & role_bits[r])) for r in (*ROLES, "any")]
            if entries is None:
                row += [0, 0, 0, 0, 0, 0, 0]
            else:
                other = _held(both, tier) & ~me
                row += [cap, len(tier), int(np.count_nonzero(_held(hbm, tier) & me)),
                        *(int(np.count_nonzero(other & role_bits[r])) for r in (*ROLES, "any"))]
            row.append(len(hbm[0]))
            self.rows.append(row)

    def _ints(self, keys) -> np.ndarray:
        """The first 8 bytes of each key as an int64 (64 bits of the 256-bit hash: collisions are negligible)."""
        b = b"".join(keys)
        if len(b) % self.keylen:
            raise ValueError(f"block keys of mixed lengths (expected {self.keylen} bytes)")
        a = np.frombuffer(b, dtype=np.uint8).reshape(-1, self.keylen)[:, :8]
        return np.ascontiguousarray(a).view(np.int64).ravel()

    # -- the prefill decomposition -----------------------------------------------------------------------------
    def on_schedule(self, engine, call, rid: str) -> None:
        """A request's first schedule on `engine` (engine_real._at_schedule): decompose its prompt (module
        docstring) unless it is D's decode of a P prefill."""
        if call.kind == "decode":
            return
        if self.cards is None:
            self._bind()
        B = engine.B
        req = engine.v.sched.requests[rid]
        P = req.num_prompt_tokens
        local, cached = engine.v.prefill_stats(rid)
        keys = [h + _GROUP0 for h in req.block_hashes[:P // B]]
        own = {b.block_id for b in self.cards[engine.idx][2].get(rid, ())}
        n = dict.fromkeys(CLASSES, 0)
        n["hbm"], n["tier"] = local, cached - local
        nfull = len(keys)
        for j in range(cached // B, nfull):
            tok = (j + 1) * B - max(j * B, cached)
            k = keys[j]
            n[self._where(engine.idx, k, own)] += tok
        n["cold"] += P - max(nfull * B, cached)          # the partial last block
        self.seen.update(keys)
        self.calls[call.uid] = (engine.idx, *(n[c] for c in CLASSES))

    def _where(self, idx: int, k: bytes, own: set) -> str:
        e, _, _, hmap, entries, _ = self.cards[idx]
        v = hmap.get(k)
        # this card's tier counts only stored chunks: at the first schedule its pending stores are mostly the
        # request's own just-scheduled blocks (prepared in this schedule's connector metadata)
        c = entries.get(k) if entries is not None else None
        if (v is not None and any(i not in own for i in _block_ids(v))) or (c is not None and c.is_ready):
            return "here"
        hbm, tier = set(), set()                 # "same" / "other": the holders' role against this card's
        for e2, _, _, hmap2, entries2, _ in self.cards:
            if e2 is e:
                continue
            side = "same" if e2.role == e.role else "other"
            if k in hmap2:
                hbm.add(side)
            elif entries2 is not None and k in entries2:
                tier.add(side)
        for where, sides in (("hbm", hbm), ("tier", tier)):
            if sides:
                return f"routing_{where}_{'same' if 'same' in sides else 'other'}"
        return "capacity" if k in self.seen else "cold"

    # -- results -----------------------------------------------------------------------------------------------
    def call_columns(self, r) -> dict:
        """The calls-table columns of call `r`: the decomposition of the prefill that served it (P's leg, else the
        call itself), None where no prefill was scheduled."""
        q = r.p_req
        x = self.calls.get(q.uid if q is not None and q.uid in self.calls else r.uid)
        if x is None:
            return dict(pf_engine=None, **{f"pf_{c}_tokens": None for c in CLASSES})
        return dict(pf_engine=x[0], **{f"pf_{c}_tokens": v for c, v in zip(CLASSES, x[1:])})

    def frames(self) -> dict:
        return dict(census=from_rows(self.rows, COLUMNS))


def _holders(arrays: list) -> tuple:
    """(sorted distinct keys, int64 bitmask of the cards holding each) of per-card key arrays (card i: bit i)."""
    keys = np.concatenate(arrays)
    if not len(keys):
        return keys, keys
    bits = np.concatenate([np.full(len(a), 1 << i, np.int64) for i, a in enumerate(arrays)])
    o = np.argsort(keys, kind="stable")
    keys, bits = keys[o], bits[o]
    first = np.flatnonzero(np.r_[True, keys[1:] != keys[:-1]])
    return keys[first], np.bitwise_or.reduceat(bits, first)


def _held(holders: tuple, a: np.ndarray) -> np.ndarray:
    """The holder bitmask of each key in `a` (0 for a key no card holds)."""
    keys, bits = holders
    if not len(keys):
        return np.zeros(len(a), np.int64)
    i = np.searchsorted(keys, a).clip(max=len(keys) - 1)
    return np.where(keys[i] == a, bits[i], 0)


def _block_ids(v) -> list:
    """The block ids of one BlockHashToBlockMap entry (a block, or a dict of them)."""
    return list(v) if isinstance(v, dict) else [v.block_id]


def _tier(e) -> tuple:
    """(key -> chunk map, capacity in chunks) of the card's CPU tier, or (None, 0) without one."""
    c = e.v.sched.connector
    for part in (getattr(c, "_connectors", None) or [c]) if c is not None else []:
        cs = getattr(part, "connector_scheduler", None)
        mgr = getattr(cs, "manager", None)
        if mgr is not None and hasattr(mgr, "_policy"):
            entries, cap = TIER_ATTRS[e.e["engine_version"]]
            return getattr(mgr._policy, entries), getattr(mgr, cap)
    return None, 0


def _check_hashes(engines: list) -> int:
    """Equal tokens hash equal on every card (module docstring): each card's own request block hasher on one token
    sequence of three blocks. Returns the hash length in bytes."""
    from vllm.sampling_params import SamplingParams
    from vllm.v1.request import Request
    B = engines[0].B
    toks = [7] * B + [11] * B + [13] * B
    got = set()
    for e in engines:
        r = Request("kvcensus-probe", toks, SamplingParams(max_tokens=1), None, block_hasher=e.v.hasher)
        got.add(tuple(r.block_hashes))
    if len(got) != 1 or len(next(iter(got))) != 3:
        raise AssertionError(f"block hashes differ across cards ({len(got)} distinct hash chains)")
    return len(next(iter(got))[0])


class HybridCensus:
    """Read native hybrid groups in bytes; prefix hits are the scheduler's resumable checkpoint hits.

    Unlike the legacy token census, a full-attention page alone is never labelled a usable prefix. Native
    prefill_stats includes the group intersection enforced by MambaManager. Group page bytes are physical,
    including padding; group counts share the common allocator and are not separate capacity budgets.
    """
    def __init__(self, sim):
        self.sim = sim
        self.period = period(sim.cfg)
        self.next_t = 0.0
        self.rows: list[dict] = []
        self.calls: dict = {}

    def advance(self, t: float) -> None:
        from serving_sim.engine.hybrid import group_pages
        while self.next_t <= t:
            for e in self.sim.engines:
                for g in group_pages(e.v.sched):
                    self.rows.append(dict(t_s=self.next_t, engine=e.idx, role=e.role, **g))
            self.next_t += self.period

    def on_schedule(self, engine, call, rid: str) -> None:
        from serving_sim.engine.hybrid import group_pages
        local, cached = engine.v.prefill_stats(rid)
        groups = group_pages(engine.v.sched, rid)
        full = sum(g["bytes"] for g in groups if g["kind"] == "FullAttentionSpec")
        state = sum(g["bytes"] for g in groups if g["kind"] == "MambaSpec")
        self.calls[call.uid] = dict(pf_engine=engine.idx, pf_hbm_tokens=local, pf_tier_tokens=cached - local,
                                    resumable_prefix_tokens=local, full_attention_bytes=full, linear_state_bytes=state)

    def call_columns(self, call) -> dict:
        parent = call.p_req
        uid = parent.uid if parent is not None and parent.uid in self.calls else call.uid
        return self.calls.get(uid, dict(pf_engine=None, pf_hbm_tokens=None, pf_tier_tokens=None,
                                       resumable_prefix_tokens=None, full_attention_bytes=None, linear_state_bytes=None))

    def frames(self) -> dict:
        from serving_sim.core.tables import from_records
        return dict(hybrid_census=from_records(self.rows))
