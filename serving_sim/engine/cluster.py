"""Native vLLM0.31 engines and the Dynamo frontend. Each card owns FIFO ingress/egress links."""
from __future__ import annotations

import random


class Card:
    """One GPU of the cluster (module docstring); it joins `registry` under `engine_id`."""

    def __init__(self, engine_id: str, engine, role: str, registry: dict):
        self.engine_id, self.engine, self.role, self.registry = engine_id, engine, role, registry
        self.egress_free = self.ingress_free = 0.0      # links.xfer: when each link direction is next free
        self.parts: list = []                           # the connector's worker stand-ins, in its parts' order
        self.nixl = None                                # the NIXL stand-in among them
        self.recvd: set = set()                         # completions not yet polled: loads and NIXL reads done,
        self.sent: set = set()                          # P's blocks read or notified (or their lease ended),
        self.jobs_done: list = []                       # offloading jobs done
        registry[engine_id] = self


def build(sim, cfg: dict, params: dict) -> tuple[list, object]:
    """(engines, the front) of the run `cfg` on `sim`'s clock."""
    ns = cfg.get("noise_seed")
    if cfg.get("layout"):
        from serving_sim.engine.engine_real import RealEngine
        versions = {e["engine_version"] for e in cfg["layout"]}
        if len(versions) > 1:
            raise ValueError(f"one vLLM version per run, the real cards name {sorted(versions)}")
        if params['form'] == 'hybrid_op':
            from serving_sim.engine.hybrid_stepmodel import prepare_model
            params = prepare_model(params)
        cards: dict = {}
        if cfg.get("kv_pool") == "mooncake":            # the node's shared host-memory pool (kv_pool/mooncake.py)
            from serving_sim.engine.kv_pool.mooncake import install
            install(sim, cfg)
        def card_params(ecfg):
            from serving_sim.engine.stack import load_stack
            from serving_sim.engine.engine_real import SUPPORTED
            if ecfg.get('stack', cfg['stack']) == cfg['stack']:
                sm = params.copy()
            else:
                st = load_stack(ecfg['stack'], SUPPORTED)
                sm = st.params(st.step['selected'], cfg.get('params_override'))
            sm.update(ecfg.get('tier_fallback', {}))
            return sm
        engines = [RealEngine(sim, i, ecfg["role"], ecfg, card_params(ecfg), None if ns is None else ns * 1000 + i, cards)
                   for i, ecfg in enumerate(cfg["layout"])]
        blocks = {e.B for e in engines}
        if len(blocks) != 1:
            raise ValueError(f"one block size per cluster (the router's), got {sorted(blocks)}")
        block = blocks.pop()
        if cfg.get("router") is None and [e.role for e in engines] != ["A"]:
            raise ValueError("a layout without a router is one 'A' engine")
    else:
        raise ValueError("an explicit native0.31 layout is required")
    return engines, _front(sim, cfg, engines, block, random.Random(f"router-{ns}"))


def _front(sim, cfg: dict, engines: list, block: int | None, rng: random.Random):
    router = cfg.get("router")
    if router is None:
        from serving_sim.routers import Direct
        return Direct(sim, engines)
    if block is None:
        raise ValueError(f"router {router!r} needs a layout")
    if router == "dynamo":
        from serving_sim.routers.dynamo import DynamoRouter
        return DynamoRouter(sim, engines, block, rng, cfg)
    raise ValueError(f"router {router!r} cannot drive this cluster")
