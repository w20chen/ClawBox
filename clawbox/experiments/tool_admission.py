"""Tool admission, from a command prediction to a verified SSH endpoint."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
from itertools import pairwise
import math
from pathlib import Path
import shlex
import time
from typing import Any, Callable, TYPE_CHECKING

from clawbox.common.execution import LifecycleError
from .pressure import locate_cgroup
from .control_timing import operation, span, trace_callback
from .memory import SandboxRSSSampler
from .openclaw_driver import (NativeSSHRoute, native_ssh_host_key_alias, openclaw_real_ssh_path,
                              ssh_control_directory)
from .prediction import PredictionUnavailable
from .priority import tool_call_cpu_applies, tool_duration_prediction
from .session_binding import SessionResources, tool_lifecycle_lock
from .spec import AdmissionPolicy, ExperimentArm
from .tool_completion import ToolReservations

if TYPE_CHECKING:
    from clawbox.cube import CubeSandboxLifecycle
    from .measurements import EventWriter
    from .policy import PolicyCoordinator
    from .watermark import WatermarkController


@dataclass(slots=True)
class ToolRoute:
    """Shared by startup warmup, GPU prewarm and demand restore."""

    route: NativeSSHRoute | None
    needs_preflight: bool = True
    control_persist_seconds: int = 0

    def invalidate(self) -> None:
        self.route = None
        self.needs_preflight = True

    def prepare_restored(self, *, bridge, resolve, pool, runtime_executor, coordinator, session_id,
                         request_id, execution_id, timeout, events, on_response=False) -> None:
        """Caller holds the Tool gate or lifecycle lock through both probes."""
        started = time.monotonic()
        self.invalidate()
        phase = 'prewarm' if request_id is not None and not on_response else 'restore'
        if pool is None:
            # Verify before the admission wait can release the lifecycle lock.
            # Memory queueing and a later command's arrival are not route costs.
            bridge()
            route = resolve(phase)
            check_tool_identity(runtime_executor, route, session_id, execution_id,
                                timeout, events, request_id=request_id, on_response=on_response,
                                control_persist_seconds=self.control_persist_seconds)
        else:
            route = resolve(phase)
            # Bridge setup runs in Tool, the independent SSH probe in Runtime.
            probe = pool.submit(check_tool_identity, runtime_executor, route, session_id,
                                execution_id, timeout, events, request_id=request_id, on_response=on_response,
                                control_persist_seconds=self.control_persist_seconds)
            try:
                bridge()
            finally:
                # Even a failed bridge must not leave an old-generation SSH command
                # running after the lifecycle fence opens.
                probe.result()
        # One elapsed interval includes route resolution and the slower parallel
        # branch. The bridge-only event is still used for stage reporting.
        elapsed = time.monotonic() - started
        coordinator.observe_restore_ready(session_id, 'tool', elapsed)
        events.write({
            'event': 'tool_route_ready', 'session_id': session_id,
            **({'request_id': request_id} if request_id is not None
               else {'execution_id': execution_id}),
            'sandbox_id': route.sandbox_id, 'endpoint_epoch': route.epoch,
            'service_seconds': elapsed,
        })
        self.route = route
        self.needs_preflight = False


def native_ssh_identity_command(route: NativeSSHRoute, session_id: str, *,
                                control_persist_seconds: int = 0) -> str:
    """Build the strict identity probe used before Agent Tool execution."""
    identity_file = f"/state/openclaw/{session_id}/ssh/id_ed25519"
    known_hosts_file = f"/state/openclaw/{session_id}/ssh/known_hosts"
    endpoint_host = f"[{route.host}]" if ":" in route.host else route.host
    alias = native_ssh_host_key_alias(route.sandbox_id)
    control = []
    if control_persist_seconds:
        # The shim uses this exact key. Force a new authenticated master for
        # the probe. Only subsequent calls on this route may attach to it.
        key = f"{route.sandbox_id}:{route.epoch}:{route.host}:{route.port}:{alias}"
        path = ssh_control_directory(session_id) + "/tool-" + hashlib.sha256(key.encode()).hexdigest()[:24]
        control = ["-o", "ControlMaster=yes", "-o", f"ControlPersist={control_persist_seconds}",
                   "-o", f"ControlPath={path}"]
    return shlex.join([
        openclaw_real_ssh_path(session_id), "-i", identity_file,
        "-o", f"UserKnownHostsFile={known_hosts_file}",
        "-o", "StrictHostKeyChecking=yes",
        "-o", "UpdateHostKeys=no",
        "-o", f"HostKeyAlias={alias}", *control,
        "-o", "BatchMode=yes", "-o", "ConnectTimeout=2",
        "-p", str(route.port), f"executor@{endpoint_host}",
        'printf %s "$TASK_ID"',
    ])


def check_tool_identity(runtime_executor, route, session_id, execution_id, timeout, events,
                        *, request_id=None, on_response=False, control_persist_seconds=0):
    # Use the preserved SSH binary. Calling the Agent shim would recursively
    # request admission while holding this session's lifecycle lock.
    command = native_ssh_identity_command(route, session_id,
                                          control_persist_seconds=control_persist_seconds)
    started = time.monotonic()
    last_error = None
    # A restored endpoint can miss the first SSH connection under load.
    # Retry transport once during preparation. A successful command with a
    # different identity must leave the speculative route invalid immediately.
    speculative = request_id is not None and not on_response
    limit = 2 if speculative else max(30, min(120, int(timeout * 2)))
    for attempt in range(1, limit + 1):
        try:
            candidate = runtime_executor.execute(command, 30)
        except Exception as exc:
            last_error = exc
            reason = type(exc).__name__
        else:
            last_error = None
            if candidate.exit_code == 0 and candidate.stdout.strip() == session_id:
                events.write({
                    "event": "native_ssh_identity_ready", "session_id": session_id,
                    **({'on_response': True} if on_response else {}),
                    **({"request_id": request_id} if request_id is not None
                       else {"execution_id": execution_id}),
                    "sandbox_id": route.sandbox_id,
                    "endpoint_epoch": route.epoch, "attempts": attempt,
                    "control_persist_seconds": control_persist_seconds,
                    "service_seconds": time.monotonic() - started,
                })
                return
            reason = 'identity mismatch' if candidate.exit_code == 0 else f'exit {candidate.exit_code}'
            if request_id is not None and candidate.exit_code == 0:
                break
        if attempt < limit:
            time.sleep(0.5)
    raise RuntimeError(
        "native SSH endpoint did not present the intended Tool "
        f"identity for {session_id} after {attempt} attempts ({reason}, epoch {route.epoch})"
    ) from last_error


def wait_for_admission_without_lifecycle_lock(
    lifecycle_lock: Any, operation: Any,
) -> Any:
    """Run a blocking memory admission while its completion path stays runnable.

    The caller owns ``lifecycle_lock`` through a surrounding context manager.
    Reacquiring in ``finally`` preserves that context even when admission fails.
    """
    lifecycle_lock.release()
    try:
        return operation()
    finally:
        with span('admission.lifecycle_reacquire'):
            lifecycle_lock.acquire()


@operation('prepare.total')
def prepare_tool_admission(
    restore: Callable,
    arm: ExperimentArm,
    session_id: str,
    lifecycle: CubeSandboxLifecycle,
    coordinator: PolicyCoordinator,
    events: EventWriter,
    watermark_controller: WatermarkController | None,
    amount_mib: int,
    *,
    wait_for_admission: Callable[[Callable[[], float]], float],
    tool_profile_key=None,
    on_restored: Callable[[], None] | None = None,
) -> tuple[int, int, str, float, bool]:
    """Restore first, then reserve growth in its actual allocation tier."""
    restored_tool = not lifecycle.resident
    bypass_limit_mib = getattr(
        getattr(arm, "resources", None),
        "small_tool_admission_bypass_mib", 0,
    )
    small_bypass = (
        bypass_limit_mib > 0 and amount_mib <= bypass_limit_mib
    )
    fast_local = bool(
        small_bypass
        or (
            not restored_tool
            and watermark_controller is not None
            and watermark_controller.progress_fits_below_low(amount_mib)
        )
    )
    early_active = restored_tool or (
        watermark_controller is not None and not fast_local
    )
    if early_active:
        with span('prepare.mark_active'):
            coordinator.set_tool_active(session_id, True)
    if restored_tool:
        restore_options = ({'tool_profile_key': tool_profile_key}
                           if tool_profile_key is not None else {})
        restore(
            arm, session_id, lifecycle, coordinator, events, **restore_options)
        # The reservation wait releases the caller's lifecycle lock. Replace
        # the old route first so another admission cannot reuse the previous
        # generation's endpoint while this request waits for memory.
        if on_restored is not None:
            on_restored()

    local_amount = amount_mib
    accounted_amount = amount_mib
    admission_memory_tier = "local"
    if (
        not fast_local and
        watermark_controller is not None
        and watermark_controller.route_progress_to_shared(
            lifecycle, amount_mib, session_id=session_id,
        )
    ):
        local_amount = 0
        admission_memory_tier = "shared"
    if small_bypass:
        local_amount = 0
        accounted_amount = 0
        admission_memory_tier = "unaccounted-small"

    # The caller drops its lifecycle lock during this wait so completion can
    # publish the result and release the preceding Tool claim.
    with span(
        'prepare.reserve', fast_local=fast_local,
        restored_tool=restored_tool, tier=admission_memory_tier,
        small_bypass=small_bypass,
    ):
        admission_wait = wait_for_admission(
            lambda: (
                coordinator.begin_unaccounted_tool(
                    session_id, already_active=early_active,
                )
                if small_bypass else
                coordinator.begin_tool_admission(
                    session_id,
                    local_amount,
                    arm.execution.arm_timeout_seconds,
                    total_mib=accounted_amount,
                    already_active=early_active,
                )
            )
        )
    # Failed-session cleanup can close the VM while this callback releases
    # the lifecycle lock to wait. Do not return an admission for that VM,
    # and release the newly acquired claim before propagating the failure.
    if not lifecycle.resident:
        coordinator.release(
            session_id, local_amount, total_mib=accounted_amount,
        )
        raise LifecycleError("Tool VM became unavailable while waiting for admission")
    return (
        local_amount, accounted_amount, admission_memory_tier,
        admission_wait, restored_tool,
    )


def tool_reservation_mib(arm: ExperimentArm, *,
                         prediction: dict[str, Any] | None = None) -> int:
    if arm.policy.admission is AdmissionPolicy.OFF:
        return 0
    if prediction and prediction.get('prediction_source') == 'non_command_fixed_host_budget':
        # This is an explicit common budget, not a model estimate. Scaling
        # it only in the predicted arm confounds admission comparisons.
        return int(arm.resources.non_command_tool_memory_mib
                   or arm.resources.static_tool_memory_mib)
    if arm.policy.admission is AdmissionPolicy.FIXED:
        return int(arm.resources.static_tool_memory_mib)
    if not prediction or prediction.get('admission_prediction_target') != 'host_cgroup_memory_current_increment':
        raise PredictionUnavailable('predicted admission requires calibrated host cgroup growth')
    value = prediction.get('predicted_incremental_memory_mib')
    if isinstance(value, bool) or not isinstance(value, (int,float)) or not math.isfinite(value) or value < 0:
        raise PredictionUnavailable('invalid predicted host memory increment')
    return max(0, math.ceil(value * arm.resources.prediction_reservation_scale))


def bind_tool_admission(
    *, session_id, index, resources: SessionResources, reservations: ToolReservations,
    lifecycle, tool_sandbox, client, runtime_executor, runtime_memory,
    route_cache: ToolRoute, resolve_native_ssh_route, prepare_restored_tool, restore,
    wait_lock, tool_prewarm_gate, events, priority_domain, access_tracker,
    prediction_provider, prediction_buffer, progress_control, progress_event,
    signals, policy_control, admission_eta, gpu_scheduler_bridge,
):
    """Bind once per session, sharing the reservation ledger with completion."""
    active_reservations = reservations.active
    admitted_routes = reservations.routes
    host_rss_samplers = reservations.samplers
    active_cpu_placements = reservations.cpu_placements
    pending_admissions = reservations.pending
    reservation_lock = reservations.lock

    def wait_for_memory(operation):
        return wait_for_admission_without_lifecycle_lock(wait_lock, operation)

    @trace_callback('tool_admission_timing', events.write, session_id)
    def admit_openclaw_tool(request: dict[str, Any]) -> dict[str, Any]:
        arm = resources.arm
        control_marks = {"started": time.monotonic()}
        execution_id = str(request["execution_id"])
        identity = (signals.tool_identity(execution_id, str(request.get('operation') or 'exec'))
                    if signals.coordinated else None)
        logical_identity = {name: request.get(name) for name in (
            'logical_session_id', 'session_key', 'agent_id', 'tool_call_id', 'run_id')
            if request.get(name) is not None}
        if progress_control:
            progress_control.event(session_id, 'ready', execution_id)
        execution_scope = str(
            request.get("execution_scope") or "agent-tool"
        )
        command = request.get("command")
        managed_command = (execution_scope == "agent-tool"
                           and request.get("operation") != "filesystem")
        live_progress_adapter = None
        if gpu_scheduler_bridge and managed_command and isinstance(command, str):
            from clawbox.clawtune_integration import use_clawtune
            use_clawtune()
            from clawtune_sidecar.tool_progress import ToolProgress, adapter_for
            adapter = adapter_for(command)
            if (type(adapter).observe is not ToolProgress.observe
                    or type(adapter).exact_remaining is not ToolProgress.exact_remaining):
                live_progress_adapter = type(adapter).__name__
        tool_access_profile_key = None
        if access_tracker is not None:
            from .tool_access import tool_profile_key
            tool_access_profile_key = tool_profile_key(
                request.get('operation'), command)
        prediction = None
        if managed_command:
            from .prediction import resolve_command_prediction
            prediction = resolve_command_prediction(arm, request, prediction_provider)
        elif arm.policy.admission in {AdmissionPolicy.PREDICTED, AdmissionPolicy.FIXED}:
            fixed_budget = (arm.resources.non_command_tool_memory_mib
                            or arm.resources.static_tool_memory_mib)
            if fixed_budget is None:
                raise PredictionUnavailable('non-command operations require an explicit fixed host budget')
            prediction = {
                'prediction_source': 'non_command_fixed_host_budget',
                'admission_prediction_target': 'host_cgroup_memory_current_increment',
                'predicted_incremental_memory_mib': fixed_budget}
        if runtime_memory is not None:
            runtime_memory.check()
        amount = tool_reservation_mib(arm, prediction=prediction)
        host_sampler = None
        reservation_acquired = False
        cpu_placement_acquired = False
        if admission_eta or identity is not None:
            try:
                estimate = tool_duration_prediction(prediction, source='lattice')
                duration = estimate['predicted_duration_seconds']
            except ValueError:
                duration = None
            if admission_eta:
                policy_control.forecaster.predicted(
                    session_id, execution_id, duration=duration, memory=amount,
                )
            if identity is not None and duration is not None:
                p90_ms = public_tail = None
                if (gpu_scheduler_bridge and signals.exec_pending is not None
                        and managed_command and request.get('operation') == 'exec'
                        and isinstance(command, str) and live_progress_adapter is None):
                    # Use the same selected receipt as P50, without another KB query.
                    model = estimate['duration_prediction_model']
                    if signals.exec_eta.conditional:
                        public_tail = prediction.get('exec_tail_seconds')
                    if signals.exec_eta.p90 and model in ('tool', 'lattice'):
                        p90_ms = prediction['models'][model]['targets']['duration_ms'].get('p90')
                signals.forecast_tool(execution_id, identity, duration, p90_ms=p90_ms,
                                      public_tail=public_tail,
                                      has_adapter=(live_progress_adapter is not None
                                                   and request.get('operation') == 'exec'))
        with reservation_lock:
            pending_admissions.add(execution_id)
        events.write({'event': 'tool_admission_queued',
                      'session_id': session_id,
                      'execution_id': execution_id,
                      'execution_scope': execution_scope,
                      'operation': request.get('operation'),
                      **logical_identity})
        control_marks["prediction_and_queue"] = time.monotonic()
        with tool_lifecycle_lock(tool_prewarm_gate, wait_lock):
            # A peer handoff can finish between prediction and this lock.
            # The pending admission now prevents a second migration.
            arm = resources.arm
            coordinator = resources.coordinator
            control_marks["lifecycle_lock"] = time.monotonic()
            try:
                # Claim the session before routing memory. Otherwise
                # checkpoint/restore can reset a just-borrowed VM to
                # LOCAL while this request carries a zero LOCAL claim.
                (
                    local_amount,
                    accounted_amount,
                    admission_memory_tier,
                    admission_wait,
                    _,
                ) = prepare_tool_admission(
                    restore, arm, session_id, lifecycle, coordinator, events,
                    resources.controller, amount,
                    wait_for_admission=wait_for_memory,
                    tool_profile_key=tool_access_profile_key,
                    on_restored=lambda: prepare_restored_tool(execution_id=execution_id),
                )
                reservation_acquired = True
                control_marks["memory_prepare"] = time.monotonic()
                # Recheck the cached mapping after the reservation wait.
                # A successful restore already verified the current endpoint.
                current_sandbox = lifecycle.sandbox
                if current_sandbox is None:
                    raise LifecycleError("Tool VM closed during admission")
                current_sandbox_id = client.sandbox_id(current_sandbox)
                if (route_cache.route is None
                        or route_cache.route.sandbox_id != current_sandbox_id):
                    route_cache.route = resolve_native_ssh_route("admit")
                    route_cache.needs_preflight = True
                route = route_cache.route
                if route_cache.needs_preflight:
                    check_tool_identity(
                        runtime_executor, route, session_id, execution_id,
                        arm.execution.command_timeout_seconds, events,
                        control_persist_seconds=route_cache.control_persist_seconds,
                    )
                    route_cache.needs_preflight = False
                control_marks["restore_and_route"] = time.monotonic()
                memory_baseline_timing = coordinator.bind_tool_memory(session_id)
                control_marks["memory_baseline"] = time.monotonic()
                if (arm.execution.tool_call_cpu_policy != 'c0'
                        and tool_call_cpu_applies(execution_scope, request.get('operation'),
                            track_all_calls=arm.execution.mpam_class_policy is not None)):
                    placement_event = priority_domain.acquire_tool_call(
                        index, execution_id, vcpus=tool_sandbox.vcpu,
                        prediction=prediction,
                        repository=arm.case.repository or arm.case.case_id,
                    )
                    cpu_placement_acquired = bool(
                        placement_event
                        and placement_event.get('release_required', True)
                    )
                control_marks["cpu_placement"] = time.monotonic()
                cgroup = (priority_domain.leaves[index, 'tool'] if priority_domain is not None
                          else locate_cgroup(route.sandbox_id, Path(arm.resources.local_memory_cgroup)))
                host_sampler = SandboxRSSSampler(route.sandbox_id,
                    scheduler_vcpus=(tool_sandbox.vcpu
                        if arm.execution.tool_host_scheduler_observation else None),
                    cgroup=cgroup)
                host_sampler.start()
                control_marks["sampler_start"] = time.monotonic()
                if access_tracker is not None:
                    access_tracker.begin(lifecycle, execution_id, cgroup, tool_access_profile_key)
                with reservation_lock:
                    if execution_scope == "agent-tool":
                        lifecycle.claim_first_tool_after_restore(execution_id)
                    pending_admissions.discard(execution_id)
                    active_reservations[execution_id] = (
                        local_amount, accounted_amount,
                    )
                    admitted_routes[execution_id] = route
                    host_rss_samplers[execution_id] = host_sampler
                    if cpu_placement_acquired:
                        active_cpu_placements.add(execution_id)
            except Exception as exc:
                if host_sampler is not None:
                    try:
                        host_sampler.stop()
                    except Exception as stop_error:
                        exc.add_note(f"Tool sampler cleanup failed: {stop_error}")
                if access_tracker is not None:
                    access_tracker.finish(lifecycle, execution_id, cancelled=True)
                progress_event('complete', execution_id)
                with reservation_lock:
                    pending_admissions.discard(execution_id)
                events.write({
                    "event": "tool_admission_failed",
                    "session_id": session_id,
                    "execution_id": execution_id,
                    "error_type": type(exc).__name__,
                    "error": str(exc),
                    "reservation_acquired": reservation_acquired,
                    "cpu_placement_acquired": cpu_placement_acquired,
                })
                if cpu_placement_acquired:
                    priority_domain.release_tool_call(execution_id)
                if reservation_acquired:
                    coordinator.release(
                        session_id, local_amount,
                        total_mib=accounted_amount,
                    )
                with reservation_lock:
                    coordinator.set_tool_active(
                        session_id,
                        bool(active_reservations or pending_admissions),
                    )
                raise
        prediction_record = dict(prediction or {})
        prediction_record.setdefault(
            "canonical_prediction_key",
            f"sha256:{request['command_sha256']}",
        )
        prediction_record.setdefault(
            "prediction_source", f"policy_{arm.policy.admission.value}"
        )
        prediction_record.setdefault("fallback_level", "not_applicable")
        prediction_record.setdefault(
            "predicted_incremental_memory_mib",
            None if arm.policy.admission is AdmissionPolicy.OFF else float(amount)
        )
        prediction_record.update({
            "session_id": session_id,
            "execution_id": execution_id,
            "command_sha256": request["command_sha256"],
            "operation": request.get("operation"),
            "execution_scope": execution_scope,
            **logical_identity,
            "actual_measured_memory_mib": None,
            "admitted_reservation_mib": accounted_amount,
            "prediction_reservation_scale": arm.resources.prediction_reservation_scale,
            "local_admitted_reservation_mib": local_amount,
            "admission_memory_tier": admission_memory_tier,
            "admission_blocked_seconds": admission_wait,
        })
        prediction_buffer.append(prediction_record)
        control_marks["bookkeeping"] = time.monotonic()
        control_stages = {name: end - start
                          for (_, start), (name, end) in pairwise(control_marks.items())}
        events.write({
            "event": "tool_admitted", "session_id": session_id,
            "control_stage_seconds": control_stages,
            "memory_baseline_timing": memory_baseline_timing,
            "sampler_startup_timing": host_sampler.startup_timing,
            "control_total_seconds": control_marks['bookkeeping']-control_marks['started'],
            "execution_id": execution_id,
            "execution_scope": execution_scope,
            **logical_identity,
            "operation": request.get("operation"),
            "command_sha256": request["command_sha256"],
            "prediction_key": prediction_record.get("canonical_prediction_key"),
            "prediction_source": prediction_record.get("prediction_source"),
            "fallback_level": prediction_record.get("fallback_level"),
            "predicted_memory_mib": prediction_record.get(
                "predicted_incremental_memory_mib"
            ),
            "admitted_memory_mib": accounted_amount,
            "local_admitted_memory_mib": local_amount,
            "admission_memory_tier": admission_memory_tier,
            "admission_blocked_seconds": admission_wait,
            "progress_adapter": live_progress_adapter,
            "endpoint_sandbox_id": route.sandbox_id,
            "endpoint_epoch": route.epoch,
            "endpoint_host": route.host,
            "endpoint_port": route.port,
        })
        return {
            "decision": "ADMIT", "admitted_memory_mib": accounted_amount,
            "notify_execution_start": bool((managed_command and admission_eta)
                                           or (progress_control and arm.policy.runtime_control.adaptive)
                                           or arm.inference.backend.value == 'serving_sim'),
            "signal_progress": live_progress_adapter is not None,
            "progress_adapter": live_progress_adapter,
            "progress_timeout_seconds": arm.execution.policy_progress_timeout_seconds,
            "local_admitted_memory_mib": local_amount,
            "admission_memory_tier": admission_memory_tier,
            "admission_blocked_seconds": admission_wait,
            "sandbox_id": route.sandbox_id, "epoch": route.epoch,
            "container_port": route.container_port,
            "host": route.host, "port": route.port,
        }

    return admit_openclaw_tool
