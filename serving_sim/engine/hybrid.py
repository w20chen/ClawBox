"""vLLM 0.31 hybrid configuration on a CPU virtual engine; no model weights or CUDA execution.

The target GPU's HMA support and FlashInfer block-layout resolution are configuration facts. All grouping,
allocation, checkpoint placement and prefix matching remain vLLM code. HBM is an explicit cache-byte budget,
never inferred from tokens. Timing constants are supplied separately, measured or explicitly plumbing-only.
"""
from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path

MODEL = "Qwen/Qwen3.6-27B-FP8"
REVISION = "e89b16ebf1988b3d6befa7de50abc2d76f26eb09"
# Sum of the 66 safetensor shards in the pinned HF revision (model API files metadata, no weights fetched).
# https://huggingface.co/api/models/Qwen/Qwen3.6-27B-FP8/revision/<REVISION>?blobs=true
WEIGHT_BYTES = 30_866_866_928
# MTP (layout key mtp_k), measured on one RTX PRO 6000 SE (results/mtp-q36-20261103/runs/steptime-k*.log).
# The drafter's KV layer is native (build_scheduler): it joins the full-attention group, making 17-layer groups
# with 3 padding layers and 1600-token blocks, as the real log reports. On that host k=0 held 1099 blocks of 17 x
# 3,211,264 B from 52.63 GiB (this module reproduces it exactly), but k=2 held 976 blocks of 17 x 3,276,800 B
# (its reported capacity and its startup error both say 976) although it logged 52.44 GiB available; the cause of
# that further ~1.8 GiB is not identified. An MTP card's cache budget is its hbm_bytes less the measured
# difference in usable cache bytes. With MTP, vLLM's default 1024 sequences exceed the 976 Mamba blocks and the
# engine refuses to start; the measured runs used 512.
MTP_DRAFTER_BYTES = {2: round(52.63 * 2**30) - 976 * 17 * 3_276_800}
MTP_MAX_NUM_SEQS = 512


def processor_snapshot() -> Path:
    """Pinned metadata only: native KV consumers initialize a processor even with image/video limits zero.

    vllm/config/vllm.py:_resolve_mm_embedding_inputs enables metadata-only embedding inputs on consumers.
    Preserve that native path; never download model weights for a virtual CPU engine.
    """
    import json
    from huggingface_hub import snapshot_download, try_to_load_from_cache
    from serving_sim.core.paths import DEFAULT_CACHE
    # A GPU host already prefetched the pinned snapshot in the normal HF cache. Reuse only its metadata
    # when running the CPU capacity planner offline; never require a second, custom-cache download.
    cached = try_to_load_from_cache(MODEL, "tokenizer.json", revision=REVISION)
    snapshot = Path(cached).parent if isinstance(cached, str) else None
    if snapshot is None or not all((snapshot / name).is_file() for name in
                                  ("config.json", "tokenizer_config.json", "preprocessor_config.json", "video_preprocessor_config.json")):
        snapshot = Path(snapshot_download(MODEL, revision=REVISION, cache_dir=DEFAULT_CACHE / "hf-metadata",
            allow_patterns=["config.json", "tokenizer.json", "tokenizer_config.json", "preprocessor_config.json",
                        "processor_config.json", "video_preprocessor_config.json", "vocab.json", "merges.txt",
                            "chat_template.jinja"], max_workers=1))
    local = Path(__file__).parent.parent / "params/hf/Qwen3.6-27B-FP8/config.json"
    if json.loads((snapshot / "config.json").read_text()) != json.loads(local.read_text()):
        raise ValueError("pinned processor snapshot differs from the committed model config")
    return snapshot


@contextmanager
def _gpu_layout_config():
    """Expose GPU HMA capability during native config validation without making CUDA available."""
    from vllm.platforms import current_platform
    previous = current_platform.support_hybrid_kv_cache
    device = current_platform.device_type
    current_platform.support_hybrid_kv_cache = lambda: True
    current_platform.device_type = "cpu"
    try:
        yield
    finally:
        current_platform.support_hybrid_kv_cache = previous
        current_platform.device_type = device


