"""Exact native-state transitions for ordinary async decode steps.

The event loop, batch queue, cost model, connector worker and client delivery still
run on every step. Only the scheduler's repeated scan/allocation and output wrapping
are replaced while every request stays inside its current physical cache block.
SERVING_SIM_DECODE_FAST selects on (default), off, or verify (predict then run native).
"""
from __future__ import annotations

import copy
import dataclasses
import functools
import hashlib
import importlib.util
import os
import time
from typing import Any, Callable

from serving_sim.workload.call import OUT_BASE

_FIELDS = ('num_computed_tokens', 'num_in_flight_tokens', 'num_output_placeholders',
           'next_decode_eligible_step', 'last_sched_seq', 'is_prefill_chunk')

# Decode transitions, decode spans and prompt-prefix reuse reproduce these native modules' state changes.
# Their outputs were verified (tests/test_decode_fast.py) against exactly this source; any other source fails.
NATIVE_MODULES = ('vllm.v1.core.sched.scheduler', 'vllm.v1.core.sched.async_scheduler',
                  'vllm.v1.core.kv_cache_manager', 'vllm.v1.core.kv_cache_coordinator',
                  'vllm.v1.core.single_type_kv_cache_manager', 'vllm.v1.core.block_pool',
                  'vllm.v1.core.kv_cache_utils', 'vllm.v1.request',
                  'vllm.distributed.kv_transfer.kv_connector.v1.mooncake.store.connector',
                  'vllm.distributed.kv_transfer.kv_connector.v1.mooncake.store.scheduler')
NATIVE_SOURCE_SHA = '719d27f340221b9e411ca2fe70349a323edbcadc9d1e53675879fb52415a70b0'


@functools.cache
def native_source_sha() -> str:
    h = hashlib.sha256()
    for name in NATIVE_MODULES:
        h.update(name.encode() + b'\0' + open(importlib.util.find_spec(name).origin, 'rb').read() + b'\0')
    return h.hexdigest()


def signals_after_schedule(em: Any, s: Any, out: Any, start: float) -> None:
    """request_signals.attach's `scheduled` after the native schedule (the step counter rose before it)."""
    em.queues(s)
    em.flush()
    for rid, fields in em.prefills:
        em.event(rid, 'prefill_start', **fields)
    em.prefills.clear()
    prompt = sum(min(n, max(0, s.requests[rid].num_prompt_tokens - (s.requests[rid].num_computed_tokens - n)))
                 for rid, n in out.num_scheduled_tokens.items())
    em.scheduled[id(out)] = (start, prompt)


def signals_after_update(em: Any, s: Any, out: Any) -> None:
    """request_signals.attach's `updated` after the native update_from_output."""
    start, tokens = em.scheduled.pop(id(out))
    end = em.clock()
    em.samples.append((end, tokens, max(0, end - max(start, em.previous_done if em.previous_done is not None else start))))
    em.previous_done = end
    em.queues(s)
    for rid in list(em.state):
        if em.state[rid]['finished'] and rid not in s.requests:
            em.state.pop(rid)


def require_verified_native() -> None:
    """Fail before an accelerated run on unverified vLLM source; `verify`/`off` modes remain available."""
    if native_source_sha() != NATIVE_SOURCE_SHA:
        raise RuntimeError('vLLM scheduler/cache source differs from the verified source: run the '
                           'SERVING_SIM_DECODE_FAST=verify and tests/test_decode_fast.py comparisons, then update '
                           'NATIVE_SOURCE_SHA, or set SERVING_SIM_DECODE_FAST=off')


