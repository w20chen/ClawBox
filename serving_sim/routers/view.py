"""What a router sees of an engine's caches (design: routers act through observations only).

Every engine (engine_real.RealEngine) provides `view` with two attributes:
  cached       the GPU prefix cache's block keys (membership: `key in view.cached`)
  tier_blocks  the CPU tier's blocks, key -> [ready, ...], or None without a tier
The engine runs vLLM's code and publishes KV events, which RouterView decodes. Importing it does not need vLLM.
"""
from __future__ import annotations

from collections import Counter

from serving_sim.workload.call import KEY_LO


class RouterView:
    """One card's prefix cache as Dynamo's KV router sees it: the KV events a real vLLM engine publishes, decoded to
    simulator keys (call.block_key) as they are published (no lag). Repeated announcements of one hash are
    reference-counted (offloading/events.py).
    As Dynamo 1.5.0 indexes a BlockStored (create_stored_blocks, lib/kv-router/src/zmq_wire/convert.rs), a block
    whose size is not the router's block size or whose tokens are missing ends the event's stored blocks: the
    offloading connector's placeholder events (token_ids [], block_size 0, offloading/events.py
    _placeholder_stored) store nothing."""

    def __init__(self, has_tier: bool, block: int, *, hybrid: bool = False):
        self.hybrid = hybrid
        self.group_kinds: dict[int, str] = {}
        self.block = block
        self.cached: Counter = Counter()
        self.tier_blocks: dict | None = {} if has_tier else None
        self.gpu: dict = {}                      # hash -> [key, announcements]
        self.cpu: dict = {}

    def publish(self, batch) -> None:
        from vllm.distributed.kv_events import AllBlocksCleared, BlockRemoved, BlockStored
        cached, tier = self.cached, self.tier_blocks
        for ev in batch.events:
            if self.hybrid and type(ev) in (BlockStored, BlockRemoved):
                # Dynamo d66ae1a: zmq_wire/mod.rs:241-253,356-393 and filter.rs:77-82.
                # Its index is full-attention-only, not an oracle of Mamba resumability.
                group, kind = getattr(ev, "group_idx", None), getattr(ev, "kv_cache_spec_kind", None)
                if type(ev) is BlockStored and group is not None and kind is not None:
                    self.group_kinds[group] = kind
                known = kind if kind is not None else self.group_kinds.get(group)
                if (known is not None and known not in ("full_attention", "mla_attention", "sink_full_attention")
                        or known is None and group not in (None, 0)):
                    continue
            if type(ev) is BlockStored:
                cpu = ev.medium == "CPU"
                seen = self.cpu if cpu else self.gpu
                B, toks = ev.block_size, ev.token_ids
                for i, h in enumerate(ev.block_hashes):
                    if B != self.block or (i + 1) * B > len(toks):
                        break                         # "Block not published" (convert.rs create_stored_blocks)
                    v = seen.get(h)
                    if v is not None:
                        v[1] += 1
                        continue
                    j = i * B
                    t0 = toks[j]
                    k = ("o", t0, toks[j + B - 1]) if t0 >= KEY_LO else t0 | (toks[j + 1] << 31)   # block_key
                    seen[h] = [k, 1]
                    if cpu:
                        b = tier.get(k)
                        if b is None:
                            tier[k] = [True, 1]
                        else:
                            b[1] += 1
                    else:
                        cached[k] += 1
            elif type(ev) is BlockRemoved:
                cpu = ev.medium == "CPU"
                seen = self.cpu if cpu else self.gpu
                for h in ev.block_hashes:
                    v = seen.get(h)
                    if v is None:
                        continue
                    v[1] -= 1
                    if v[1]:
                        continue
                    del seen[h]
                    k = v[0]
                    if cpu:
                        b = tier[k]
                        b[1] -= 1
                        if not b[1]:
                            del tier[k]
                    else:
                        cached[k] -= 1
                        if not cached[k]:
                            del cached[k]
            elif type(ev) is AllBlocksCleared:
                raise NotImplementedError("prefix cache reset")
            else:
                raise TypeError(type(ev))
