"""Wall-paced driver of the same native engine event queue used by offline replay."""
from __future__ import annotations

import asyncio
import gc
from array import array
import json
import math
import os
import time
from dataclasses import dataclass
from contextlib import asynccontextmanager
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from vllm.renderers.hf import HfRenderer

import numpy as np

from serving_sim.workload.call import Call
from serving_sim.client.client import Sim
from serving_sim.client.client import Session
from serving_sim.engine.config import load_params
from serving_sim.engine.stack import load_stack
from serving_sim.engine.engine_real import SUPPORTED
from serving_sim.workload.trace_reference import TraceCatalog, ReplayRegistry, ReplayError
from serving_sim.engine.kv_pool.history import check as check_history
from serving_sim.workload.workload import Workload
from serving_sim.workload.workload import TaskSpec
from serving_sim.workload.workload import Step
from serving_sim.workload.workload import prefix_keys
from serving_sim.workload.workload import PromptState
from serving_sim.joined.prompts import TracePrompts
from serving_sim.joined.realized import RealizedInputs
from serving_sim.joined.segments import SegmentTokenizer
from serving_sim.joined.segments import mode as segment_mode

SAVE_EVERY_S = 30.            # wall seconds between run-summary rewrites; each rewrite runs on the paced event loop


@dataclass(frozen=True)
class PacedClock:
    """Virtual time v0 + k*(wall - w0); optionally warmup_k instead of k until virtual warmup_until."""
    v0: float
    k: float
    w0: float
    warmup_k: float | None = None
    warmup_until: float | None = None

    def __post_init__(self):
        if not all(math.isfinite(x) for x in (self.v0, self.k, self.w0)) or self.k <= 0:
            raise ValueError('clock v0/w0 must be finite; k must be finite and positive')
        if (self.warmup_k is None) != (self.warmup_until is None):
            raise ValueError('warmup_k and warmup_until go together')
        if self.warmup_k is not None and not (math.isfinite(self.warmup_k) and self.warmup_k > 0
                                              and math.isfinite(self.warmup_until) and self.warmup_until > self.v0):
            raise ValueError('warmup_k must be finite and positive; warmup_until must be finite and after v0')

    def _switch(self) -> tuple[float, float]:
        """(virtual, wall) where the pace changes from warmup_k to k (the origin without a warmup)."""
        if self.warmup_k is None:
            return self.v0, self.w0
        return self.warmup_until, self.w0 + (self.warmup_until - self.v0) / self.warmup_k

    def virtual(self, wall: float) -> float:
        v, w = self._switch()
        if wall < w:
            return self.v0 + self.warmup_k * (wall - self.w0)
        return v + self.k * (wall - w)

    def wall(self, virtual: float) -> float:
        v, w = self._switch()
        if virtual < v:
            return self.w0 + (virtual - self.v0) / self.warmup_k
        return w + (virtual - v) / self.k

    def record(self) -> dict:
        """Parameters for clients on this host: w0 is time.monotonic(), shared across its processes."""
        return dict(v0=self.v0, k=self.k, monotonic_w0=self.w0, warmup_k=self.warmup_k, warmup_until=self.warmup_until)


class JoinedSim(Sim):
    def on_response(self, call: Call) -> None:
        if not call.aborted:
            self.service.completed(call)
        # As client.Sim.on_response: routing and admission consumed the block keys before the response, so
        # an answered call keeps only scalar history (its key lists grew the service by ~0.3 MB per call).
        call.pkeys = call.pk = None
        if call.p_req is not None:
            call.p_req.pkeys = call.p_req.pk = None

    def on_output_token(self, call: Call, count: int) -> None:
        # 'deliver': reads only the client stream, so decode spans continue across it (client.Sim._observes_decode).
        self.push(self.t + self.token_return_s(call, first_token=call.n_out == 1), 'deliver', lambda: self.service.tokens(call, count))

    def on_request_signal(self, event: dict) -> None:
        event.update(self.service.registry.requests[event['request_id']].metadata())
        super().on_request_signal(event)
        event['wall_t'] = self.service.epoch0 + self.service.clock.wall(event['t']) - self.service.clock.w0
        self.service.feed.publish(event)

    def on_rejected(self, call: Call) -> None:
        call.aborted = call.rejected = True
        self.service.failed(call, 'native router rejected request (context exceeds its limit)')