class DecodeFast:
    """One adapter's opt-in decode transition and native comparison mode."""

    def __init__(self, adapter: Any, ecfg: dict, role: str):
        self.v, self.s = adapter, adapter.sched
        self.mode = os.environ.get('SERVING_SIM_DECODE_FAST', 'on')
        if self.mode not in ('off', 'verify', 'on'):
            raise ValueError('SERVING_SIM_DECODE_FAST must be off, verify or on')
        s = self.s
        self.supported = (role == 'A' and ecfg.get('cache_layout') == 'hybrid'
            and ecfg.get('pool_write_policy', 'write_through') == 'write_through'
            and adapter.parts == ['MooncakeStoreConnector'] and not adapter.overlays
            and s.scheduler_config.async_scheduling and s.use_v2_model_runner
            and s.parallel_config.pipeline_parallel_size == 1 and not s.log_stats
            and adapter.sim.cfg.get('real_cpu_factor') is None
            and s.dynamic_sd_lookup is None and s.aux_output_connector is None
            and s.ec_connector is None and s.lora_config is None)
        self.template = None
        self.scheduled = self.updated = 0

    def _quiet(self) -> bool:
        s = self.s
        em = getattr(s, 'request_signal_emitter', None)     # attached after this adapter (engine_real)
        return not ((em is not None and (em.pending or em.prefills)) or s.waiting or s.kv_holding_waiting or s.deferred_waiting
                    or s.finished_req_ids or s.reset_preempted_req_ids or s.deferred_frees
                    or s.grammar_compile_error_reqs or s.encoder_cache_mismatch_reqs
                    or s.finished_req_ids_dict or s._inflight_prefills
                    or s.finished_recving_kv_req_ids or s.failed_recving_kv_req_ids
                    or s._pause_state.name != 'UNPAUSED')

    def _requests(self) -> list | None:
        s = self.s
        if not self.supported or not self._quiet() or not s.running:
            return None
        requests = s.running
        width = 1 + s.num_spec_tokens
        draft_slots = (s.vllm_config.speculative_config.max_num_new_slots_for_drafting
                       if s.vllm_config.speculative_config is not None else 0)
        if (width * len(requests) > s.max_num_scheduled_tokens
                or (width + draft_slots) * len(requests) > s.scheduler_config.max_num_batched_tokens):
            return None
        for r in requests:
            computed = r.num_computed_tokens
            # Stay well past prefill, speculative rollback, and both neighboring
            # allocation/cache points. Two in-flight batches remain native near EOF.
            margin = 4 * width + s.num_lookahead_tokens
            if (r.status.name != 'RUNNING' or r.is_prefill_chunk or r.has_encoder_inputs
                    or r.use_structured_output or r.resumable or r.events or r.prefill_stats is not None
                    or r.num_stale_output_tokens or r.drop_stale_output
                    or r.num_output_tokens + margin >= r.max_tokens
                    or computed + margin >= s.max_model_len
                    or computed - r.num_prompt_tokens < margin
                    or computed % s.block_size < margin
                    or computed % s.block_size + margin >= s.block_size
                    or r.num_tokens_with_spec + r.num_output_placeholders - computed != width
                    or len(r.spec_token_ids) != s.num_spec_tokens
                    or r.next_decode_eligible_step > s.current_step + 1):
                return None
            for manager in s.kv_cache_manager.coordinator.single_type_managers:
                rid = r.request_id
                if (manager.num_cached_block.get(rid, 0) < (computed + width) // manager.block_size
                        or len(manager.req_to_blocks[rid]) <
                            (computed + width + s.num_lookahead_tokens + manager.block_size - 1)
                            // manager.block_size):
                    return None
                if hasattr(manager, '_checkpoints'):
                    if rid in manager._checkpoints or rid in manager._partial_hit_reqs:
                        return None
                    old = manager.last_state_block_idx.get(rid)
                    if (old is not None and old < (computed - r.num_in_flight_tokens
                            + manager.block_size - 1) // manager.block_size - 1
                            and not manager.req_to_blocks[rid][old].is_null):
                        return None
                    if rid not in manager._allocated_block_reqs:
                        return None
        return requests

    def _plan(self):
        requests = self._requests()
        old = self.template
        if requests is None or old is None:
            return None
        ids = [r.request_id for r in requests]
        if ids != old.scheduled_cached_reqs.req_ids:
            return None
        out = copy.copy(old)
        cached = copy.copy(old.scheduled_cached_reqs)
        cached.num_computed_tokens = [r.num_computed_tokens for r in requests]
        cached.num_output_tokens = [r.num_output_tokens + r.num_output_placeholders for r in requests]
        out.scheduled_cached_reqs = cached
        out.num_common_prefix_blocks = self.s.kv_cache_manager.get_num_common_prefix_blocks(ids[0])
        out.scheduled_spec_decode_tokens = {r.request_id: r.spec_token_ids for r in requests if r.spec_token_ids}
        # Prediction retains an independent value snapshot. Execution replaces
        # this field with the native builder's fresh metadata before use.
        if self.mode == 'verify':
            out.kv_connector_metadata = copy.deepcopy(old.kv_connector_metadata)
        return out

    @staticmethod
    def _safe_template(out) -> bool:
        c = out.scheduled_cached_reqs
        return (bool(c.req_ids) and not out.scheduled_new_reqs and not out.finished_req_ids
                and not out.preempted_req_ids and not c.resumed_req_ids
                and not any(b is not None and any(b) for b in c.new_block_ids)
                and not out.kv_cache_block_copies and not out.new_block_ids_to_zero
                and not out.scheduled_encoder_inputs and not out.free_encoder_mm_hashes
                and not out.kv_connector_metadata.requests)

    def _cache_state(self) -> tuple:
        s = self.s
        managers = s.kv_cache_manager.coordinator.single_type_managers
        return (s.kv_cache_manager.block_pool.get_num_free_blocks(), tuple(
            (tuple((rid, tuple((b.block_id, b.ref_cnt, b.block_hash) for b in blocks))
                   for rid, blocks in m.req_to_blocks.items()),
             dict(m.num_cached_block), dict(getattr(m, 'last_state_block_idx', {})),
             dict(getattr(m, '_checkpoints', {})), dict(getattr(m, '_partial_hit_reqs', {})),
             set(getattr(m, '_allocated_block_reqs', set()))) for m in managers))

    @staticmethod
    def _schedule_values(out: Any) -> dict:
        values = dataclasses.asdict(out)
        # Native connector metadata is an ordinary object without value equality.
        values['kv_connector_metadata'] = vars(out.kv_connector_metadata)
        return values

    def schedule(self, native: Callable[[], Any]) -> Any:
        """Predict the next routine schedule, or execute the full native scheduler."""
        if self.mode == 'off' or not self.supported:
            return native()
        plan = self._plan()
        if plan is None:
            out = native()
        elif self.mode == 'verify':
            s = self.s
            before = self._cache_state()
            predicted = {r.request_id: (r.num_computed_tokens + plan.num_scheduled_tokens[r.request_id],
                r.num_in_flight_tokens + plan.num_scheduled_tokens[r.request_id],
                r.num_output_placeholders + plan.num_scheduled_tokens[r.request_id],
                s.current_step + 1 + s.decode_stagger,
                s.sched_step_seq + int(s.defer_block_free), False) for r in s.running}
            out = native()
            if self._schedule_values(out) != self._schedule_values(plan):
                raise AssertionError('decode schedule prediction differs from native output')
            for r in s.running:
                if tuple(getattr(r, k) for k in _FIELDS) != predicted[r.request_id]:
                    raise AssertionError(f'decode schedule state differs for {r.request_id}')
            if self._cache_state() != before:
                raise AssertionError('decode schedule changed predicted-stable cache state')
            self.scheduled += 1
        else:
            s = self.s
            em = getattr(s, 'request_signal_emitter', None)
            if em is not None:
                em.step += 1
                start = em.clock()
            s.current_step += 1
            s.kv_cache_manager.new_step_starts()
            s.prefill_capacity_bound = False
            if s.defer_block_free:
                s.sched_step_seq += 1
            s._update_after_schedule(plan)
            # Decode saves are disabled by this native connector. Its builder
            # still runs to drain any previously queued completion metadata.
            plan.kv_connector_metadata = s._build_kv_connector_meta(s.connector, plan)
            if em is not None:
                signals_after_schedule(em, s, plan, start)
            out = plan
            self.scheduled += 1
        self.template = out if self._safe_template(out) else None
        return out

    def update(self, out: Any, sample: list, report: Any,
               native: Callable[[Any, list, Any], tuple[list, float]]) -> tuple[list, float]:
        """Apply an ordinary output; completions and transfer reports use native code."""
        if self.mode == 'off' or not self.supported or self._requests() is None or list(out.num_scheduled_tokens) != sample:
            return native(out, sample, report)
        s = self.s
        if (any(value for value in vars(report).values()) if report is not None else False):
            return native(out, sample, report)
        if (out.scheduled_new_reqs or out.finished_req_ids or out.num_invalid_spec_tokens
                or any(n != 1 + len(out.scheduled_spec_decode_tokens.get(rid, ()))
                       for rid, n in out.num_scheduled_tokens.items())):
            return native(out, sample, report)
        # Peek without consuming the measured acceptance stream in verify mode.
        counts = {}
        for rid in sample:
            drafted = len(out.scheduled_spec_decode_tokens.get(rid, ()))
            if drafted:
                seq, pos = self.v.acceptance.pos[rid]
                counts[rid] = 1 + min(seq[pos % len(seq)], drafted)
            else:
                counts[rid] = 1
        expected = [(rid, [OUT_BASE + int(rid)] * counts[rid], None, None) for rid in sample]
        fields = {rid: (s.requests[rid].num_computed_tokens - (out.num_scheduled_tokens[rid] - counts[rid]),
                       s.requests[rid].num_in_flight_tokens - out.num_scheduled_tokens[rid],
                       s.requests[rid].num_output_placeholders - out.num_scheduled_tokens[rid],
                       s.requests[rid].num_output_tokens + counts[rid]) for rid in sample}
        if self.mode == 'verify':
            before = self._cache_state()
            result = native(out, sample, report)
            if result[0] != expected:
                raise AssertionError('decode output prediction differs from native output')
            for rid in sample:
                r = s.requests[rid]
                if (r.num_computed_tokens, r.num_in_flight_tokens,
                        r.num_output_placeholders, r.num_output_tokens) != fields[rid]:
                    raise AssertionError(f'decode output state differs for {rid}')
            if self._cache_state() != before:
                raise AssertionError('decode output changed predicted-stable cache state')
        else:
            start = time.thread_time()
            em = getattr(s, 'request_signal_emitter', None)
            if s.defer_block_free and out.total_num_scheduled_tokens:
                s.processed_step_seq += 1
            for rid, tokens, _, _ in expected:
                r = s.requests[rid]
                drafted = len(out.scheduled_spec_decode_tokens.get(rid, ()))
                if drafted:
                    self.v._accepted(rid, drafted)
                before = r.num_output_tokens
                r.append_output_token_ids(tokens)
                r.num_computed_tokens, r.num_in_flight_tokens, r.num_output_placeholders, _ = fields[rid]
                if r.spec_decode_metrics is not None and drafted:
                    r.spec_decode_metrics.observe(num_draft_tokens=drafted, num_accepted=len(tokens)-1,
                        detailed=s.spec_decode_metrics_level == 'detailed')
                if em is not None:                      # request_signals.attach's `emitted`
                    em.output(r, tokens, before)
            if report is not None:
                s._update_from_kv_xfer_finished(report)
            s.connector.get_kv_connector_stats()
            # A prior native schedule may have queued events before this output
            # becomes eligible. Publish them at the native update's exact point.
            events = s.kv_cache_manager.take_events()
            connector_events = s.connector.take_events()
            if connector_events:
                if events is None:
                    events = list(connector_events)
                else:
                    events.extend(connector_events)
            if events:
                from vllm.distributed.kv_events import KVEventBatch
                from vllm.v1.core.sched import scheduler as native_scheduler
                s.kv_event_publisher.publish(KVEventBatch(ts=native_scheduler.time.time(), events=events))
            if em is not None:
                signals_after_update(em, s, out)
            result = expected, time.thread_time() - start
        self.updated += 1
        return result

    def stats(self) -> dict:
        """Execution-only counts, saved separately from scientific run statistics."""
        return dict(mode=self.mode, supported=self.supported, schedules=self.scheduled, updates=self.updated)
