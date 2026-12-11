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
from pathlib import Path


MODES = (
    "off", "events", "events-priority", "prediction", "prediction-priority",
    "joint", "joint-priority", "joint-sjf", "joint-kv",
)


def configure_collaboration(
    cfg: dict,
    mode: str,
    *,
    forecast_horizon_s: float = 120.0,
    event_grace_s: float = 5.0,
    late_grace_s: float = 2.0,
    short_output_tokens: int = 128,
) -> None:
    if mode not in MODES:
        raise ValueError(f"collaboration_policy must be one of {MODES}")
    values = (forecast_horizon_s, event_grace_s, late_grace_s)
    if any(isinstance(value, bool) or not math.isfinite(value) or value <= 0 for value in values):
        raise ValueError("collaboration timing values must be positive finite seconds")
    if isinstance(short_output_tokens, bool) or not isinstance(short_output_tokens, int) or short_output_tokens <= 0:
        raise ValueError("collaboration short-output threshold must be a positive integer")
    cfg["collaboration"] = dict(
        mode=mode,
        forecast_horizon_s=float(forecast_horizon_s),
        event_grace_s=float(event_grace_s),
        late_grace_s=float(late_grace_s),
        short_output_tokens=short_output_tokens,
    )
    cfg["collaboration_policy"] = mode
    cfg["validity"]["collaboration_policy"] = mode
    if mode == "joint-kv":
        scheduling = cfg.get("scheduling_policy")
        if scheduling not in {"thunderagent", "continuum"}:
            raise ValueError("joint-kv requires thunderagent or continuum")
        if scheduling == "thunderagent":
            from serving_sim.policies.config import install_continuum_overlay
            profile = (Path(__file__).resolve().parents[1] / "params" / "continuum"
                       / "qwen36-r2-sim-prefill.json")
            cfg["policy"]["collaboration_kv_retention"] = install_continuum_overlay(
                cfg, profile, retention_only=True,
            )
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
        return self.mode in {
            "prediction", "prediction-priority", "joint", "joint-priority", "joint-sjf",
            "joint-kv",
        }

    @property
    def events(self) -> bool:
        return self.mode in {
            "events", "events-priority", "joint", "joint-priority", "joint-sjf",
            "joint-kv",
        }

    @property
    def priority(self) -> bool:
        return self.mode in {"events-priority", "prediction-priority", "joint-priority"}

    @property
    def sjf(self) -> bool:
        return self.mode == "joint-sjf"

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

        # A joint-kv update is meaningful only on the worker that most
        # recently served this program: that is where its reusable KV lives
        # and where ThunderAgent's session affinity will send the return.
        # Broadcasting to every card makes the other cards scan for a pin
        # that cannot exist, consuming the single-core simulator loop without
        # adding any retention benefit.
        engines = self.sim.engines
        if self.mode == "joint-kv":
            engine = getattr(self.sim.front, "engine", {}).get(target)
            if engine is None:
                self.counts["overlay_no_target"] += 1
                engines = ()
            else:
                self.counts["overlay_targeted"] += 1
                engines = (engine,)

        forwarded = 0
        for engine in engines:
            forwarded += int(engine.collaboration_signal(dict(event), self.config))
        self.counts["overlay_dispatches"] += forwarded
        self.counts["applied"] += 1
        return True

    def _eligible_return(self, program: str, now: float) -> bool:
        state = self.states.get(program)
        if state is None or state.terminal:
            return False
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
        return use_event or use_prediction

    def causal_return(self, program: str, now: float) -> bool:
        """Mark a request whose CPU dependency causally became ready.

        Joint-SJF deliberately leaves ThunderAgent's classifier and worker
        selection untouched.  The side channel only identifies the next
        request as a return from CPU work; the GPU's declared output budget
        then decides whether it joins the short-request priority class.
        """
        self.counts["causal_return_considered"] += 1
        if not self.sjf or not self._eligible_return(program, now):
            self.counts["causal_return_unmarked"] += 1
            return False
        self.counts["causal_return_marked"] += 1
        return True

    def thunderagent_rescue(self, call, now: float) -> bool:
        """Rescue only a short exact return that ThunderAgent actually held.

        The normal classifier always runs first.  Bypassing it only after an
        observed deferral avoids perturbing the lifecycle and capacity model
        for the large majority of requests that ThunderAgent admits normally.
        """
        if not self.sjf:
            return False
        state = self.states.get(call.job)
        exact_ready = (
            state is not None
            and not state.terminal
            and state.tool_finished_at is not None
            and now - state.tool_finished_at <= self.config["event_grace_s"]
        )
        if not exact_ready:
            self.counts["ta_rescue_not_ready"] += 1
            return False
        if call.O > self.config["short_output_tokens"]:
            self.counts["ta_rescue_long_return"] += 1
            return False
        self.counts["ta_rescue_requests"] += 1
        return True

    def planned_worker(self, program: str, now: float) -> int | None:
        self.counts["route_considered"] += 1
        if self.sjf or self.mode == "joint-kv":
            self.counts["route_hint_disabled"] += 1
            return None
        state = self.states.get(program)
        if state is None or state.terminal or state.target is None:
            self.counts["route_no_state"] += 1
            return None
        if not self._eligible_return(program, now):
            self.counts["route_hint_expired"] += 1
            return None
        self.counts["route_hinted"] += 1
        return state.target

    def routed(self, *, program: str, planned: int | None, chosen: int,
               counterfactual: int | None = None, causal_returned: bool = False) -> None:
        self.states.setdefault(program, _State()).target = chosen
        if planned is None and not causal_returned:
            return
        if planned is not None:
            self.counts["planned_worker_applied"] += 1
        state = self.states.get(program)
        if state is not None:
            # A hint is one-shot.  New CPU lifecycle signals populate the next
            # turn; an old forecast must not steer a later request twice.
            state.forecasts.clear()
            state.tool_finished_at = None
        if planned is not None and counterfactual is not None:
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
        if not (self.priority or self.sjf):
            return 0
        causal = (getattr(call, "collaboration_returned", False) if self.sjf
                  else getattr(call, "collaboration_planned", None) is not None)
        if not causal:
            self.counts["ordinary_priority_requests"] += 1
            return 0
        if self.sjf and call.O > self.config["short_output_tokens"]:
            self.counts["long_return_requests"] += 1
            return 0
        if self.sjf:
            self.counts["short_return_requests"] += 1
        self.counts["return_priority_requests"] += 1
        return -1

    def release(self, program: str) -> None:
        self.states.pop(program, None)

    def stats(self) -> dict:
        return dict(mode=self.mode, config=dict(self.config), counts=dict(self.counts),
                    live_programs=len(self.states))