def token_delta(ref, count: int) -> dict:
    """Deterministically partition recorded fields across recorded output positions, without re-tokenizing decode."""
    total = ref.output_tokens
    delta = {}
    def part(text, lo, hi):
        if not isinstance(text, str):
            return ''
        if hi <= lo:
            return text if count == total else ''
        if count <= lo or count > hi:
            return ''
        a, b = len(text) * (count-lo-1) // (hi-lo), len(text) * (count-lo) // (hi-lo)
        return text[a:b]
    for key in ('content', 'reasoning_content', 'reasoning'):
        text = ref.message.get(key)
        reasoning = key != 'content'
        r = ref.reasoning_tokens
        lo, hi = (0, r) if reasoning and r is not None else (r or 0, total) if not reasoning else (0, total)
        piece = part(text, lo, hi)
        if piece or count == 1 and text == '':
            delta[key] = piece
    tools = []
    for i, tool in enumerate(ref.message.get('tool_calls') or []):
        out = dict(index=i)
        if count == 1:
            out.update({k: v for k, v in tool.items() if k != 'function'})
            out['function'] = {k: v for k, v in tool['function'].items() if k != 'arguments' or v == ''}
        args = part(tool['function']['arguments'], 0, total)
        if args:
            out.setdefault('function', {})['arguments'] = args
        if len(out) > 1:
            tools.append(out)
    if tools:
        delta['tool_calls'] = tools
    if count == 1:
        delta['role'] = ref.message.get('role', 'assistant')
    return delta


def step_delta(ref, first: int, last: int) -> dict:
    """One engine step's chunk: the deltas of output positions first..last merged, as vLLM streams the
    tokens one step produced (MTP: one plus accepted drafts) in a single chunk."""
    out: dict = {}
    for count in range(first, last + 1):
        for key, value in token_delta(ref, count).items():
            if key == 'role':
                out.setdefault(key, value)
            elif key == 'tool_calls':
                _merge_tool_deltas(out.setdefault(key, []), value)
            else:
                out[key] = out.get(key, '') + value
    return out


def _merge_tool_deltas(tools: list[dict], deltas: list[dict]) -> None:
    """Append tool-call deltas by index: later fields replace, argument text concatenates."""
    for delta in deltas:
        same = next((t for t in tools if t['index'] == delta['index']), None)
        if same is None:
            tools.append({k: dict(v) if k == 'function' else v for k, v in delta.items()})
            continue
        for field, item in delta.items():
            if field == 'function':
                function = same.setdefault('function', {})
                for name, text in item.items():
                    function[name] = function.get(name, '') + text if name == 'arguments' else text
            elif field != 'index':
                same[field] = item


def _chat_request(renderer: HfRenderer, body: dict):
    """vLLM's chat request with the chat and tokenization parameters of OnlineRenderer.preprocess_chat."""
    from vllm.entrypoints.openai.chat_completion.protocol import ChatCompletionRequest

    if 'chat_template' in body:
        from fastapi import HTTPException
        raise HTTPException(400, 'chat_template is fixed by the stack; top-level overrides are not allowed')
    request = ChatCompletionRequest.model_validate({
        **{k: v for k, v in body.items() if k not in ('session_id', 'request_id', 'replay')},
        'model': renderer.model_config.model,
    })
    # HfRenderer owns parsing/post-processing, including tool argument JSON.
    tools = [tool.model_dump() for tool in request.tools] if request.tools is not None else None
    params = request.build_chat_params(None, 'auto').with_defaults(dict(tools=tools, tokenize=False))
    return request, params, request.build_tok_params(renderer.model_config)


def render_prompt(renderer: HfRenderer, body: dict) -> list[int]:
    """Use vLLM's chat request, message normalization, template and tokenization."""
    request, params, tok_params = _chat_request(renderer, body)
    _, prompts = renderer.render_chat([request.messages], params, tok_params)
    return prompts[0]['prompt_token_ids']


def render_session_prompt(renderer: HfRenderer, body: dict, encoder: SegmentTokenizer,
                          previous: dict[str, np.ndarray]) -> tuple[list[int], dict[str, np.ndarray]]:
    """render_prompt's ids, encoding only text pieces absent from the session's previous call (joined.segments).

    vLLM's own text checks run before and its token checks after; requests outside plain chat
    tokenization (multimodal data, added special tokens, tokenizer-level truncation) use render_prompt.
    """
    request, params, tok_params = _chat_request(renderer, body)
    _, prompt = renderer.render_messages(request.messages, params)
    kwargs = tok_params.get_encode_kwargs()
    if set(prompt) != {'prompt'} or kwargs.get('add_special_tokens') or set(kwargs) - {'add_special_tokens', 'truncation', 'max_length'}:
        return render_prompt(renderer, body), previous
    tokenizer = renderer.get_tokenizer()
    prompt = tok_params.apply_pre_tokenization(tokenizer, prompt)
    ids, pieces = encoder.encode(prompt['prompt'], previous)
    if kwargs.get('truncation') and kwargs.get('max_length') is not None and len(ids) > kwargs['max_length']:
        return render_prompt(renderer, body), previous
    ids = tok_params.apply_post_tokenization(tokenizer, dict(prompt_token_ids=ids))['prompt_token_ids']
    if segment_mode() == 'verify' and ids != render_prompt(renderer, body):
        raise AssertionError('piecewise prompt tokenization differs from vLLM whole-text tokenization')
    return ids, pieces


