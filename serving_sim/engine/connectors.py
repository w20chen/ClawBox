"""CPU worker-side stand-ins for native vLLM Offloading and NIXL connectors. Scheduler decisions and connector metadata are native; physical bytes/rates determine completion times."""
from __future__ import annotations

from serving_sim.engine import links


class Offloading:
    def __init__(self, card, sm: dict, v):
        self.card, self.sm = card, sm
        self.e = card.engine
        self.job_t: dict = {}                         # submitted job -> completion (None: not on the link yet)
        self.load_jobs: dict = {}                     # load job -> request id
        self.unsubmitted: list = []                   # (job, entry, ready_t): stores deferred to the next launch

    def handle_preemptions(self, meta, t: float) -> set:
        """offloading/worker.py:292-317: the flushed stores and the previous batch's stores are submitted now; the
        engine thread waits for the flushed jobs (gpu_worker.py:706-710) not yet done."""
        flush = meta.jobs_to_flush or set()
        for jid in flush:
            entry = meta.store_jobs.pop(jid, None)
            if entry is not None:
                self.unsubmitted.append((jid, entry, self.e.gpu_free))
        for jid, entry, ready in self.unsubmitted:
            self._submit(jid, entry, True, max(t, ready))
        self.unsubmitted = []
        return {jid for jid in flush if jid in self.job_t and (self.job_t[jid] is None or self.job_t[jid] > t)}

    def start_load_kv(self, meta, t: float) -> float:
        for jid, entry in meta.load_jobs.items():
            self.load_jobs[jid] = entry.req_id
            self._submit(jid, entry, False, max(t, self.e.gpu_free))
        return t

    def forward_end(self, meta, t: float, noise: float) -> float:
        return 0.0

    def after_forward(self, meta, t_end: float) -> None:
        self.unsubmitted = [(jid, entry, t_end) for jid, entry in meta.store_jobs.items()]

    def _submit(self, jid: int, entry, store: bool, start: float) -> None:
        """One transfer job on the card's link (store egress, load ingress). It enters the link queue at `start`, when
        its stream has passed the GPU work queued before it (an event even at the current time, so jobs enter in
        submission order)."""
        e, card = self.e, self.card
        if e.e.get("cache_layout") == "hybrid":
            from serving_sim.engine.hybrid_transfers import offload_bytes
            nbytes = offload_bytes(e, entry.src_spec if store else entry.dst_spec)
        else:
            nbytes = len(entry.src_spec.block_ids if store else entry.dst_spec.block_ids) * e.B * e.kvb
        rate, lat = (self.sm["tier_store_rate"], self.sm["tier_store_lat_s"]) if store else \
            (self.sm["tier_load_rate"], self.sm["tier_load_lat_s"])
        e.st["tier_store_bytes" if store else "tier_load_bytes"] += nbytes
        self.job_t[jid] = None

        def enter():
            self.job_t[jid] = xfer(e.sim, card if store else None, None if store else card, nbytes, rate, lat,
                                   lambda: self._job_done(jid))
        e.sim.push(start, "call", enter)

    def _job_done(self, jid: int) -> None:
        del self.job_t[jid]
        card = self.card
        card.jobs_done.append(jid)
        rid = self.load_jobs.pop(jid, None)
        if rid is not None:
            card.recvd.add(rid)
        self.e.completed()
        self.e.copy_done(jid)


