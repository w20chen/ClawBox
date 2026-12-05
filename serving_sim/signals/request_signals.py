"""Schema-v1 observational events shared by real vLLM0.31 and its virtual-clock scheduler.

prefill_start is scheduling admission, not GPU execution start under async scheduling. Wait estimates
use only observed completed engine-step periods over 30 engine-clock seconds, including decode periods.
Unadmitted cache hits are unknown: outstanding prompt tokens are an observable upper bound. No cache
lookup, queue pop, scheduling knob or calibration constant is used by this module.
"""
from __future__ import annotations

import json
from collections import deque
from collections.abc import Callable
from typing import Any


METADATA_KEYS = ('sim_request_signals',)


def validate_metadata(value: Any) -> dict:
    """Validate untrusted metadata at the HTTP boundary, before engine submission."""
    if isinstance(value, str):
        value = json.loads(value)
    if not isinstance(value, dict):
        raise ValueError('request signals metadata must be a JSON object')
    reasoning = value.get('reasoning_output_tokens')
    if reasoning is not None and (type(reasoning) is not int or reasoning < 0):
        raise ValueError('reasoning_output_tokens must be a nonnegative integer')
    for name in ('session_id', 'request_id'):
        if name in value and not isinstance(value[name], str):
            raise ValueError(f'{name} must be a string')
    return value


def request_metadata(request: Any) -> dict:
    """Malformed observer metadata must never interrupt engine scheduling."""
    extra = request.sampling_params.extra_args or {}
    value = extra.get('request_signals', next((extra[key] for key in METADATA_KEYS if key in extra), {}))
    try:
        return validate_metadata(value)
    except (ValueError, TypeError):
        return {}


class Emitter:
    def __init__(self, engine_id: str, role: str, clock: Callable[[], float],
                 deliver: Callable[[dict], None], metadata: Callable[[Any], dict] | None = None,
                 think_ids: tuple[int, int] | None = None) -> None:
        if role not in {'A','P','D'}:
            raise ValueError('request signal role must be A, P or D')
        self.engine_id, self.role, self.clock, self.deliver = engine_id, role, clock, deliver
        self.metadata = metadata or request_metadata
        self.think_ids = think_ids
        self.state: dict[str, dict] = {}
        self.samples: deque = deque()
        self.step = 0
        self.previous_done: float | None = None
        self.pending: dict[str, dict] = {}
        self.prefills: list = []
        self.scheduled: dict[int, tuple[float, int]] = {}

    def register(self, r: Any) -> dict:
        rid = r.request_id
        if rid not in self.state:
            meta = self.metadata(r)
            reasoning = meta.get('reasoning_output_tokens')
            if type(reasoning) is not int or reasoning < 0:
                reasoning = None
            ids = r.prompt_token_ids or []
            opened = False
            if self.think_ids:
                start, end = self.think_ids
                opens = [i for i,t in enumerate(ids) if t == start]
                closes = [i for i,t in enumerate(ids) if t == end]
                opened = bool(opens and (not closes or opens[-1] > closes[-1]))
            self.state[rid] = dict(request_id=meta.get('request_id', rid),
                                   session_id=meta.get('session_id', getattr(r,'session_id',None)),
                                   reasoning=reasoning, opened=opened, started=False, first=False,
                                   thinking=False, ended=False, recompute=False, last_queue=None,
                                   last_queue_step=-1, finished=False)
        return self.state[rid]

    def event(self, rid: str, event: str, **fields: Any) -> None:
        st = self.state[rid]
        observed = self.clock()
        queued_since = fields.pop('_observed_t', None)
        if queued_since is not None:
            fields['queued_since'] = queued_since
        self.deliver(dict(schema_version=1,request_id=st['request_id'],engine_request_id=rid,agent_request_id=st['request_id'],
                          session_id=st['session_id'],event=event,t=float(observed),
                          engine_id=self.engine_id,role=self.role,engine_step=self.step,**fields))

    def queues(self, scheduler: Any) -> None:
        queues = list(getattr(scheduler,'kv_holding_waiting',())) + list(scheduler.waiting)
        layers: dict[str,list] = {}
        for r in queues:
            self.register(r)
            layer = 'kv_transfer' if r.status.name == 'WAITING_FOR_REMOTE_KVS' else (
                'p_waiting' if self.role == 'P' else 'd_waiting' if self.role == 'D' else 'engine_waiting')
            layers.setdefault(layer,[]).append(r)
        now=self.clock()
        while self.samples and self.samples[0][0] < now-30:
            self.samples.popleft()
        if not layers:
            return
        tokens=sum(x[1] for x in self.samples); seconds=sum(x[2] for x in self.samples)
        rate=tokens/seconds if tokens and seconds else None
        for layer,items in layers.items():
            ahead=0
            for rank,r in enumerate(items,1):
                remote=(getattr(r,'kv_transfer_params',None) or {}).get('remote_num_tokens') or 0
                # Exported remote work has already been prefilled; moving it is not new prefill work.
                known=max(r.num_computed_tokens,min(max(0,r.num_prompt_tokens-1),remote))
                ahead += max(0,r.num_prompt_tokens-known)
                st=self.state[r.request_id]; position=(layer,rank)
                modelled = self.role != 'D' and layer != 'kv_transfer'
                if st['last_queue'] != position:
                    self.pending[r.request_id]=dict(layer=layer,rank=rank,size=len(items),_observed_t=now,
                        est_wait_s=ahead/rate if modelled and rate else None,
                        est_basis=dict(kind='online_prefill_tokens_per_completed_step_second' if modelled else 'unmodelled',
                                       reason=None if modelled else 'no prefill work model for decode capacity or remote KV waits',window_s=30,
                                       prefill_tokens=tokens,step_seconds=seconds,prompt_tokens_ahead_including_own=ahead,
                                       unadmitted_cache_hits='unknown; outstanding prompt upper bound',
                                       remote_prefilled_tokens='excluded when explicitly exported'))

    def flush(self, rid: str | None = None) -> None:
        keys=[rid] if rid is not None else list(self.pending)
        for key in keys:
            if key in self.pending:
                fields=self.pending.pop(key)
                if self.state[key]['last_queue_step']==self.step:
                    continue
                self.event(key,'queued',**fields)
                self.state[key]['last_queue']=(fields['layer'],fields['rank'])
                self.state[key]['last_queue_step']=self.step

    def output(self, r: Any, ids: list[int], before: int) -> None:
        st=self.register(r);rid=r.request_id
        for offset,token in enumerate(ids,1):
            count=before+offset
            if not st['first']:
                self.flush(rid);self.event(rid,'first_token',output_tokens=count);st['first']=True
            source='trace' if st['reasoning'] is not None else 'token'
            start = st['reasoning'] > 0 if source == 'trace' else (st['opened'] or (
                self.think_ids is not None and token==self.think_ids[0]))
            if start and not st['thinking'] and not st['ended']:
                self.event(rid,'think_start',output_tokens=count,source=source);st['thinking']=True
            end = count==st['reasoning'] if source=='trace' else self.think_ids is not None and token==self.think_ids[1]
            if st['thinking'] and not st['ended'] and end:
                self.event(rid,'think_end',output_tokens=count,source=source);st['ended']=True