def local_tokenizer_directory(model: str, revision: str, directory: Path | None = None) -> Path:
    """Resolve already-present pinned preprocessing files; never fetch model metadata."""
    if directory is None:
        from huggingface_hub.constants import HF_HUB_CACHE
        directory = Path(HF_HUB_CACHE) / ('models--' + model.replace('/', '--')) / 'snapshots' / revision
    directory = Path(directory).expanduser().resolve()
    required = ['config.json', 'tokenizer_config.json', 'tokenizer.json', 'vocab.json', 'merges.txt']
    if '3.6' in model:
        required += ['preprocessor_config.json', 'video_preprocessor_config.json']
    missing = [str(directory / name) for name in required if not (directory / name).is_file()]
    if missing:
        raise FileNotFoundError('missing local preprocessing files: ' + ', '.join(missing))
    config = json.loads((directory / 'tokenizer_config.json').read_text())
    if not config.get('chat_template') and not (directory / 'chat_template.jinja').is_file():
        raise FileNotFoundError(f'missing local preprocessing file: {directory / "chat_template.jinja"} (no template in tokenizer_config.json)')
    expected = Path(__file__).parent.parent / 'params' / 'hf' / model.split('/')[-1] / 'config.json'
    if json.loads((directory / 'config.json').read_text()) != json.loads(expected.read_text()):
        raise ValueError(f'{directory / "config.json"}: differs from the pinned {model}@{revision} model config')
    return directory


def warm_preprocessing(renderer: HfRenderer, refs: TraceCatalog) -> dict:
    """Warm both native paths with real trace messages, without creating simulated calls."""
    ref = refs.first()
    # Format-5 does not retain input tool schemas. Use recorded function names when available;
    # otherwise a preprocessing-only schema exercises the nonempty-tools branch.
    names = [t['function']['name'] for t in ref.message.get('tool_calls') or []]
    tools = [dict(type='function', function=dict(name=name, parameters=dict(type='object', properties={})))
             for name in names or ['preprocessing_warmup']]
    times = {}
    for label, schemas in [('without_tools', None), ('with_tools', tools)]:
        start = time.monotonic()
        render_prompt(renderer, dict(messages=ref.messages, tools=schemas))
        times[label + '_s'] = time.monotonic() - start
    return dict(trace_id=ref.trace_id, call_id=ref.call_id, action_id=ref.action_id,
                tools_source='recorded function names' if names else 'preprocessing-only schema; trace has no input tool schemas', **times)


