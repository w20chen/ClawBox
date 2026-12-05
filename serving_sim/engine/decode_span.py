"""Plan ordinary decode spans and materialize native state before any observer.

Every completion retains its original heap event. During a span these events only
deliver token counts and advance the planned cursor. Native request updates, batch
objects and column logs are materialized together before a card/request observer runs.
Another card's engine step is not an observer: it reads and writes only its own card's
scheduler, connector worker, step log and signal emitter, and a span holds no Mooncake
transfer, KV event or connector queue (_start). The native generator remains suspended at
its oldest-batch wait throughout.
"""
from __future__ import annotations

import copy
import os
from collections import deque
from typing import Any

from serving_sim.engine.validity import current
from serving_sim.workload.call import OUT_BASE


class DecodeSpan:
    """One card's exact decode span; on by default, with off/verify controls."""

    def __init__(self, engine: Any):
        self.e = engine
        self.mode = os.environ.get('SERVING_SIM_DECODE_SPAN', engine.v.decode_fast.mode)
        if self.mode not in ('off', 'on', 'verify'):
            raise ValueError('SERVING_SIM_DECODE_SPAN must be off, on or verify')
        self.active = False
        self.anchor = None
        self.spans = self.steps = 0

    def _start(self) -> bool:
        e, v = self.e, self.e.v
        s, fast = v.sched, v.decode_fast
        if (not e.awaiting_result or e.noise is not None or e.sim.census is not None
                or e.sm['form'] != 'hybrid_op'
                or len(e.gpu) != 2 or e.qsize != 2 or e.inbox or e.aborts or e.releases
                or e.flush_wait or e.abort_at_first or e.card.recvd or e.card.sent or e.card.jobs_done):
            return False
        requests = fast._requests()
        if not requests or any(r.spec_decode_metrics is not None for r in requests):
            return False
        ids = [r.request_id for r in requests]
        width = 1 + s.num_spec_tokens
        for b in e.gpu:
            if (not fast._safe_template(b.out) or b.sample != ids or b.reported
                    or list(b.out.num_scheduled_tokens) != ids
                    or any(n != width for n in b.out.num_scheduled_tokens.values())
                    or any(vars(b.report).values()) or b.noise != 1.0):
                return False
        conn = s.connector
        cs = conn.connector_scheduler
        part = e.card.parts[0]
        worker = part.w
        # Cooperative transfers only change these queues in heap callbacks. Such
        # callbacks flush spans before running; already queued reports stay native.
        if (cs.save_decode_cache or cs.load_specs or cs._finished_partial_tail_metas
                or not set(cs._unfinished_requests) <= set(ids)
                or conn._kv_cache_events is not None
                or s.kv_cache_manager.block_pool.kv_event_queue
                or worker.finished_store_req or not worker.kv_connector_stats.is_empty()
                or (worker.kv_send_thread is not None and worker.kv_send_thread._completed_saves)
                or any(th.finished_requests or th._failed_requests or th._invalid_block_ids
                       for th in worker.kv_recv_threads)):
            return False
        if (self.anchor is not None and self.index < self.limit
                and all(a is b for a, b in zip(e.gpu, self.anchor))
                and len(requests) == len(self.requests)
                and all(a is b for a, b in zip(requests, self.requests))):
            self.active = True
            return True
        margin = 4 * width + s.num_lookahead_tokens
        length = min(min((s.block_size - r.num_computed_tokens % s.block_size - margin - 1) // width,
                         (r.max_tokens - r.num_output_tokens - margin - 1) // width,
                         (s.max_model_len - r.num_computed_tokens - margin - 1) // width)
                     for r in requests)
        calls = [e.reqs[rid] for rid in ids]
        for r in calls:
            if r.first_token is None or r.aborted or r.preempt_t is not None:
                return False
            if r.reasoning_output_tokens is not None and r.n_out <= r.reasoning_output_tokens:
                length = min(length, (r.reasoning_output_tokens - r.n_out) // width)
        em = getattr(s, 'request_signal_emitter', None)
        if em is not None:
            # Signals emit nothing on a routine decode step except think_end at the reasoning count
            # (request_signals.Emitter.output): stop the span before any step could reach it.
            for r in requests:
                st = em.state.get(r.request_id)
                if st is None or not st['first'] or (st['reasoning'] and not st['thinking'] and not st['ended']):
                    return False
                if st['thinking'] and not st['ended'] and st['reasoning'] is not None:
                    length = min(length, (st['reasoning'] - r.num_output_tokens - 1) // width)
        if length < 2:
            return False
        horizon = e.sim.decode_horizon()
        if e.gpu[-1].t_end >= horizon:
            return False
        self.ids, self.requests, self.calls = ids, requests, calls
        self.width, self.old = width, list(e.gpu)
        self.counts = v.counts()
        self.base = [(r.num_computed_tokens, r.num_output_tokens) for r in requests]
        self.positions = [None if v.acceptance is None else v.acceptance.pos[rid] for rid in ids]
        self.prefix, self.computed, self.ends = [], [], []
        self.limit = length
        self.index = 0
        self.applied = 0
        self.log_base = len(e.steps_log)
        self.active = True
        self.spans += 1
        return True

    def _batch_time(self, index: int) -> tuple[float, float]:
        if index < 2:
            b = self.old[index]
            return b.t_sched, b.t_end
        scheduled = self.old[index - 2].t_end if index < 4 else self.ends[index - 4]
        return scheduled, self.ends[index - 2]

    def tick(self, t: float) -> bool:
        """Consume one original completion event, preserving cross-card ordering."""
        if not self.active and not self._start():
            self._discard()
            return False
        e, i = self.e, self.index
        scheduled, end = self._batch_time(i)
        if end != t:
            raise AssertionError('decode span completion time differs from heap event')
        counts = [1 if pos is None else 1 + min(pos[0][(pos[1] + i) % len(pos[0])], self.width - 1)
                  for pos in self.positions]
        previous = self.prefix[-1] if self.prefix else [0] * len(counts)
        totals = [a + b for a, b in zip(previous, counts)]
        computed = [base[0] + total - self.width for base, total in zip(self.base, totals)]
        from serving_sim.engine.hybrid_stepmodel import scheduled_step_ms
        # Price exactly the batch launched now. Prediction mode discards its
        # warning snapshot; native execution emits warnings in its usual order.
        token = current.set({'warnings': []}) if self.mode == 'verify' else None
        try:
            ms = scheduled_step_ms(e.sm, e.v.sched, self.old[-1].out, list(zip(self.ids, computed)),
                                   decode_time=e.decode_time)
        finally:
            if token is not None:
                current.reset(token)
        start = self.ends[-1] if self.ends else self.old[-1].t_end
        self.ends.append(start + ms / 1000.0)
        self.prefix.append(totals)
        self.computed.append(computed)
        if self.mode == 'verify':
            e._resume()
            for j, r in enumerate(self.requests):
                if (r.num_computed_tokens != self.base[j][0] + totals[j]
                        or r.num_output_tokens != self.base[j][1] + totals[j]
                        or self.calls[j].n_out != r.num_output_tokens):
                    raise AssertionError('decode span request prediction differs from native state')
            if len(e.gpu) != 2 or e.gpu[-1].t_end != self.ends[i]:
                raise AssertionError('decode span launch prediction differs from native pipeline')
        else:
            deliver = getattr(e.sim, 'on_output_token', None)       # RealEngine._update's order
            for r, count in zip(self.calls, counts):
                r.n_out += count
                r.last_out = t
                if deliver is not None and r.kind != 'prefill':
                    deliver(r, count)
            e.bins[int(t // 10)] += sum(counts)
            e.st['busy_s'] += end - max(e.prev_done, scheduled)
            e.prev_done = end
            from serving_sim.engine.kv_pool.mooncake import SimEvent
            SimEvent.gpu_end = self.ends[i]
            e.sim.push(self._batch_time(i + 1)[1], 'call', e._resume)
        self.index += 1
        self.steps += 1
        if self.index == self.limit:
            self.flush()
        return True

    def flush(self) -> None:
        """Restore the exact native state and two in-flight batches at the cursor."""
        if not self.active:
            return
        self.active = False
        e, k, v = self.e, self.index, self.e.v
        if self.mode == 'verify':
            self.applied, self.anchor = k, list(e.gpu)
            if k == self.limit:
                self._discard()
            return
        s = v.sched
        totals = self.prefix[k - 1]
        previous = self.prefix[self.applied - 1] if self.applied else [0] * len(totals)
        added = [a - b for a, b in zip(totals, previous)]
        steps = k - self.applied
        s.prefill_capacity_bound = False
        s.current_step += steps
        s.kv_cache_manager.new_step_starts()
        if s.defer_block_free:
            s.sched_step_seq += steps
            s.processed_step_seq += steps
        s._spec_token_placeholders = [-1] * s.num_spec_tokens
        for r, total, pos in zip(self.requests, added, self.positions):
            r.append_output_token_ids([OUT_BASE + int(r.request_id)] * total)
            r.num_computed_tokens += total
            r.next_decode_eligible_step = s.current_step + s.decode_stagger
            if s.defer_block_free:
                r.last_sched_seq = s.sched_step_seq
            r.spec_token_ids = s._spec_token_placeholders
            if pos is not None:
                v.acceptance.pos[r.request_id] = (pos[0], pos[1] + k)
        if v.acceptance is not None:
            v.mtp_steps += steps * len(self.ids)
            v.mtp_drafted += steps * len(self.ids) * (self.width - 1)
            v.mtp_accepted += sum(added) - steps * len(self.ids)
        from serving_sim.engine.engine_real import Batch
        rows = []
        ntok = self.width * len(self.ids)
        for i in range(self.applied, k):
            start = self.old[-1].t_end if i == 0 else self.ends[i - 1]
            rows.append([self._batch_time(i)[1], self.ends[i], len(self.ids), 0, 0,
                         *self.counts, 0, 0, ntok, 0.0, start,
                         sum(c + 1 for c in self.computed[i]), 0.0,
                         0.0 if i + 2 < k else None])
        e.steps_log.extend(rows)
        for b in self.old[:min(k, 2)]:
            e.steps_log.set(b.log, 16, 0.0)
        for i in range(max(0, self.applied - 2), min(self.applied, k - 2)):
            e.steps_log.set(self.log_base + i, 16, 0.0)
        batches = []
        for i in range(max(0, k - 2), k):
            out = copy.copy(self.old[-1].out)
            cached = copy.copy(out.scheduled_cached_reqs)
            cached.num_computed_tokens = self.computed[i]
            cached.num_output_tokens = [base[1] + total + self.width
                                        for base, total in zip(self.base, self.prefix[i])]
            out.scheduled_cached_reqs = cached
            start = self.old[-1].t_end if i == 0 else self.ends[i - 1]
            batches.append(Batch(out, self.ids, self._batch_time(i)[1], start, self.ends[i],
                                 ntok, self.old[-1].report, False,
                                 log=self.log_base + i, parts=self.old[-1].parts))
        em = getattr(s, 'request_signal_emitter', None)
        if em is not None:
            self._signals(em, s, list(e.gpu), self.old[k:] if k < 2 else [], batches, k)
        e.gpu = deque((self.old[k:] if k < 2 else []) + batches)
        e.gpu_free = self.ends[k - 1]
        e.st['steps'] += steps
        e.st['decode_seq_steps'] += steps * len(self.ids)
        v.decode_fast.template = e.gpu[-1].out
        self.applied, self.anchor = k, list(e.gpu)
        if k == self.limit:
            self._discard()

    def _signals(self, em, s, inflight: list, kept: list, batches: list, k: int) -> None:
        """request_signals.attach's effects of ticks applied..k-1: each completes batch i (`updated`) and
        launches another (`scheduled`) at the same time; _start excludes any event on these steps."""
        for i in range(self.applied, k):
            j = i - self.applied
            end = self._batch_time(i)[1]
            start, tokens = (em.scheduled.pop(id(inflight[j].out)) if j < len(inflight)
                             else (self._batch_time(i)[0], 0))
            em.samples.append((end, tokens, max(0, end - max(start, em.previous_done
                                                              if em.previous_done is not None else start))))
            em.previous_done = end
            em.step += 1
        if k > self.applied:                       # the window pop of each step's queues(); times increase
            while em.samples and em.samples[0][0] < end - 30:
                em.samples.popleft()
        for rid in list(em.state):
            if em.state[rid]['finished'] and rid not in s.requests:
                em.state.pop(rid)
        # Rebuilt in-flight batches replace their predecessors' entries (keyed by object identity).
        for b in inflight[k - self.applied:]:
            if not any(b is c for c in kept):
                em.scheduled.pop(id(b.out))
        for b in batches:
            em.scheduled[id(b.out)] = (b.t_sched, 0)

    def _discard(self) -> None:
        if self.anchor is not None:
            self.anchor = None
            self.old = self.requests = self.calls = self.positions = []
            self.prefix = self.computed = self.ends = []

    def stats(self) -> dict:
        """Execution-only activity, separate from scientific run statistics."""
        return dict(mode=self.mode, spans=self.spans, steps=self.steps)
