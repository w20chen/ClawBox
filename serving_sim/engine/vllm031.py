"""Native vLLM 0.31 scheduler, KV layout and async pipeline configuration; no model execution."""
from __future__ import annotations

import os

from serving_sim.engine import scheduler_adapter
from serving_sim.engine.scheduler_adapter import HF_DIR
from serving_sim.engine.scheduler_adapter import KV_DTYPES
from serving_sim.engine.scheduler_adapter import SchedulerAdapter
from serving_sim.engine.scheduler_adapter import kv_transfer

VERSION = "0.31.0"
_YARN = {"rope_type": "yarn", "factor": 3.2, "original_max_position_embeddings": 40960}
MODELS = {"Qwen/Qwen3-32B-FP8": (HF_DIR / "Qwen3-32B-FP8",
                                 {"rope_scaling": _YARN, "max_position_embeddings": 131072})}


def build_scheduler(ecfg: dict, role: str, async_scheduling: bool = True, engine_id: str = "sim", overlays=()):
    """(vllm_config, scheduler, block hasher) of one engine: the real 0.31.0 classes (module docstring)."""
    scheduler_adapter.pin_simulated_platform()
    if ecfg.get("cache_layout") == "hybrid":
        from serving_sim.engine.hybrid import build_scheduler as build_hybrid
        return build_hybrid(ecfg, role, async_scheduling, engine_id, overlays)
    import torch
    from vllm.platforms import current_platform
    if current_platform.device_type == "":
        current_platform.device_type = "cpu"
    from vllm.config import KVEventsConfig
    from vllm.engine.arg_utils import EngineArgs
    from vllm.utils.hashing import get_hash_fn_by_name
    from vllm.v1.core.kv_cache_utils import (get_request_block_hasher, init_none_hash,
                                             resolve_kv_cache_block_sizes)
    from vllm.v1.core.sched.async_scheduler import AsyncScheduler
    from vllm.v1.core.sched.scheduler import Scheduler
    from vllm.v1.kv_cache_interface import FullAttentionSpec, KVCacheConfig, KVCacheGroupSpec, KVCacheTensor
    from vllm.v1.structured_output import StructuredOutputManager

    if ecfg["engine_version"] != VERSION:
        raise ValueError(f"this adapter runs vLLM {VERSION}, the card's stack is vLLM {ecfg['engine_version']}")
    if scheduler_adapter._ENVS_CACHED:
        from vllm import envs
        envs.disable_envs_cache()
        scheduler_adapter._ENVS_CACHED = False
    B, kvb = ecfg["block"], ecfg["kv_bytes_per_token"]
    if ecfg["max_num_seqs"] is None:
        raise ValueError("the card's stack declares no max_num_seqs (module docstring)")
    hf_dir, hf_overrides = MODELS[ecfg["model"]]
    if ecfg["max_model_len"] > hf_overrides["max_position_embeddings"]:
        # Explicit longer-context predictions retain the same tensor geometry; extend YaRN with the limit.
        # Do not mutate MODELS: other cards/runs may still use the historical 131K declaration.
        hf_overrides = dict(hf_overrides, max_position_embeddings=ecfg["max_model_len"],
                            rope_scaling=dict(hf_overrides["rope_scaling"],
                                              factor=ecfg["max_model_len"] / _YARN["original_max_position_embeddings"]))
    args = EngineArgs(model=str(hf_dir), skip_tokenizer_init=True, load_format="dummy",
                      hf_overrides=hf_overrides, max_model_len=ecfg["max_model_len"], block_size=B,
                      kv_cache_dtype=ecfg["kv_dtype"], max_num_batched_tokens=ecfg["max_num_batched_tokens"],
                      max_num_seqs=ecfg["max_num_seqs"], enable_prefix_caching=True,
                      scheduling_policy=ecfg.get("scheduling_policy", "fcfs"),
                      async_scheduling=async_scheduling,
                      kv_transfer_config=kv_transfer(role, ecfg["tier_blocks"], B, kvb, engine_id, ecfg["kv_pool"]),
                      kv_events_config=KVEventsConfig(enable_kv_cache_events=True, publisher="null"))
    os.environ.pop("VLLM_USE_V2_MODEL_RUNNER", None)
    vc = args.create_engine_config()
    os.environ["VLLM_USE_V2_MODEL_RUNNER"] = "1"
    assert vc.use_v2_model_runner
    vc.cache_config.num_gpu_blocks = ecfg["hbm_blocks"]
    assert vc.max_concurrent_batches == (2 if async_scheduling else 1)
    hf = vc.model_config.hf_config
    spec = FullAttentionSpec(block_size=B, num_kv_heads=hf.num_key_value_heads, head_size=hf.head_dim,
                             dtype=getattr(torch, KV_DTYPES[ecfg["kv_dtype"]]))
    assert spec.page_size_bytes * hf.num_hidden_layers == B * kvb, "KV bytes per token disagree with the model"
    layers = [f"model.layers.{i}.self_attn.attn" for i in range(hf.num_hidden_layers)]
    nb, page = ecfg["hbm_blocks"], spec.page_size_bytes
    kcc = KVCacheConfig(num_blocks=nb,
                        kv_cache_tensors=[KVCacheTensor(nb * page * len(layers), layers, layer_stride=nb * page,
                                                        block_stride=page)],
                        kv_cache_groups=[KVCacheGroupSpec(layers, spec)])
    sched_bs, hash_bs = resolve_kv_cache_block_sizes(kcc, vc)
    cls = AsyncScheduler if async_scheduling else Scheduler
    if overlays:                                  # the card's own subclass, which they patch (as scheduler_adapter)
        cls = type(f"{cls.__name__}_{engine_id}", (cls,), {})
        for o in overlays:
            o.install(cls)
    sched = cls(vllm_config=vc, kv_cache_config=kcc, structured_output_manager=StructuredOutputManager(vc),
                block_size=sched_bs, hash_block_size=hash_bs, log_stats=False)
    hash_fn = get_hash_fn_by_name(vc.cache_config.prefix_caching_hash_algo)
    init_none_hash(hash_fn)
    return vc, sched, get_request_block_hasher(hash_bs, hash_fn)


class VLLM031(SchedulerAdapter):
    """One card's vLLM 0.31.0: scheduler_adapter's request, output and state handling (module docstring for the differences)."""
    build = staticmethod(build_scheduler)
    overlays_by_name = scheduler_adapter.OVERLAYS

    def counts(self) -> list:
        """The step log's running, waiting, wait_remote, kv_usage. 0.31 keeps waiting requests that hold KV blocks
        (among them those waiting for a remote KV read) in their own queue, drained first
        (v1/core/sched/scheduler.py:212-216, 885-888)."""
        running, waiting = self.sched.get_request_counts()
        wait_remote = sum(1 for q in (*self.sched.waiting, *self.sched.kv_holding_waiting)
                          if q.status.name == "WAITING_FOR_REMOTE_KVS")
        return [running, waiting, wait_remote, self.sched.get_kv_cache_usage()]