class Service:
    def __init__(self, cfg: dict, refs: TraceCatalog, out: Path, v0: float, k: float, feed, tokenizer_dir: Path | None = None,
                 warmup: tuple[float, float] | None = None, trace_prompts: TracePrompts | None = None):
        from vllm.tokenizers import get_tokenizer
        from vllm.renderers.hf import HfRenderer
        self.cfg, self.refs, self.out, self.feed = cfg, refs, out, feed
        self.registry = ReplayRegistry(refs)
        cfg['trace_catalog'] = refs.sources
        has_history = any(c.history_tokens for trace in refs.traces.values() for c in trace)
        self.out.mkdir(parents=True, exist_ok=True)
        stack = load_stack(cfg['stack'], SUPPORTED)
        model = stack.descriptor['model']
        revision = ('e89b16ebf1988b3d6befa7de50abc2d76f26eb09' if '3.6' in model else 'aa55da1ecc13d006e8b8e4f54579b1ea8c3db2df')
        directory = local_tokenizer_directory(model, revision, tokenizer_dir)
        cfg['echo_prompt_ids'] = False  # This endpoint returns trace content and usage, not prompt-token echoes.
        self.trace_prompts = trace_prompts            # replay mode: prompts from the trace, not the request
        self.session_pieces: dict[str, dict[str, np.ndarray]] = {}  # each session's previous prompt pieces
        if trace_prompts is not None:
            # Replay renders and tokenizes nothing at runtime: no tokenizer or renderer (~0.3-0.45 GB per cluster).
            self.tokenizer = self.renderer = self.segment_tokenizer = None
            self.sim = JoinedSim(cfg, load_params(cfg), Workload(np.array([], dtype=np.uint32), []))
            check_history(self.sim, has_history)
            self.preprocessing = dict(mode='trace prompts: no rendering or tokenization at runtime',
                                      tokenizer_dir=str(directory), model=model, revision=revision)
        else:
            start = time.monotonic()
            self.tokenizer = get_tokenizer(str(directory), local_files_only=True)
            load_s = time.monotonic() - start
            self.sim = JoinedSim(cfg, load_params(cfg), Workload(np.array([], dtype=np.uint32), []))
            check_history(self.sim, has_history)
            start = time.monotonic()
            self.renderer = HfRenderer(self.sim.engines[0].v.vc, self.tokenizer)
            self.segment_tokenizer = None if segment_mode() == 'full' else SegmentTokenizer(self.tokenizer)
            self.preprocessing = warm_preprocessing(self.renderer, refs)
            self.preprocessing.update(tokenizer_dir=str(directory), model=model, revision=revision,
                                      load_s=load_s, total_s=load_s + time.monotonic() - start)
            print(f"preprocessing warmup: {self.preprocessing['total_s']:.6f} s before clock; "
                  f"without_tools={self.preprocessing['without_tools_s']:.6f} s, "
                  f"with_tools={self.preprocessing['with_tools_s']:.6f} s; local={directory}", flush=True)
        from serving_sim.engine.cpu_refill import CpuRefillPolicy
        self.cpu_refill = CpuRefillPolicy(cfg["cpu_refill"], feed.epoch)
        # Off mode does not install a scheduler hook.  The service object still
        # exposes the effective configuration for receipts.
        if self.cpu_refill.enabled:
            self.sim.cpu_refill = self.cpu_refill
        # Use the replay's GC policy; include this startup work in preprocessing time.
        gc.collect()
        gc.freeze()
        gc.set_threshold(50_000, 20, 10)
        self.sim.service = self
        self.sim.t = v0
        self.clock = PacedClock(v0, k, time.monotonic(), *(warmup or (None, None)))
        from serving_sim.policies.collaboration import CollaborationPolicy
        self.collaboration = CollaborationPolicy(self.sim, cfg['collaboration'])
        from serving_sim.signals.scheduler_signals import SchedulerSignalStore
        self.scheduler_signals = SchedulerSignalStore()
        self.epoch0 = time.time()
        self.wake = asyncio.Event()
        self.active: dict[str, dict] = {}
        self.sessions: dict[str, Session] = {}
        self.released_programs: set[str] = set()
        self.records: list[dict] = []
        self.realized = RealizedInputs(self.out)          # each call's inputs as a delta on its session's previous
        self.saved_wall = -math.inf
        self.lags = array('d')                       # one per delivered chunk: 8 bytes each, not a float object
        self.first_lags = array('d')
        self.late_arrivals: list[dict] = []
        self.running = True
        self.driver = asyncio.create_task(self.drive())
        self.feed.delivery = self.observe_signal
        self.save(final=True)                          # validity.json (clock) before clients connect

    def observe(self, t: float, first: bool = False) -> None:
        lag = max(0., time.monotonic() - self.clock.wall(t))
        self.lags.append(lag)
        if first:
            self.first_lags.append(lag)

    def observe_signal(self, event: dict) -> None:
        self.observe(event['t'])

    def observe_scheduler_signal(self, body: dict) -> dict:
        """Accept one collaboration signal on the paced virtual clock and apply terminal release."""
        now = max(self.clock.virtual(time.monotonic()), self.sim.t)
        result = self.scheduler_signals.observe(body, now)
        if not result['duplicate']:
            event = dict(body)
            if 'max_delivery_s' in event:
                event['valid_for_s'] = self.scheduler_signals.latest[event['program_id']]['valid_for_s']
            self.sim.push(now, 'call', lambda: self.collaboration.observe(event))
            self.wake.set()
        if result.get('terminal') and not result['duplicate']:
            program = result['program_id']
            completed = body['event'] == 'program.finished' and body.get('completed', True)
            session = self.sessions.get(program)
            last_step = body.get('turn_id', 0 if session is None else len(session.calls))
            self.sim.push(now, 'call', lambda: self.release_program(program, completed, last_step))
            self.wake.set()
        return result

    def release_program(self, program: str, completed: bool, last_step: int) -> None:
        if program in self.released_programs:
            return
        self.released_programs.add(program)
        self.realized.release(program)
        if self.trace_prompts is not None:
            self.trace_prompts.release(program)
        self.session_pieces.pop(program, None)
        if program in self.sessions:
            self.sessions[program].prompt_state = None
        self.sim.front.release(program, completed, last_step)

    async def drive(self) -> None:
        try:
            while self.running:
                self.wake.clear()
                if not self.sim.events:
                    await self.wake.wait()
                    continue
                deadline = self.clock.wall(self.sim.events[0][0])
                delay = deadline - time.monotonic()
                if delay > 0:
                    try:
                        await asyncio.wait_for(self.wake.wait(), delay)
                        continue
                    except TimeoutError:
                        pass
                t, _, kind, obj = self.sim.events.pop()
                self.sim.process_event(t, kind, obj)
                await asyncio.sleep(0)
        except Exception as exc:
            self.error = exc
            for state in self.active.values():
                binding = self.registry.requests[state['record']['request_id']]
                if binding.state != 'in_flight':
                    continue
                binding.state = 'failed'
                state['queue'].put_nowait(dict(error=str(exc), **binding.metadata()))
                state['queue'].put_nowait(None)
            raise

    def submit(self, body: dict, received: float) -> tuple[dict, asyncio.Queue]:
        from fastapi import HTTPException
        try:
            binding = self.registry.prepare(body)
        except ReplayError as exc:
            raise HTTPException(exc.status_code, exc.detail) from exc
        sid, rid, ref = binding.session_id, binding.request_id, binding.ref
        from serving_sim.signals.scheduler_signals import SchedulerSignalError, request_metadata
        trace_tools = [tool['function']['name'] for tool in ref.message.get('tool_calls') or []]
        try:
            scheduler = request_metadata(body['scheduler']) if 'scheduler' in body else dict(
                protocol=1, program_id=sid, turn_id=ref.call_id + 1, tool_names=trace_tools)
        except SchedulerSignalError as exc:
            raise HTTPException(exc.status_code, exc.detail) from exc
        if scheduler['program_id'] != sid:
            raise HTTPException(400, 'scheduler program_id must equal session_id')
        if scheduler['turn_id'] != ref.call_id + 1:
            raise HTTPException(400, 'scheduler turn_id must equal replay.call_id + 1')
        if scheduler['tool_names'] and scheduler['tool_names'] != trace_tools:
            raise HTTPException(400, 'scheduler tool_names contradict the current recorded response')
        scheduler['tool_names'] = trace_tools
        # Record the receipt timestamp before tokenization; never insert behind processed time.
        stamped = self.clock.virtual(received)
        template_kwargs = dict(body.get('chat_template_kwargs') or {})
        if {'tokenize', 'return_dict', 'chat_template', 'tools', 'conversation'} & template_kwargs.keys():
            raise HTTPException(400, 'chat_template_kwargs cannot override fixed template or tokenizer argument ownership')
        from pydantic import ValidationError
        from vllm.exceptions import VLLMValidationError
        try:
            if self.trace_prompts is not None:              # replay: the recorded call's prompt (joined.prompts)
                ids = self.trace_prompts.ids(ref.trace_id, ref.call_id, sid)
            elif self.segment_tokenizer is None:
                ids = render_prompt(self.renderer, body)
            else:
                ids, self.session_pieces[sid] = render_session_prompt(
                    self.renderer, body, self.segment_tokenizer, self.session_pieces.get(sid, {}))
            ids = np.asarray(ids, dtype=np.uint32)
        except (ValidationError, VLLMValidationError, ValueError) as exc:
            raise HTTPException(400, str(exc)) from exc
        if len(ids) + ref.output_tokens > min(card['max_model_len'] for card in self.cfg['layout']):
            raise HTTPException(400, 'messages + trace output exceed cards.max_model_len; configure a larger context limit to extrapolate')
        now = max(stamped, self.sim.t)
        if now > stamped:
            self.late_arrivals.append(dict(session_id=sid, request_id=rid, receipt_virtual=stamped, queued_virtual=now, shift_s=now-stamped))
        keys, whole = prefix_keys(ids)
        self.registry.accept(binding)
        q = asyncio.Queue()
        # Inputs are written once at acceptance (joined.realized); realized.json keeps only the small
        # per-call fields, so neither memory nor the periodic save grows with prompt length times call count.
        index = len(self.records)
        record = dict(**binding.metadata(), **self.realized.add(index, sid, rid, body, ids),
                      t_send=now, receipt_virtual=stamped, output_tokens=ref.output_tokens,
                      reasoning_output_tokens=ref.reasoning_tokens,
                      scheduler=dict(scheduler, tool_names_source='current_response_consumed_at_finish'))
        self.records.append(record)
        state = dict(call=None, ref=ref, queue=q, emitted=0, record=record, cancelled=False, disconnected=False)
        self.active[rid] = state
        def arrive():
            # All simulation state, including uid allocation, changes at the arrival event.
            # This preserves the same P-leg/request allocation order as offline replay.
            if state['cancelled']:
                return
            if sid not in self.sessions:
                task = TaskSpec(len(self.sessions), sid, 0, [], now)
                # Per-session prefix state lets the scheduler adapter reuse unchanged prompt blocks
                # (scheduler_adapter.SchedulerAdapter.add), as for offline sessions (client.Sim).
                session = Session(sid, task, True, now, prompt_state=PromptState())
                session.admitted = now
                self.sessions[sid] = session
                self.sim.sessions.append(session)
            session = self.sessions[sid]
            step = len(session.task.steps)
            session.task.steps.append(Step(0, len(ids), ref.output_tokens, 0, '', ref.reasoning_tokens))
            self.sim.uid += 1
            call = Call(self.sim.uid, sid, session, step, keys, whole, len(ids), ref.output_tokens, '', now,
                        now + self.sim.frontend_s(len(ids)), reasoning_output_tokens=ref.reasoning_tokens)
            call.request_id = rid
            # No request knows whether another turn will follow. Only the
            # client's terminal event releases the program across all engines.
            if any(any((name.startswith('continuum') or name == 'cpu-kv') for name in card.get('overlays', ()))
                   for card in self.cfg['layout']):
                call.continuum = dict(job_id=scheduler['program_id'], is_last_step=False,
                                      this_func_calls=scheduler['tool_names'], step_index=scheduler['turn_id'])
            # TraceLab source tokens; the rendered prompt is longer by its messages' template tokens
            call.history_tokens = ref.history_tokens
            session.calls.append(call)
            state['call'] = call
            self.sim._dispatch(call)
        self.sim.push(now, 'call', arrive)
        self.wake.set()
        return state, q

    def tokens(self, call: Call, n: int) -> None:
        if call.aborted:
            return
        state = self.active[call.request_id]
        if state['disconnected']:
            return
        first = state['emitted'] + 1
        state['emitted'] += n
        metadata = self.registry.requests[call.request_id].metadata() if first == 1 else {}
        state['queue'].put_nowait(dict(id=call.request_id, object='chat.completion.chunk', t=self.sim.t, **metadata,
            choices=[dict(index=0, delta=step_delta(state['ref'], first, state['emitted']), finish_reason=None)]))
        if first == 1:
            state['record']['first_token'] = self.sim.t

    def completed(self, call: Call) -> None:
        state = self.active[call.request_id]
        self.registry.requests[call.request_id].state = 'completed'
        state['record']['finish'] = self.sim.t
        state['record']['kv'] = dict(
            engine_id=call.engine.engine_id, first_scheduled=call.first_sched,
            prompt_tokens=call.P, local_tokens=call.local_hit, cached_tokens=call.num_cached,
            preemptions=call.n_preempt, preempt_wait_s=call.preempt_wait)
        state['queue'].put_nowait(dict(id=call.request_id, object='chat.completion.chunk', t=self.sim.t,
            **self.registry.requests[call.request_id].metadata(), choices=[dict(index=0, delta={}, finish_reason=state['ref'].finish_reason)],
            usage=dict(prompt_tokens=call.P, completion_tokens=call.O, total_tokens=call.P+call.O)))
        state['queue'].put_nowait(None)
        # Hold identity until the final chunk has actually been sent by the HTTP handler.
        self.save()

    def disconnect(self, request_id: str, state: dict) -> None:
        """Close transport now; apply the client abort at its paced virtual timestamp."""
        state['disconnected'] = True
        deadline = max(self.clock.virtual(time.monotonic()), self.sim.t)
        def abort():
            state['cancelled'] = True
            binding = self.registry.requests[request_id]
            if binding.state == 'in_flight':
                binding.state = 'aborted'
            call = state['call']
            if call is not None:
                call.aborted = True
                if call.finish is None:
                    self.sim.front.cancel(call)
            state['record']['disconnect_virtual_s'] = self.sim.t
            self.active.pop(request_id, None)
            self.save()
        self.sim.push(deadline, 'call', abort)
        self.wake.set()

    def failed(self, call: Call, reason: str) -> None:
        binding = self.registry.requests[call.request_id]
        binding.state = 'failed'
        self.active[call.request_id]['queue'].put_nowait(dict(error=reason, **binding.metadata()))
        self.active[call.request_id]['queue'].put_nowait(None)

    def save(self, final: bool = False) -> None:
        """Flush the append-only inputs at most every SAVE_EVERY_S of wall time; write the summaries (lag
        quantiles, realized.json) only when `final` (startup and clean shutdown): they grow with run length."""
        now = time.monotonic()
        if not final:
            if now - self.saved_wall >= SAVE_EVERY_S:
                self.saved_wall = now
                self.realized.flush()
                self.forget_steps()
            return
        self.saved_wall = now
        self.realized.flush()
        lag = np.asarray(self.lags or [0.])
        p50, p99 = np.quantile(lag, [.5, .99])
        from serving_sim.engine.validity import fit_coverage
        fit_coverage(self.sim)
        validity = dict(self.cfg['validity'], cpu_affinity=sorted(os.sched_getaffinity(0)), preprocessing=self.preprocessing,
            prompt_tokenization=dict(mode=segment_mode()) if self.segment_tokenizer is None else self.segment_tokenizer.stats(),
            prompt_source='actual' if self.trace_prompts is None else 'trace',
            prompt_reuse=[dict(engine=e.idx, **e.v.prompt_reuse_stats()) for e in self.sim.engines],
            cpu_refill=self.cpu_refill.stats(), clock=dict(self.clock.record(), wall_epoch0=self.epoch0),
            collaboration=self.collaboration.stats(),
            lag=dict(p50_s=float(p50), p99_s=float(p99), max_s=float(lag.max()),
                     first_token_over_10ms_share=float(np.mean(np.asarray(self.first_lags) > .01)) if self.first_lags else 0.,
                     samples=len(self.lags)), lagged_arrivals=self.late_arrivals)
        (self.out/'validity.json').write_text(json.dumps(validity, indent=2))
        (self.out/'realized.json').write_text(json.dumps(self.records, indent=1))
        (self.out/'config.json').write_text(json.dumps(self.cfg, indent=1))
        (self.out/'scheduler-signals.jsonl').write_text(self.scheduler_signals.jsonl())
        with (self.out/'kv-pins.jsonl').open('w') as output:
            for engine in self.sim.engines:
                state = getattr(engine.v.sched, '_continuum', None)
                if state is not None:
                    for row in state.pin_history:
                        output.write(json.dumps(dict(row, engine_id=engine.engine_id)) + '\n')


    def forget_steps(self) -> None:
        """Drop the step rows no event still reads or updates: the service never exports its step log."""
        from serving_sim.engine.engine_real import release_steps
        release_steps(self.sim)

    async def close(self) -> None:
        """Stop the paced driver before releasing its native preprocessing resources."""
        self.running = False
        self.wake.set()
        try:
            await self.driver
        finally:
            for span in self.sim.decode_spans:    # as Sim.run: materialize deferred decode steps before the summary
                span.flush()
            self.save(final=True)
            self.realized.close()
            if self.renderer is not None:
                self.renderer.shutdown()


