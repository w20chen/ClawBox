"""CPU-to-GPU prediction and event synchronization for comparable policy arms.

The controller does not replace the configured GPU scheduler.  It supplies a
short-lived planned-worker hint to Dynamo and forwards causal lifecycle signals
to scheduler overlays such as Continuum.  All state is program scoped and all
decisions are counted for experiment receipts.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
import math


MODES = ("off", "events", "prediction", "joint", "joint-priority")


def configure_collaboration(
    cfg: dict,
    mode: str,
    *,
    forecast_horizon_s: float = 120.0,
    event_grace_s: float = 5.0,
    late_grace_s: float = 2.0,
) -> None:
    if mode not in MODES:
        raise ValueError(f"collaboration_policy must be one of {MODES}")
    values = (forecast_horizon_s, event_grace_s, late_grace_s)
    if any(isinstance(value, bool) or not math.isfinite(value) or value <= 0 for value in values):
        raise ValueError("collaboration timing values must be positive finite seconds")
    cfg["collaboration"] = dict(
        mode=mode,
        forecast_horizon_s=float(forecast_horizon_s),
        event_grace_s=float(event_grace_s),
        late_grace_s=float(late_grace_s),
    )
    cfg["collaboration_policy"] = mode
    cfg["validity"]["collaboration_policy"] = mode
    # A placement-only preview proves whether our hint changed the stock
    # Dynamo choice.  ThunderAgent cannot preview without entering its native
    # classifier, so its applied planned-worker hint is counted separately.
    if mode != "off" and cfg.get("router_policy") != "thunderagent":
        cfg["router_scores"] = True
    cfg["policy"]["collaboration"] = dict(cfg["collaboration"])


@dataclass
class _Forecast:
    observed: float
    due: float
    expires: float


@dataclass
class _State:
    target: int | None = None
    forecasts: dict[int | str, _Forecast] = field(default_factory=dict)
    tool_finished_at: float | None = None
    terminal: bool = False


class CollaborationPolicy:
    """One cluster's causal collaboration state and auditable counters."""

    def __init__(self, sim, config: dict):
        self.sim = sim
        self.config = dict(config)
        self.mode = self.config["mode"]
        self.states: dict[str, _State] = {}
        self.counts: Counter[str] = Counter()

    @property
    def predictions(self) -> bool:
        return self.mode in {"prediction", "joint", "joint-priority"}

    @property
    def events(self) -> bool:
        return self.mode in {"events", "joint", "joint-priority"}

    @property
    def priority(self) -> bool:
        return self.mode == "joint-priority"

    def _target(self, program: str) -> int | None:
        return getattr(self.sim.front, "program_worker", {}).get(program)

    def observe(self, event: dict, now: float) -> bool:
        """Apply one accepted, nonduplicate signal on the simulator clock."""
        self.counts["received"] += 1
        program = event["program_id"]
        state = self.states.setdefault(program, _State())
        kind = event["event"]
        if kind in {"program.finished", "program.cancelled"}:
            state.terminal = True
            self.states.pop(program, None)
            self.counts["terminal"] += 1
            return False

        enabled = ((kind in {"handoff.forecast", "tool.progress", "tool.finishing",
                             "runtime.restore_eta"} and self.predictions)
                   or (kind in {"turn.started", "tool.started", "tool.finished",
                                "runtime.ready"} and self.events))
        if not enabled:
            self.counts["ignored_by_mode"] += 1
            return False

        target = self._target(program)
        if target is not None:
            state.target = target
        if kind in {"handoff.forecast", "tool.progress", "tool.finishing",
                    "runtime.restore_eta"} and "remaining_s" in event:
            remaining = event["remaining_s"]
            key = event.get("tool_call_id", kind)
            state.forecasts[key] = _Forecast(
                observed=event["observed_at"],
                due=event["observed_at"] + remaining,
                expires=event["observed_at"] + event["valid_for_s"],
            )
            self.counts["forecast_updates"] += 1
        if kind in {"tool.finished", "runtime.ready"}:
            state.tool_finished_at = now
            self.counts["ready_events"] += 1

        forwarded = 0
        for engine in self.sim.engines:
            forwarded += int(engine.collaboration_signal(dict(event), self.config))
        self.counts["overlay_dispatches"] += forwarded
        self.counts["applied"] += 1
        return True

    def planned_worker(self, program: str, now: float) -> int | None:
        self.counts["route_considered"] += 1
        state = self.states.get(program)
        if state is None or state.terminal or state.target is None:
            self.counts["route_no_state"] += 1
            return None
        use_event = (self.events and state.tool_finished_at is not None
                     and now - state.tool_finished_at <= self.config["event_grace_s"])
        use_prediction = False
        if self.predictions:
            use_prediction = any(
                forecast.due - forecast.observed <= self.config["forecast_horizon_s"]
                and now <= forecast.due + self.config["late_grace_s"]
                and now <= forecast.expires + self.config["late_grace_s"]
                for forecast in state.forecasts.values()
            )
        if not (use_event or use_prediction):
            self.counts["route_hint_expired"] += 1
            return None
        self.counts["route_hinted"] += 1
        return state.target

    def routed(self, *, program: str, planned: int | None, chosen: int,
               counterfactual: int | None = None) -> None:
        self.states.setdefault(program, _State()).target = chosen
        if planned is None:
            return
        self.counts["planned_worker_applied"] += 1
        state = self.states.get(program)
        if state is not None:
            # A hint is one-shot.  New CPU lifecycle signals populate the next
            # turn; an old forecast must not steer a later request twice.
            state.forecasts.clear()
            state.tool_finished_at = None
        if counterfactual is not None:
            self.counts["counterfactual_previews"] += 1
            if chosen != counterfactual:
                self.counts["route_changed"] += 1
            else:
                self.counts["route_unchanged"] += 1

    def request_priority(self, call) -> int:
        """Prioritize a causally predicted return in native vLLM.

        Dynamo routing already preserves the previous worker whenever that is
        best, so a planned-worker hint often leaves placement unchanged.  This
        mode uses the same accepted prediction/readiness state to order the
        selected worker's waiting queue.  Lower values run first in vLLM.
        """
        if not self.priority:
            return 0
        if getattr(call, "collaboration_planned", None) is None:
            self.counts["ordinary_priority_requests"] += 1
            return 0
        self.counts["return_priority_requests"] += 1
        return -1

    def release(self, program: str) -> None:
        self.states.pop(program, None)

    def stats(self) -> dict:
        return dict(mode=self.mode, config=dict(self.config), counts=dict(self.counts),
                    live_programs=len(self.states))