class NixlPull:
    def __init__(self, card, sm: dict, v):
        self.card = card
        self.e = card.engine
        self.lease_s = v.lease_s()                    # P: the scheduler side's kv_lease_duration
        self.leases: dict = {}                        # P: request id -> lease deadline, until sent or expired
        self.renewed: set = set()                     # P: leases a D holds
        self.expired: set = set()                     # P: leases that ended with no D holding them
        self.late: set = set()                        # P: expired leases a D took afterwards
        if card.role == "D":                          # NIXL read posting (engine_real's module docstring)
            self.n_layers = v.n_layers
            self.post = sm["nixl_post"]               # KeyError: the stack has no measured post cost
            if self.post.get("form") != "prompt_tokens_mean_lookup":
                self.post_a, self.post_b = self.post["a_s"], self.post["b_s_per_descriptor"]

    def handle_preemptions(self, meta, t: float) -> set:
        return set()

    def forward_end(self, meta, t: float, noise: float) -> float:
        return 0.0

    def after_forward(self, meta, t_end: float) -> None:
        pass

    def start_load_kv(self, meta, t: float) -> float:
        """D posts its reads one after another from t (pull_worker.py:225-335); the end of the last post."""
        for rid, m in meta.reqs_to_recv.items():
            t = self._read(rid, m, t)
        return t

    def _read(self, rid: str, meta, t: float) -> float:
        """A READ posted at `t` of the blocks the scheduler side listed from the P card in the remote params
        (pull_scheduler update_state_after_alloc: only D's newly allocated, unhashed blocks); returns the end of the
        post. An empty list only notifies P (a full local hit, or an abort before allocation: request_finished
        :210-221). The read enters the link when its post starts and completes no earlier than the post's end."""
        e = self.e
        sim = e.sim
        p = self.card.registry[meta.remote.engine_id]
        prid = meta.remote.request_id
        n_blocks = sum(len(g) for g in meta.local_block_ids)
        cfg = sim.cfg
        if not n_blocks:
            sim.push(t + cfg["nixl_lat_s"], "call", lambda: p.nixl.sent(prid))
            if getattr(meta, "awaiting_kvs", False):  # vLLM 0.31: a parked request with nothing to pull is reported
                self.card.recvd.add(rid)              # received (pull_worker.py:466-473); 0.28 has no such field
            return t
        # descriptors: one per (layer, block), the remote list end-trimmed to D's (base_worker.py
        # _apply_prefix_caching, _compute_desc_ids); NIXL merges a layer's adjacent ones (engine_real's docstring)
        runs = 0
        for loc, rem in zip(meta.local_block_ids, meta.remote.block_ids):
            rem = rem[len(rem) - len(loc):]
            runs += sum(1 for i in range(len(loc)) if i == 0 or loc[i] != loc[i - 1] + 1 or rem[i] != rem[i - 1] + 1)
        desc = self.n_layers * runs
        nbytes = n_blocks * e.B * e.kvb
        nixl_tokens = n_blocks * e.B
        if e.e.get("cache_layout") == "hybrid":
            from serving_sim.engine.hybrid_transfers import nixl_cost
            nbytes, desc, nixl_tokens = nixl_cost(e, meta)
        if self.post.get("form") == "prompt_tokens_mean_lookup":
            from serving_sim.engine.hybrid_transfers import nixl_post_seconds
            end = t + nixl_post_seconds(self.post, e.reqs[rid].P)
        else:
            end = t + self.post_a + self.post_b * desc
        e.st["nixl_bytes"] += nbytes
        e.st["nixl_reads"] += 1
        e.st["nixl_descriptors"] += desc
        e.st["nixl_post_s"] += end - t
        r = e.reqs.get(rid)
        if r is not None:
            r.nixl_tokens = nixl_tokens

        def done():
            if sim.t < end:
                sim.push(end, "call", lambda: self._read_done(rid, p, prid))
            else:
                self._read_done(rid, p, prid)

        def read():
            xfer(sim, p, self.card, nbytes, cfg["nixl_rate"], cfg["nixl_lat_s"], done)
        if t > sim.t:                                 # a later post in this launch, or a launch delayed by real_cpu_factor
            sim.push(t, "call", read)
        else:
            read()
        return end

    def _read_done(self, rid: str, p, prid: str) -> None:
        self.card.recvd.add(rid)
        p.nixl.sent(prid)
        self.e.completed()

    # -- P's side --------------------------------------------------------------------------------------------------
    def lease(self, rid: str) -> None:
        """P's request finished with its blocks held for a D (request_finished: delay_free_blocks): its lease runs
        to now + kv_lease_duration (the scheduler side's own deadline), when P's wake checks it."""
        e = self.e
        deadline = e.sim.t + self.lease_s
        self.leases[rid] = deadline
        e.sim.push(deadline, "call", lambda: self._expire(rid))

    def renew(self, rid: str) -> None:
        """A D took the request (its scheduler heartbeats renew the lease until D reads or notifies). A prefill
        that held no blocks (a prompt shorter than one block: nothing delayed) has no lease to renew."""
        if rid in self.expired:
            self.late.add(rid)
            return
        if rid in self.leases:
            self.renewed.add(rid)

    def _expire(self, rid: str) -> None:
        if rid in self.leases and rid not in self.renewed:
            self.sent(rid)
            self.expired.add(rid)

    def sent(self, rid: str) -> None:
        """D's read of rid's blocks is done or D notified: the worker reports it finished sending (once: a D's
        notification after the lease expired is ignored)."""
        if rid in self.expired:
            return
        self.leases.pop(rid, None)
        self.renewed.discard(rid)
        self.card.sent.add(rid)
        self.e.completed()


def xfer(sim, src, dst, nbytes: float, rate: float, lat: float, cb) -> float:
    """links.xfer entered now, returning the completion time (its arithmetic, read from the link state it sets)."""
    links.xfer(sim, src, dst, nbytes, rate, lat, cb)
    return src.egress_free if src is not None else dst.ingress_free


STANDINS = {"OffloadingConnector": Offloading, "NixlConnector": NixlPull}