def build_scheduler(ecfg: dict, role: str, async_scheduling: bool, engine_id: str, overlays: tuple):
    """Build native hybrid cache groups and scheduler under a declared cache-byte budget."""
    from serving_sim.engine import scheduler_adapter
    scheduler_adapter.pin_simulated_platform()
    import os
    from vllm.config import KVEventsConfig, KVTransferConfig
    from vllm.engine.arg_utils import EngineArgs
    from vllm.model_executor.models import ModelRegistry
    from vllm.platforms.interface import Platform
    from vllm.utils.hashing import get_hash_fn_by_name
    from vllm.v1.attention.backends.flashinfer import FlashInferBackend
    from vllm.v1.attention.backends.gdn_attn import GDNAttentionBackend
    from vllm.v1.attention.backends.utils import get_supported_kv_cache_layouts, resolve_kv_cache_layout
    from vllm.v1.attention.backends.registry import MambaAttentionBackendEnum
    from vllm.v1.core.kv_cache_utils import (get_kv_cache_configs, generate_scheduler_kv_cache_config,
                                           resolve_kv_cache_block_sizes, get_request_block_hasher, init_none_hash)
    from vllm.v1.core.sched.scheduler import Scheduler
    from vllm.v1.core.sched.async_scheduler import AsyncScheduler
    from vllm.v1.kv_cache_interface import FullAttentionSpec, MambaSpec, get_kv_quant_mode
    from vllm.utils.torch_utils import STR_DTYPE_TO_TORCH_DTYPE
    from vllm.v1.structured_output import StructuredOutputManager
    if ecfg["engine_version"] != "0.31.0" or ecfg["model"] != MODEL or ecfg["model_revision"] != REVISION:
        raise ValueError("hybrid adapter requires the pinned Qwen3.6-27B-FP8 / vLLM 0.31 stack")
    if ecfg.get("kv_pool") not in (None, "mooncake"):
        raise ValueError(f"kv_pool {ecfg['kv_pool']!r}")
    if ecfg.get("kv_pool") and not ecfg.get("cpu_tier_bytes", 0):
        raise ValueError("a card in the Mooncake pool contributes its CPU tier as its segment: cpu_tier_bytes > 0")
    if ecfg["tier_blocks"]:
        raise ValueError("hybrid CPU tier capacity is cpu_tier_bytes, not token-sized tier_blocks")
    mtp_k = ecfg.get("mtp_k")
    if mtp_k is not None and (mtp_k not in MTP_DRAFTER_BYTES
            or not 0 < ecfg["max_num_seqs"] <= MTP_MAX_NUM_SEQS):
        raise ValueError(f"MTP requires k in {sorted(MTP_DRAFTER_BYTES)} and max_num_seqs in 1..{MTP_MAX_NUM_SEQS}")
    parts = []
    if role in ("P", "D"):
        parts.append(dict(kv_connector="NixlConnector", kv_role="kv_both"))
    if ecfg.get("kv_pool") == "mooncake":         # the node's shared pool (kv_pool/mooncake.py), in place of the tier
        part = dict(kv_connector="MooncakeStoreConnector", kv_role="kv_both")
        if ecfg.get("pool_write_policy", "write_through") in ("write_back", "write_ahead"):
            from serving_sim.engine.kv_pool.writeback import WriteBackMooncakeStoreConnector
            part["kv_connector"] = WriteBackMooncakeStoreConnector.__name__
        if ecfg.get("pool_group_semantics"):      # the connector's enable_group_semantics (default off)
            part["kv_connector_extra_config"] = dict(enable_group_semantics="true")
        parts.append(part)
    elif ecfg.get("cpu_tier_bytes", 0):
        parts.append(dict(kv_connector="OffloadingConnector", kv_role="kv_both",
                          kv_connector_extra_config=dict(cpu_bytes_to_use=ecfg["cpu_tier_bytes"],
                                                         self_describing_kv_events=True)))
    transfer = None
    if parts:
        transfer = (KVTransferConfig(**parts[0], engine_id=engine_id) if len(parts) == 1 else
                    KVTransferConfig(kv_connector="MultiConnector", kv_role="kv_both", engine_id=engine_id,
                                     kv_connector_extra_config=dict(connectors=parts)))
    if scheduler_adapter._ENVS_CACHED:
        from vllm import envs
        envs.disable_envs_cache()
        scheduler_adapter._ENVS_CACHED = False
    model_path = processor_snapshot() if transfer is not None else Path(__file__).parent.parent / "params/hf/Qwen3.6-27B-FP8"
    # Native NIXL worker requires DS conv regions (base_worker.py:640-644). Use the same
    # state layout in the virtual engine and both operator layouts; SD timing is not interchangeable.
    from vllm.model_executor.layers.mamba.mamba_utils import get_conv_state_layout
    if os.environ.get("VLLM_SSM_CONV_STATE_LAYOUT") not in (None, "DS"):
        raise ValueError("Qwen3.6 hybrid transfer stack requires VLLM_SSM_CONV_STATE_LAYOUT=DS")
    os.environ["VLLM_SSM_CONV_STATE_LAYOUT"] = "DS"
    get_conv_state_layout.cache_clear()
    # CPU scheduling only: extend the declared position bound for explicit extrapolations.
    # No model weights or kernels are executed, so this makes no numerical-model claim.
    def overrides(config):
        if hasattr(config, 'text_config') and ecfg['max_model_len'] > config.text_config.max_position_embeddings:
            config.text_config.max_position_embeddings = ecfg['max_model_len']
        return config
    long_prefill_cap = ecfg.get("long_prefill_token_threshold", 0)
    args = EngineArgs(model=str(model_path), hf_overrides=overrides,
                      skip_tokenizer_init=transfer is None, load_format="dummy", max_model_len=ecfg["max_model_len"],
                      kv_cache_dtype=ecfg["kv_dtype"], max_num_batched_tokens=ecfg["max_num_batched_tokens"],
                      max_num_seqs=ecfg["max_num_seqs"], enable_prefix_caching=True, enable_chunked_prefill=True,
                      scheduling_policy=ecfg.get("scheduling_policy", "fcfs"),
                      long_prefill_token_threshold=long_prefill_cap,
                      mamba_cache_mode="align", async_scheduling=async_scheduling,
                      prefix_match_unit=ecfg.get("prefix_match_unit"),
                      enable_mamba_shared_prefix_checkpoint=ecfg.get("mamba_shared_prefix_checkpoint", False),
                      kv_transfer_config=transfer,
                      limit_mm_per_prompt={"image": 0, "video": 0}, attention_backend="FLASHINFER",
                      kv_events_config=KVEventsConfig(enable_kv_cache_events=True, publisher="null"),
                      speculative_config=None if mtp_k is None else {"method": "mtp", "num_speculative_tokens": mtp_k})
    os.environ.pop("VLLM_USE_V2_MODEL_RUNNER", None)
    with _gpu_layout_config():
        vc = args.create_engine_config()
        assert vc.scheduler_config.long_prefill_token_threshold == long_prefill_cap
        Platform._align_hybrid_block_size(vc, FlashInferBackend)
    os.environ["VLLM_USE_V2_MODEL_RUNNER"] = "1"
    assert (vc.speculative_config is None) == (mtp_k is None)
    assert not vc.scheduler_config.disable_hybrid_kv_cache_manager
    assert vc.cache_config.mamba_cache_mode == "align" and vc.cache_config.cache_dtype == "fp8"
    hf = vc.model_config.hf_text_config
    model_cls, _ = ModelRegistry.resolve_model_cls(vc.model_config.architecture, model_config=vc.model_config)
    state_shapes = model_cls.get_mamba_state_shape_from_config(vc)
    state_dtypes = model_cls.get_mamba_state_dtype_from_config(vc)
    cc = vc.cache_config
    attn = FullAttentionSpec(block_size=cc.block_size, num_kv_heads=hf.num_key_value_heads,
                             head_size=hf.head_dim, dtype=STR_DTYPE_TO_TORCH_DTYPE[cc.cache_dtype],
                             kv_quant_mode=get_kv_quant_mode(cc.cache_dtype))
    # As MambaBase.get_kv_cache_spec builds it (model_executor/layers/mamba/abstract.py): with MTP, one state block
    # per speculative token, which every running request holds.
    linear = MambaSpec(block_size=cc.mamba_block_size, shapes=state_shapes, dtypes=state_dtypes,
                       page_size_padded=cc.mamba_page_size_padded, mamba_type=MambaAttentionBackendEnum.GDN_ATTN,
                       mamba_cache_mode="align",
                       num_speculative_blocks=0 if cc.use_kda_recoverssm else vc.num_speculative_tokens)
    specs = {f"language_model.model.layers.{i}." + ("self_attn.attn" if kind == "full_attention" else "linear_attn"):
             attn if kind == "full_attention" else linear for i, kind in enumerate(hf.layer_types)}
    if mtp_k is not None:
        # The drafter's layers are full-attention decoder layers of the same config (qwen3_5_mtp.py:119-125);
        # vLLM groups their KV with the target's (gpu_model_runner collects every Attention layer).
        for i in range(hf.mtp_num_hidden_layers):
            specs[f"mtp.layers.{i}.self_attn.attn"] = attn
    layouts = get_supported_kv_cache_layouts([FlashInferBackend, GDNAttentionBackend])
    wanted = ecfg.get("physical_layout")
    if wanted is not None:
        if wanted not in [x.name for x in layouts]:
            raise ValueError(f"declared physical layout {wanted} is not supported by the native backends")
        if os.environ.get("VLLM_KV_CACHE_LAYOUT") not in (None, wanted):
            raise ValueError("ambient VLLM_KV_CACHE_LAYOUT contradicts the declared hybrid stack")
        vc.cache_config.kv_cache_layout = wanted
    resolve_kv_cache_layout(vc, [[x.name for x in layouts]], specs.values())
    budget = int(ecfg["hbm_bytes"]) - (0 if mtp_k is None else MTP_DRAFTER_BYTES[mtp_k])
    worker = get_kv_cache_configs(vc, [specs], [budget])[0]
    # PROVISIONAL deployment layout: native LBNHC resolves 3 Mamba + 1 attention groups, not two physical
    # groups as the task anticipated. Keep native grouping; GPU startup must confirm the same layout.
    kcc = generate_scheduler_kv_cache_config([worker])
    kinds = {type(g.kv_cache_spec).__name__ for g in kcc.kv_cache_groups}
    if kinds != {"FullAttentionSpec", "MambaSpec"}:
        raise ValueError(f"native hybrid grouping lost a cache type: {kinds}")
    sched_bs, hash_bs = resolve_kv_cache_block_sizes(kcc, vc)
    if hash_bs % 16:
        raise NotImplementedError(f"PROVISIONAL: native hash unit {hash_bs} is not representable by 16-token keys")
    ecfg.update(block=hash_bs, scheduler_block=sched_bs, hbm_blocks=kcc.num_blocks)
    vc.cache_config.num_gpu_blocks = kcc.num_blocks
    cls = AsyncScheduler if async_scheduling else Scheduler
    if overlays:                                  # the card's own subclass, which they patch (as vllm031)
        cls = type(f"{cls.__name__}_{engine_id}", (cls,), {})
        for o in overlays:
            o.install(cls)
    sched = cls(vllm_config=vc, kv_cache_config=kcc, structured_output_manager=StructuredOutputManager(vc),
                block_size=sched_bs, hash_block_size=hash_bs, log_stats=False)
    # vLLM narrows the option off without MTP/EAGLE on the Mamba group or a finer prefix_match_unit; a requested
    # checkpoint that silently does nothing would misstate the configuration.
    if ecfg.get('mamba_shared_prefix_checkpoint', False) and not sched.mamba_shared_prefix_checkpoint:
        raise ValueError("mamba_shared_prefix_checkpoint needs MTP and a prefix_match_unit below the hybrid block")
    hash_fn = get_hash_fn_by_name(cc.prefix_caching_hash_algo)
    init_none_hash(hash_fn)
    return vc, sched, get_request_block_hasher(hash_bs, hash_fn)


