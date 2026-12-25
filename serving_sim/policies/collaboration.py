"""Forward CPU feedback only to the worker holding a program's reusable KV."""
from __future__ import annotations

from collections import Counter
import math
from pathlib import Path

from serving_sim.signals.scheduler_signals import TERMINAL


MODES = ("off", "retention-only", "joint-kv", "cpu-kv")


def configure_collaboration(
    cfg: dict,
    mode: str,
    *,
    forecast_horizon_s: float = 120.0,
    event_grace_s: float = 5.0,
    late_grace_s: float = 2.0,
    return_cache: dict | None = None,
    cpu_kv: dict | None = None,
) -> None:
    if mode not in MODES:
        raise ValueError(f"collaboration_policy must be one of {MODES}")
    values = (forecast_horizon_s, event_grace_s, late_grace_s)
    if any(isinstance(value, bool) or not math.isfinite(value) or value <= 0 for value in values):
        raise ValueError("collaboration timing values must be positive finite seconds")
    if mode == "joint-kv" and cfg.get("scheduling_policy") not in {"thunderagent", "continuum"}:
        raise ValueError("joint-kv requires thunderagent or continuum")
    if mode == "retention-only" and cfg.get("scheduling_policy") != "thunderagent":
        raise ValueError("retention-only requires thunderagent")
    if return_cache is not None:
        if mode != "joint-kv":
            raise ValueError("return_cache requires joint-kv")
        from clawbox.integrations.return_cache import ReturnCacheSpec
        return_cache = ReturnCacheSpec.model_validate(return_cache).model_dump()
        reserve = return_cache['budget_mib'] << 20
        if not cfg['layout'] or any(
                card.get('role') != 'A' or card.get('cache_layout') != 'hybrid'
                or card.get('kv_pool') != 'mooncake' or card.get('cpu_tier_bytes', 0) <= reserve
                or card.get('pool_write_policy', 'write_through') != 'write_through'
                for card in cfg['layout']):
            raise ValueError("return_cache requires hybrid A cards with write-through Mooncake "
                             "and budget_mib below the per-card CPU tier")
    cfg["collaboration"] = dict(
        mode=mode,
        forecast_horizon_s=float(forecast_horizon_s),
        event_grace_s=float(event_grace_s),
        late_grace_s=float(late_grace_s),
    )
    cfg["collaboration_policy"] = mode
    if return_cache is not None:
        cfg['collaboration']['return_cache'] = return_cache
    cfg["validity"]["collaboration_policy"] = mode
    if cpu_kv is not None and mode != "cpu-kv":
        raise ValueError("cpu_kv options require cpu-kv policy")
    if mode == "cpu-kv":
        if cfg["scheduling_policy"] != "thunderagent":
            raise ValueError("cpu-kv requires thunderagent")
        from clawbox.integrations.cpu_kv import CpuKVSpec
        options = CpuKVSpec.model_validate(cpu_kv or {}).model_dump()
        cfg["collaboration"]["cpu_kv"] = options
        for card in cfg["layout"]:
            card["overlays"] = [*card["overlays"], "cpu-kv"]
            card["cpu_kv"] = options
    if mode in {"retention-only", "joint-kv"} and cfg["scheduling_policy"] == "thunderagent":
        from serving_sim.policies.config import install_continuum_overlay
        profile = (Path(__file__).resolve().parents[1] / "params" / "continuum"
                   / "qwen36-r2-sim-prefill.json")
        cfg["policy"]["collaboration_kv_retention"] = install_continuum_overlay(
            cfg, profile, retention_only=True,
        )
    cfg["policy"]["collaboration"] = dict(cfg["collaboration"])


class CollaborationPolicy:
    """The router owns placement and the per-card overlay owns pin deadlines."""

    def __init__(self, sim, config: dict):
        self.sim = sim
        self.config = dict(config)
        self.mode = self.config["mode"]
        if self.mode not in MODES:
            raise ValueError(f"collaboration_policy must be one of {MODES}")
        self.counts: Counter[str] = Counter()

    def observe(self, event: dict) -> bool:
        """Handle a validated signal on the simulator clock. The service releases terminal programs."""
        self.counts["received"] += 1
        kind = event["event"]
        if kind in TERMINAL:
            self.counts["terminal"] += 1
            return False
        if self.mode not in {"joint-kv", "cpu-kv"} or kind in {"turn.started", "tool.started"}:
            self.counts["ignored_by_mode"] += 1
            return False

        if kind in {"tool.finished", "runtime.ready"}:
            self.counts["ready_events"] += 1
        elif "remaining_s" in event:
            self.counts["forecast_updates"] += 1

        front = self.sim.front
        worker = getattr(front, "program_worker", {}).get(event["program_id"])
        engine = getattr(front, "engine", {}).get(worker)
        if engine is None:
            self.counts["overlay_no_target"] += 1
        else:
            self.counts["overlay_targeted"] += 1
            if self.mode == 'cpu-kv' and self.config['cpu_kv']['rank_native_pauses']:
                dispatched = engine.collaboration_signal(event, self.config, on_applied=self._native_return)
            else:
                dispatched = engine.collaboration_signal(event, self.config)
            self.counts["overlay_dispatches"] += int(dispatched)
        self.counts["applied"] += 1
        return True

    def _native_return(self, engine, event):
        """Read the accepted update on the engine tick, after queued releases."""
        front, program, now = self.sim.front, event['program_id'], self.sim.t
        if front.engine.get(front.program_worker.get(program)) is not engine:
            self.counts['native_target_changed'] += 1
            return
        state = engine.v.sched._cpu_kv
        entry = state.programs.get(program)
        if entry is None or entry.turn != event['turn_id']:
            return
        runtime = event['event'] == 'runtime.restore_eta'
        forecast = state.runtime_delay(event, now) if runtime else state.forecast(entry, now)
        if forecast is None:
            return
        due, expires = forecast
        cfg = self.config['cpu_kv']
        applied = front.agg.set_cpu_return(
            front._now(), program, max(0., due-now), expires-now,
            cfg['pause_horizon_s'], cfg['lend_native_reservations'])
        self.counts['native_cpu_forecasts'] += int(applied)
        source = 'runtime_delay' if runtime else 'tool_return'
        self.counts[f'native_{source}_attempted'] += 1
        self.counts[f'native_{source}_applied'] += int(applied)

    def stats(self) -> dict:
        result = dict(mode=self.mode, config=dict(self.config), counts=dict(self.counts),
                      live_programs=len(getattr(self.sim.front, "program_worker", {})))
        if self.config.get('return_cache'):
            result['return_cache'] = {e.engine_id: e.v.sched._continuum.return_cache.stats()
                                      for e in self.sim.engines}
        return result
