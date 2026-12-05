"""Physical group bytes for native hybrid transfer metadata; no token-to-byte approximation.

Only the task's homogeneous TP=1, DCP=1 layout is supported. NIXL state-slot pairing uses the original
worker's pure metadata method, not a simulator implementation of its decisions. GPU link/post constants
still come from the new stack's measurements, as for existing stacks.
"""
from __future__ import annotations

from bisect import bisect_left
import math
from types import SimpleNamespace


def nixl_post_seconds(table: dict, prompt_tokens: int) -> float:
    """Interpolate measured means; hold the nearest endpoint outside the measured hull."""
    xs, ys = table["prompt_tokens"], table["mean_seconds"]
    if (len(xs) < 2 or len(xs) != len(ys)
            or any(not math.isfinite(x) for x in xs)
            or any(not math.isfinite(y) or y < 0 for y in ys)
            or any(a >= b for a, b in zip(xs, xs[1:]))):
        raise ValueError("invalid measured mean NIXL post lookup")
    if not math.isfinite(prompt_tokens):
        raise ValueError('NIXL post prompt_tokens must be finite')
    if not xs[0] <= prompt_tokens <= xs[-1]:
        from serving_sim.engine.validity import note
        note('NIXL post outside measured context: hold nearest measured endpoint')
        prompt_tokens = min(xs[-1], max(xs[0], prompt_tokens))
    i = bisect_left(xs, prompt_tokens)
    if xs[i] == prompt_tokens:
        return float(ys[i])
    fraction = (prompt_tokens - xs[i - 1]) / (xs[i] - xs[i - 1])
    return float(ys[i - 1] + fraction * (ys[i] - ys[i - 1]))


def offload_bytes(engine, gpu_spec) -> int:
    """Charge the GPU-side block counts in the native offloading group's order."""
    from vllm.distributed.kv_transfer.kv_connector.v1.offloading.config import (
        get_offloading_group_ids, _group_kv_bytes_per_block)
    kcc = engine.v.sched.kv_cache_manager.kv_cache_config
    groups = [kcc.kv_cache_groups[i] for i in get_offloading_group_ids(kcc)]
    if len(gpu_spec.group_sizes) != len(groups) or sum(gpu_spec.group_sizes) != len(gpu_spec.block_ids):
        raise ValueError("native offloading group sizes do not match GPU block metadata")
    return sum(n * _group_kv_bytes_per_block(g) for n, g in zip(gpu_spec.group_sizes, groups))


def nixl_cost(engine, meta) -> tuple[int, int, int]:
    """(physical bytes, contiguous layer descriptors, attention tokens), including native SSM state slots."""
    from vllm.distributed.kv_transfer.kv_connector.v1.nixl.base_worker import NixlBaseConnectorWorker
    from vllm.v1.kv_cache_interface import FullAttentionSpec, MambaSpec
    from vllm.distributed.kv_transfer.kv_connector.v1.ssm_conv_transfer_utils import derive_mamba_conv_split
    from vllm.distributed.kv_transfer.kv_connector.v1.nixl.utils import get_representative_spec_type
    parallel = engine.v.vc.parallel_config
    if parallel.tensor_parallel_size != 1 or parallel.decode_context_parallel_size != 1:
        raise NotImplementedError("PROVISIONAL: hybrid NIXL costing covers homogeneous TP=1/DCP=1 only")
    kcc = engine.v.sched.kv_cache_manager.kv_cache_config
    groups = kcc.transfer_groups
    context = SimpleNamespace(_has_mamba=kcc.has_mamba_layers,
                              _group_spec_types=tuple(get_representative_spec_type(g.kv_cache_spec) for g in groups))
    # Same logical/kernel ratio on P and D: full logical pages preserve the native suffix pairing and run count.
    local, remote = NixlBaseConnectorWorker._apply_prefix_caching(
        context, meta.local_block_ids, meta.remote.block_ids, 1, 1)
    if len(local) != len(groups) or len(remote) != len(groups):
        raise ValueError("NIXL transfer groups differ from the cache layout")
    nbytes = descriptors = tokens = 0
    for g, loc, rem in zip(groups, local, remote):
        if not loc:
            continue
        if len(loc) != len(rem):
            raise ValueError("native NIXL worker did not pair group slots")
        spec = g.kv_cache_spec
        regions = 1
        if isinstance(spec, MambaSpec):
            split = derive_mamba_conv_split(spec, 1)
            content_bytes = sum(split.ssm_sizes)
            regions = len(split.local_conv_offsets) + 1
        else:
            content_bytes = spec.real_page_size_bytes
        nbytes += len(loc) * len(g.layer_names) * content_bytes
        runs = sum(i == 0 or loc[i] != loc[i-1] + 1 or rem[i] != rem[i-1] + 1 for i in range(len(loc)))
        descriptors += len(g.layer_names) * regions * runs
        if get_representative_spec_type(g.kv_cache_spec) is FullAttentionSpec:
            tokens = max(tokens, len(loc) * g.kv_cache_spec.block_size)
    return nbytes, descriptors, tokens