def group_pages(scheduler, request_id: str | None = None) -> list[dict]:
    """Native per-group live pages and physical bytes; shared request pages counted once per group."""
    manager = scheduler.kv_cache_manager
    from serving_sim.engine.kvcensus import _block_ids
    pool = manager.block_pool
    result = []
    for gid, (group, owner) in enumerate(zip(manager.kv_cache_config.kv_cache_groups,
                                            manager.coordinator.single_type_managers)):
        lists = owner.req_to_blocks.values() if request_id is None else [owner.req_to_blocks.get(request_id, [])]
        pages = {b.block_id for blocks in lists for b in blocks if not b.is_null and b.ref_cnt > 0}
        page_bytes = group.kv_cache_spec.page_size_bytes * len(group.layer_names)
        cached = {bid for key, value in pool.cached_block_hash_to_block._cache.items()
                  if int.from_bytes(key[-4:], "big") == gid for bid in _block_ids(value)
                  if pool.blocks[bid].ref_cnt == 0}
        result.append(dict(group=gid, kind=type(group.kv_cache_spec).__name__, pages=len(pages),
                           page_bytes=page_bytes, bytes=len(pages) * page_bytes,
                           cached_pages=len(cached), cached_bytes=len(cached) * page_bytes,
                           block_size=group.kv_cache_spec.block_size))
    return result