def attach(scheduler: Any, emitter: Emitter) -> None:
    """Attach to one native scheduler instance; delegate all methods and return their exact original results."""
    if hasattr(scheduler,'request_signal_emitter'):
        raise ValueError('request signal emitter already attached')
    scheduler.request_signal_emitter=emitter
    add,schedule,advance,update,output,preempt,free = (
        scheduler.add_request,scheduler.schedule,scheduler._update_after_schedule,scheduler.update_from_output,
        scheduler._update_request_with_output,scheduler._preempt_request,scheduler._free_request)
    def added(r):
        result=add(r);emitter.register(r);emitter.queues(scheduler);return result
    def advancing(out):
        for rid,n in out.num_scheduled_tokens.items():
            r=scheduler.requests[rid];st=emitter.register(r)
            prompt=min(n,max(0,(r.num_tokens if st['recompute'] else r.num_prompt_tokens)-r.num_computed_tokens))
            st['last_queue'] = None
            st['last_queue_step'] = -1
            if prompt and not st['started']:
                emitter.prefills.append((rid,dict(prompt_tokens=r.num_prompt_tokens,
                    cached_tokens=max(0,r.num_computed_tokens),recompute=st['recompute'])))
                st['started']=True
        return advance(out)
    def scheduled(*a,**kw):
        emitter.step+=1;start=emitter.clock()
        out=schedule(*a,**kw)
        emitter.queues(scheduler);emitter.flush()
        for rid,fields in emitter.prefills:emitter.event(rid,'prefill_start',**fields)
        emitter.prefills.clear()
        # The scheduler has advanced computed tokens; recover the original scheduled prompt intersection.
        prompt=sum(min(n,max(0,scheduler.requests[rid].num_prompt_tokens-(scheduler.requests[rid].num_computed_tokens-n)))
                   for rid,n in out.num_scheduled_tokens.items())
        emitter.scheduled[id(out)]=(start,prompt)
        return out
    def updated(out,*a,**kw):
        result=update(out,*a,**kw)
        start,tokens=emitter.scheduled.pop(id(out))
        end=emitter.clock();period=max(0,end-max(start,emitter.previous_done if emitter.previous_done is not None else start))
        emitter.samples.append((end,tokens,period));emitter.previous_done=end
        emitter.queues(scheduler)
        for rid in list(emitter.state):
            if emitter.state[rid]['finished'] and rid not in scheduler.requests:
                emitter.state.pop(rid)
        return result
    def emitted(r,ids,*a,**kw):
        before=r.num_output_tokens
        result=output(r,ids,*a,**kw)
        emitter.output(r,result[0],before)
        return result
    def preempted(r,*a,**kw):
        result=preempt(r,*a,**kw)
        st=emitter.register(r);st['started']=False;st['recompute']=True;st['last_queue']=None;st['last_queue_step']=-1
        return result
    def freed(r,*a,**kw):
        st=emitter.register(r)
        if not st['finished']:
            emitter.flush(r.request_id)
            emitter.event(r.request_id,'finish',output_tokens=r.num_output_tokens,reason=str(r.get_finished_reason()))
            st['finished']=True
        return free(r,*a,**kw)
    scheduler.add_request=added;scheduler.schedule=scheduled;scheduler._update_after_schedule=advancing
    scheduler.update_from_output=updated;scheduler._update_request_with_output=emitted
    scheduler._preempt_request=preempted;scheduler._free_request=freed