def create_app(out: Path, topology: str | dict, trace_catalog: Path, *, v0: float = 0., k: float = 1.,
               tokenizer_dir: Path | None = None, api_keys: list[str] | None = None,
               warmup: tuple[float, float] | None = None, prompt_source: str = 'actual',
               decode_time_scale: float | None = None, tpot_ms: float | None = None,
               scheduling_policy: str = 'native', continuum_profile: Path | None = None,
               collaboration_policy: str = 'off', collaboration_forecast_horizon_s: float = 120.,
               collaboration_event_grace_s: float = 5., collaboration_late_grace_s: float = 2.,
               return_cache: dict | None = None, cpu_kv: dict | None = None,
               cpu_refill_mode: str = 'off', cpu_refill_feedback_interval_seconds: float = 1.,
               cpu_refill_activation_floor_utilization: float = 0.,
               cpu_refill_enter_utilization: float = .90, cpu_refill_exit_utilization: float = .95,
               cpu_refill_enter_samples: int = 2, cpu_refill_stale_seconds: float = 3.,
               cpu_refill_throttle_steps: int = 3, cpu_refill_release_steps: int = 1):
    """Initialize one GPU cluster at startup; agents only submit requests. `decode_time_scale` / `tpot_ms`: the
    non-physical decode step-time run switches (engine_real SWITCHES), off when None."""
    from fastapi import FastAPI, HTTPException, Request
    from fastapi.responses import StreamingResponse
    from serving_sim.signals.signal_delivery import attach_routes
    from serving_sim.engine.topology import expand, configure, announce, read, standard

    @asynccontextmanager
    async def lifespan(app):
        PacedClock(v0, k, 0., *(warmup or (None, None)))
        if isinstance(topology, str):
            spec = read(Path(topology)) if Path(topology).is_file() else standard(topology)
        else:
            spec = expand(topology)
        supported = {'noise_seed', 'client_pre_s', 'client_return_s', 'real_cpu_factor'}
        bad = set(spec['client']) - supported
        if bad:
            raise ValueError(f'joined client fields {sorted(bad)} are owned by the CPU agent')
        knobs = {k: v for k, v in (('decode_time_scale', decode_time_scale), ('tpot_ms', tpot_ms)) if v is not None}
        if scheduling_policy != 'native' and cpu_refill_mode != 'off':
            raise ValueError('policy comparisons require --cpu-refill-mode off')
        cfg = configure(spec, **knobs)
        from serving_sim.policies.config import configure_policy
        configure_policy(cfg, scheduling_policy, continuum_profile)
        from serving_sim.policies.collaboration import configure_collaboration
        configure_collaboration(cfg, collaboration_policy,
                                return_cache=return_cache, cpu_kv=cpu_kv,
                                forecast_horizon_s=collaboration_forecast_horizon_s,
                                event_grace_s=collaboration_event_grace_s,
                                late_grace_s=collaboration_late_grace_s)
        from serving_sim.engine.cpu_refill import configuration as cpu_refill_configuration
        cfg['cpu_refill'] = cpu_refill_configuration(
            mode=cpu_refill_mode,
            feedback_interval_seconds=cpu_refill_feedback_interval_seconds,
            activation_floor_utilization=cpu_refill_activation_floor_utilization,
            enter_utilization=cpu_refill_enter_utilization,
            exit_utilization=cpu_refill_exit_utilization,
            enter_samples=cpu_refill_enter_samples,
            stale_seconds=cpu_refill_stale_seconds,
            throttle_steps=cpu_refill_throttle_steps,
            release_steps=cpu_refill_release_steps,
        )
        cfg.update(request_signals=True, kv_census_s=0, replacements=False)
        cfg['topology']['client'] = {key:value for key,value in cfg['topology']['client'].items() if key in supported}
        announce(cfg)
        refs = TraceCatalog.load(trace_catalog)
        if prompt_source not in ('actual', 'trace'):
            raise ValueError('prompt_source must be actual or trace')
        prompts = TracePrompts(Path(trace_catalog).expanduser().resolve().parent) if prompt_source == 'trace' else None
        service = Service(cfg, refs, out, v0, k, app.state.feed, tokenizer_dir, warmup=warmup, trace_prompts=prompts)
        app.state.service = service
        try:
            yield
        finally:
            await service.close()

    app = FastAPI(lifespan=lifespan)
    app.state.feed = attach_routes(app, api_keys)

    async def scheduler_signal(request):
        from serving_sim.signals.scheduler_signals import SchedulerSignalError
        body = request.state.request_signal_body
        try:
            return app.state.service.observe_scheduler_signal(body)
        except SchedulerSignalError as exc:
            raise HTTPException(exc.status_code, exc.detail) from exc
    scheduler_signal.__annotations__['request'] = Request
    app.add_api_route('/v1/scheduler/signals', scheduler_signal, methods=['POST'])

    async def cpu_feedback(request):
        from fastapi import HTTPException
        from serving_sim.engine.cpu_refill import FeedbackError
        body = request.state.request_signal_body
        try:
            return app.state.service.cpu_refill.feedback(body)
        except FeedbackError as exc:
            raise HTTPException(exc.status_code, exc.detail) from exc
    cpu_feedback.__annotations__['request'] = Request
    app.add_api_route('/v1/clawbox/simulator/cpu-feedback', cpu_feedback, methods=['POST'])

    async def completions(request):
        received = time.monotonic()
        service = app.state.service
        body = request.state.request_signal_body
        if not isinstance(body, dict):
            raise HTTPException(400, 'a JSON object with messages is required')
        try:
            service.registry.check_duplicate(body.get('request_id'))
        except ReplayError as exc:
            raise HTTPException(exc.status_code, exc.detail) from exc
        if 'messages' not in body:
            raise HTTPException(400, 'messages is required')
        if set(body) & {'topology', 'traces', 'trace_catalog', 'tokenizer_dir', 'v0', 'k'}:
            raise HTTPException(400, 'GPU run configuration belongs to the service launcher')
        if body.get('stream') is not True:
            raise HTTPException(400, 'stream must be true')
        state, queue = service.submit(body, received)
        async def stream():
            completed_stream = False
            try:
                first = True
                while True:
                    chunk = await queue.get()
                    if chunk is None:
                        completed_stream = True
                        yield 'data: [DONE]\n\n'
                        break
                    is_first = first and 'error' not in chunk and chunk['choices'][0]['finish_reason'] is None
                    yield 'data: ' + json.dumps(chunk) + '\n\n'
                    if 'error' not in chunk:
                        service.observe(chunk['t'], first=is_first)
                        first = False
            finally:
                if completed_stream:
                    service.active.pop(body['request_id'], None)
                else:
                    service.disconnect(body['request_id'], state)
                service.save()
        return StreamingResponse(stream(), media_type='text/event-stream')
    completions.__annotations__['request'] = Request
    app.add_api_route('/v1/chat/completions', completions, methods=['POST'])
    return app
