"""Process-isolated supervision for the supported experiment workflow."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import psutil

from clawbox.cube import CubeSandboxClient, OwnedSandboxJournal

from .configuration import dump_experiment
from .spec import ensure_supported_experiment
from .results import FailureCategory, ResultEnvelope, RunStatus, utcnow
from .spec import ExperimentArm, ExperimentSpec, expand_matrix, load_experiment, spec_digest
from .worker import atomic_json, atomic_marker, write_summary


STATE_SCHEMA_VERSION = 1
TERMINAL_STATES = {"succeeded", "failed", "cancelled", "destroyed"}


def is_trial_outcome(result: ResultEnvelope) -> bool:
    """Completed overload outcomes must not be retried until they succeed."""
    correctness = result.correctness
    if correctness.get("cleanup_verified") is not True:
        return False
    if result.status is RunStatus.SUCCEEDED:
        return not correctness.get("native_tool_telemetry_loss_total")
    if result.failure_category is FailureCategory.INFRASTRUCTURE:
        return False
    if result.failure_category in {
        FailureCategory.OOM, FailureCategory.TIMEOUT, FailureCategory.ADMISSION,
    }:
        return True
    return bool(correctness.get("session_failures")) and not (
        correctness.get("arm_interrupted")
        or correctness.get("infrastructure_failure")
    )


def atomic_text(path: Path, value: str) -> None:
    """Replace a text artifact only after its complete contents reach the OS."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    with temporary.open("w", encoding="utf-8", newline="\n") as stream:
        stream.write(value)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)


def process_identity(pid: int | None = None) -> dict[str, Any]:
    process = psutil.Process(pid or os.getpid())
    return {"pid": process.pid, "create_time": process.create_time()}


def process_is_alive(identity: dict[str, Any] | None) -> bool:
    if not identity:
        return False
    try:
        process = psutil.Process(int(identity["pid"]))
        return process.is_running() and abs(
            process.create_time() - float(identity["create_time"])
        ) < 0.01 and process.status() != psutil.STATUS_ZOMBIE
    except (KeyError, TypeError, ValueError, psutil.Error):
        return False


def terminate_process_tree(pid: int, *, grace_seconds: float = 5.0) -> None:
    """Terminate a worker and every child, then force-kill survivors."""
    try:
        parent = psutil.Process(pid)
    except psutil.NoSuchProcess:
        return
    processes = parent.children(recursive=True) + [parent]
    for process in reversed(processes):
        try:
            process.terminate()
        except psutil.NoSuchProcess:
            pass
    _, alive = psutil.wait_procs(processes, timeout=grace_seconds)
    for process in alive:
        try:
            process.kill()
        except psutil.NoSuchProcess:
            pass
    psutil.wait_procs(alive, timeout=grace_seconds)


def read_run_state(run_root: Path) -> dict[str, Any]:
    path = run_root / "run-state.json"
    if not path.is_file():
        raise ValueError(f"run state does not exist: {path}")
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"invalid run state {path}: {exc}") from exc
    if not isinstance(value, dict) or value.get("schema_version") != STATE_SCHEMA_VERSION:
        raise ValueError(f"unsupported run state: {path}")
    return value


def status_for_run(run_root: Path) -> dict[str, Any]:
    state = read_run_state(run_root)
    stored = str(state.get("state") or "unknown")
    alive = process_is_alive(state.get("supervisor"))
    effective = stored
    if stored == "running" and not alive:
        effective = "orphaned"
    return {
        **state,
        "state": effective,
        "stored_state": stored,
        "supervisor_alive": alive,
        "run_root": str(run_root),
    }


def _attempt_task_uid(owner_id: str, attempt_id: str, arm_id: str) -> str:
    suffix = hashlib.sha256(f"{owner_id}\0{attempt_id}\0{arm_id}".encode()).hexdigest()[:20]
    return f"clawbox-{suffix}"


def _synthetic_result(
    arm: ExperimentArm, *, run_id: str, attempt_id: str, task_uid: str,
    experiment_id: str,
    status: RunStatus, detail: str, started_at: Any, artifact_root: Path,
    cleanup_verified: bool,
) -> ResultEnvelope:
    category = (
        FailureCategory.TIMEOUT if status is RunStatus.TIMED_OUT
        else FailureCategory.INFRASTRUCTURE
    )
    return ResultEnvelope(
        run_id=run_id, attempt_id=attempt_id, sandbox_task_uid=task_uid,
        experiment_id=experiment_id, arm=arm,
        provenance={"supervised_worker": True}, status=status,
        failure_category=category, started_at=started_at, completed_at=utcnow(),
        correctness={
            "completed_sessions": 0,
            "failed_sessions": arm.concurrency,
            "validation_passed": False,
            "failure": detail,
            "cleanup_verified": cleanup_verified,
        },
        performance={}, memory={},
        artifacts={
            "worker_stdout": str(artifact_root / "worker.stdout.log"),
            "worker_stderr": str(artifact_root / "worker.stderr.log"),
        },
    )


class ExperimentSupervisor:
    def __init__(self, spec: ExperimentSpec, *, run_id: str, attempt_id: str,
                 owner_id: str, output_root: Path, resume: bool = False,
                 qualification_receipt: dict[str, Any] | None = None,
                 poll_interval_seconds: float = 0.25,
                 cleanup_timeout_seconds: float = 180.0) -> None:
        self.spec = spec
        self.run_id = run_id
        self.attempt_id = attempt_id
        self.owner_id = owner_id
        self.output_root = output_root
        self.resume = resume
        self.qualification_receipt = qualification_receipt
        self.poll_interval_seconds = poll_interval_seconds
        self.cleanup_timeout_seconds = cleanup_timeout_seconds
        ensure_supported_experiment(spec)
        self.state_path = output_root / "run-state.json"
        self.state: dict[str, Any] = {}
        self.results: list[ResultEnvelope] = []

    def _write_state(self) -> None:
        self.state["updated_unix_s"] = time.time()
        atomic_json(self.state_path, self.state)

    def _recover_for_resume(self, state: dict[str, Any]) -> None:
        """Stop and clean any arm whose previous attempt was interrupted."""
        failures: list[str] = []
        recovered: list[str] = []
        for arm_id, arm_state in state.get("arms", {}).items():
            worker = arm_state.get("worker")
            if process_is_alive(worker):
                terminate_process_tree(int(worker["pid"]))
            if arm_state.get("cleanup_verified") is True:
                continue
            task_uid = arm_state.get("task_uid")
            artifact_root = arm_state.get("artifact_root")
            if not task_uid or not artifact_root:
                continue
            artifact_path = Path(artifact_root)
            try:
                cleaned, detail = self._cleanup(
                    task_uid=str(task_uid),
                    journal=artifact_path / "owned-sandboxes.jsonl",
                    artifact_root=artifact_path,
                )
            except Exception as exc:
                cleaned, detail = False, f"{type(exc).__name__}: {exc}"
            arm_state["cleanup_verified"] = cleaned
            arm_state["cleanup_error"] = detail
            if cleaned:
                recovered.append(str(arm_id))
                if arm_state.get("status") == "running":
                    arm_state["status"] = "interrupted"
            else:
                failures.append(f"{arm_id}: {detail or 'cleanup was not verified'}")
        state["resume_recovery"] = {
            "completed_unix_s": time.time(),
            "recovered_arms": recovered,
            "failures": failures,
        }
        atomic_json(self.state_path, state)
        if failures:
            raise RuntimeError(
                "cannot resume until interrupted resources are cleaned: "
                + "; ".join(failures)
            )

    def _initialize(self, arms: list[ExperimentArm]) -> None:
        digest = spec_digest(self.spec)
        if self.resume:
            state = read_run_state(self.output_root)
            if state.get("state") == "running" and process_is_alive(state.get("supervisor")):
                raise RuntimeError(f"run is already active: {self.run_id}")
            if state.get("spec_digest") != digest:
                raise ValueError("resume spec digest does not match the frozen run spec")
            self._recover_for_resume(state)
            if state['attempt_id'] != self.attempt_id:
                atomic_json(self.output_root / 'attempts' / state['attempt_id'] / 'run-state.final.json', state)
            self.state = state
            self.state.update({
                "attempt_id": self.attempt_id,
                "state": "running",
                "failure": None,
                "supervisor": process_identity(),
                "resumed_unix_s": time.time(),
            })
        else:
            if self.output_root.exists():
                raise ValueError(
                    f"result directory already exists: {self.output_root}; "
                    "use experiment resume for an existing run"
                )
            self.output_root.mkdir(parents=True)
            atomic_text(
                self.output_root / "experiment.yaml", dump_experiment(self.spec),
            )
            if self.qualification_receipt is not None:
                atomic_json(
                    self.output_root / "qualification.json",
                    self.qualification_receipt,
                )
            self.state = {
                "schema_version": STATE_SCHEMA_VERSION,
                "run_id": self.run_id,
                "attempt_id": self.attempt_id,
                "owner_id": self.owner_id,
                "experiment_id": self.spec.experiment_id,
                "spec_digest": digest,
                "state": "running",
                "failure": None,
                "supervisor": process_identity(),
                "created_unix_s": time.time(),
                "current_arm_id": None,
                "phase": "initializing",
                "qualification_receipt": (
                    str(self.output_root / "qualification.json")
                    if self.qualification_receipt is not None else None
                ),
                "arms": {
                    arm.arm_id: {
                        "status": "pending", "attempt_id": None,
                        "task_uid": None, "cleanup_verified": False,
                    }
                    for arm in arms
                },
            }
        for arm in arms:
            self.state.setdefault("arms", {}).setdefault(arm.arm_id, {
                "status": "pending", "attempt_id": None,
                "task_uid": None, "cleanup_verified": False,
            })
        self._write_state()

    def _completed_result(self, arm: ExperimentArm) -> ResultEnvelope | None:
        result_path = self.output_root / "arms" / f"{arm.arm_id}.json"
        marker_path = self.output_root / "arms" / f"{arm.arm_id}.complete"
        if not result_path.is_file() or not marker_path.is_file():
            return None
        try:
            result = ResultEnvelope.model_validate_json(result_path.read_text(encoding="utf-8"))
            marker = marker_path.read_text(encoding="ascii").strip()
        except (OSError, ValueError):
            return None
        if (
            is_trial_outcome(result)
            and result.attempt_id == self.attempt_id
            and result.arm.arm_id == arm.arm_id
            and result.arm.spec_digest == arm.spec_digest
            and marker == arm.spec_digest
            and result.correctness.get("cleanup_verified") is True
        ):
            return result
        return None

    def _worker_command(self, frozen_spec: Path, arm: ExperimentArm,
                        task_uid: str, artifact_root: Path) -> list[str]:
        return [
            sys.executable, "-m", "clawbox.experiments.worker",
            "--spec", str(frozen_spec), "--run-id", self.run_id,
            "--attempt-id", self.attempt_id, "--task-uid", task_uid,
            "--output-root", str(artifact_root), "--arm-id", arm.arm_id,
            "--state-root", str(self.output_root / 'attempts' / self.attempt_id / arm.arm_id),
            "--no-summary",
        ]

    def _cleanup(self, *, task_uid: str, journal: Path,
                 artifact_root: Path) -> tuple[bool, str | None]:
        stdout_path = artifact_root / "cleanup.stdout.log"
        stderr_path = artifact_root / "cleanup.stderr.log"
        command = [
            sys.executable, "-m", "clawbox.experiments.supervisor", "cleanup",
            "--journal", str(journal), "--task-uid", task_uid,
        ]
        with stdout_path.open("ab") as stdout, stderr_path.open("ab") as stderr:
            process = subprocess.Popen(command, stdout=stdout, stderr=stderr)
            try:
                return_code = process.wait(timeout=self.cleanup_timeout_seconds)
            except subprocess.TimeoutExpired:
                terminate_process_tree(process.pid)
                return False, (
                    f"cleanup timed out after {self.cleanup_timeout_seconds:g} seconds"
                )
        if return_code:
            return False, f"cleanup process exited with status {return_code}"
        return True, None

    def _store_result(self, result: ResultEnvelope) -> None:
        result_path = self.output_root / "arms" / f"{result.arm.arm_id}.json"
        marker_path = self.output_root / "arms" / f"{result.arm.arm_id}.complete"
        if result_path.exists():
            previous = json.loads(result_path.read_text(encoding='utf-8'))
            if previous['attempt_id'] != result.attempt_id:
                atomic_json(self.output_root / 'attempts' / previous['attempt_id'] / 'results' / result_path.name, previous)
        atomic_json(result_path, result.model_dump(mode="json"))
        if is_trial_outcome(result):
            atomic_marker(marker_path, result.arm.spec_digest)
        else:
            marker_path.unlink(missing_ok=True)

    def _run_arm(self, arm: ExperimentArm, frozen_spec: Path) -> ResultEnvelope:
        started_at = utcnow()
        task_uid = _attempt_task_uid(self.owner_id, self.attempt_id, arm.arm_id)
        artifact_root = self.output_root / "attempts" / self.attempt_id / arm.arm_id
        if artifact_root.exists():
            if 'serving_sim_launch' in arm.inference.configuration:
                raise ValueError('cannot resume partially consumed GPU state; preserve this attempt and use a new run ID')
            if not self.resume:
                raise ValueError(f'attempt already exists: {artifact_root}')
            # Each invocation has new logs/artifacts, while KB and progress have
            # one stable attempt root. Prior evidence and result paths stay valid.
            artifact_root = artifact_root / 'invocations' / f'resume-{time.time_ns()}'
        artifact_root.mkdir(parents=True, exist_ok=False)
        arm_state = self.state["arms"][arm.arm_id]
        arm_state.update({
            "status": "running", "attempt_id": self.attempt_id,
            "task_uid": task_uid, "artifact_root": str(artifact_root),
            "cleanup_verified": False, "started_unix_s": time.time(),
        })
        self.state.update({"current_arm_id": arm.arm_id, "phase": "worker"})
        self._write_state()

        simulator = None
        try:
            if 'serving_sim_launch' in arm.inference.configuration:
                from .serving_sim_process import ServingSimProcess
                from .topology import parse_cpu_list
                launch_cpus = set(arm.inference.configuration['serving_sim_launch']['cpu_affinity'])
                if any(launch_cpus & parse_cpu_list(node.cpus) for node in arm.resources.compute_nodes):
                    raise ValueError('managed simulator CPUs overlap experiment VM compute CPUs')
                simulator = ServingSimProcess(arm.inference.configuration, artifact_root)
                simulator.start()
                arm_state['gpu_service'] = simulator.receipt
                self._write_state()
            result = self._execute_arm(arm, frozen_spec, started_at, task_uid,
                                       artifact_root, arm_state, simulator)
        except BaseException as exc:
            arm_state.update(status='cancelled' if isinstance(exc, KeyboardInterrupt) else 'failed',
                             failure=f'{type(exc).__name__}: {exc}', completed_unix_s=time.time())
            raise
        finally:
            if simulator is not None:
                arm_state['gpu_service'] = simulator.stop()
            self._write_state()

        if simulator is not None:
            gpu = arm_state['gpu_service']
            valid = gpu.get('stopped') and gpu.get('finalized') and not gpu.get('shutdown_error')
            result = result.model_copy(update={'correctness': {
                **result.correctness, 'gpu_service_finalized': bool(valid),
                'gpu_validity': gpu.get('validity'),
            }})
            if not valid:
                result = result.model_copy(update={
                    'status': RunStatus.FAILED, 'failure_category': FailureCategory.INFRASTRUCTURE,
                    'correctness': {**result.correctness, 'validation_passed': False,
                        'gpu_failure': 'GPU shutdown/finalization failed; inspect gpu-service/process.json'},
                })
        self._store_result(result)
        child_result_path = artifact_root / 'arms' / f'{arm.arm_id}.json'
        child_result_path.unlink(missing_ok=True)
        child_result_path.with_suffix('.complete').unlink(missing_ok=True)
        arm_state.update(status=result.status.value, completed_unix_s=time.time(),
                         result=str(self.output_root / 'arms' / f'{arm.arm_id}.json'))
        self._write_state()
        return result

    def _execute_arm(self, arm, frozen_spec, started_at, task_uid, artifact_root,
                     arm_state, simulator=None):
        stdout_path = artifact_root / "worker.stdout.log"
        stderr_path = artifact_root / "worker.stderr.log"
        with stdout_path.open("ab") as stdout, stderr_path.open("ab") as stderr:
            process = subprocess.Popen(
                self._worker_command(frozen_spec, arm, task_uid, artifact_root),
                stdout=stdout, stderr=stderr,
                start_new_session=(os.name != "nt"),
                creationflags=(subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0),
            )
            arm_state["worker"] = process_identity(process.pid)
            self._write_state()
            hard_timeout_seconds = (
                arm.execution.arm_timeout_seconds
                + arm.execution.arm_finalization_timeout_seconds
            )
            deadline = time.monotonic() + hard_timeout_seconds
            last_heartbeat = 0.0
            timed_out = False
            try:
                while process.poll() is None:
                    if simulator is not None:
                        simulator.check()
                    now = time.monotonic()
                    if now >= deadline:
                        timed_out = True
                        terminate_process_tree(process.pid)
                        break
                    if now - last_heartbeat >= 1.0:
                        last_heartbeat = now
                        arm_state["heartbeat_unix_s"] = time.time()
                        event_path = artifact_root / "events" / f"{arm.arm_id}.jsonl"
                        if event_path.exists():
                            stat = event_path.stat()
                            arm_state["semantic_progress"] = {
                                "event_bytes": stat.st_size,
                                "event_modified_unix_s": stat.st_mtime,
                            }
                        self._write_state()
                    time.sleep(self.poll_interval_seconds)
            except BaseException as exc:
                terminate_process_tree(process.pid)
                # A stopped worker cannot run its VM cleanup. Perform the
                # ownership-journal cleanup before propagating cancellation.
                self.state['phase'] = 'cleanup'
                self._write_state()
                verified, error = self._cleanup(
                    task_uid=task_uid,
                    journal=artifact_root / 'owned-sandboxes.jsonl',
                    artifact_root=artifact_root,
                )
                arm_state.update(cleanup_verified=verified, cleanup_error=error,
                    status='cancelled' if isinstance(exc, KeyboardInterrupt) else 'failed',
                    completed_unix_s=time.time())
                self._write_state()
                if not verified:
                    exc.add_note('interrupted arm cleanup failed: '+str(error))
                raise
            return_code = process.poll()

        self.state["phase"] = "cleanup"
        self._write_state()
        cleanup_verified, cleanup_error = self._cleanup(
            task_uid=task_uid,
            journal=artifact_root / "owned-sandboxes.jsonl",
            artifact_root=artifact_root,
        )
        arm_state["cleanup_verified"] = cleanup_verified
        arm_state["cleanup_error"] = cleanup_error

        child_result_path = artifact_root / "arms" / f"{arm.arm_id}.json"
        result: ResultEnvelope | None = None
        if child_result_path.is_file() and not timed_out:
            try:
                candidate = ResultEnvelope.model_validate_json(
                    child_result_path.read_text(encoding="utf-8")
                )
                if (
                    candidate.arm.arm_id != arm.arm_id
                    or candidate.arm.spec_digest != arm.spec_digest
                ):
                    raise ValueError("worker result identity does not match selected arm")
                result = candidate
            except (OSError, ValueError) as exc:
                arm_state["result_error"] = f"{type(exc).__name__}: {exc}"

        if timed_out:
            detail = (
                "worker exceeded arm execution plus finalization timeout of "
                f"{hard_timeout_seconds} seconds"
            )
            result = _synthetic_result(
                arm, run_id=self.run_id, attempt_id=self.attempt_id,
                task_uid=task_uid, experiment_id=self.spec.experiment_id,
                status=RunStatus.TIMED_OUT, detail=detail,
                started_at=started_at, artifact_root=artifact_root,
                cleanup_verified=cleanup_verified,
            )
        elif result is None:
            detail = f"worker exited with status {return_code} without a valid arm result"
            result = _synthetic_result(
                arm, run_id=self.run_id, attempt_id=self.attempt_id,
                task_uid=task_uid, experiment_id=self.spec.experiment_id,
                status=RunStatus.FAILED, detail=detail,
                started_at=started_at, artifact_root=artifact_root,
                cleanup_verified=cleanup_verified,
            )
        elif return_code != 0 and result.status is RunStatus.SUCCEEDED:
            result = result.model_copy(update={
                "status": RunStatus.FAILED,
                "failure_category": FailureCategory.INFRASTRUCTURE,
                "correctness": {
                    **result.correctness,
                    "validation_passed": False,
                    "failure": f"worker exited with status {return_code}",
                },
            })

        if not cleanup_verified:
            result = result.model_copy(update={
                "status": RunStatus.FAILED,
                "failure_category": FailureCategory.INFRASTRUCTURE,
                "correctness": {
                    **result.correctness,
                    "validation_passed": False,
                    "failure": cleanup_error,
                    "cleanup_verified": False,
                },
            })
        else:
            result = result.model_copy(update={
                "correctness": {**result.correctness, "cleanup_verified": True},
            })

        return result

    def run(self) -> list[ResultEnvelope]:
        # SIGTERM must unwind the owned GPU lifecycle just like Ctrl-C.
        import threading
        managed = 'serving_sim_launch' in self.spec.inference.configuration
        install = managed and os.name == 'posix' and threading.current_thread() is threading.main_thread()
        previous = signal.getsignal(signal.SIGTERM) if install else None
        def interrupt(_signum, _frame):
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
            raise KeyboardInterrupt('experiment supervisor terminated')
        if install:
            signal.signal(signal.SIGTERM, interrupt)
        try:
            return self._run_supervised()
        finally:
            if install:
                signal.signal(signal.SIGTERM, previous)

    def _run_supervised(self) -> list[ResultEnvelope]:
        arms = list(expand_matrix(self.spec))
        self._initialize(arms)
        frozen_spec = self.output_root / "experiment.yaml"
        try:
            for arm in arms:
                previous = self._completed_result(arm)
                if previous is not None:
                    self.results.append(previous)
                    self.state["arms"][arm.arm_id]["status"] = previous.status.value
                    continue
                result = self._run_arm(arm, frozen_spec)
                self.results.append(result)
                write_summary(
                    self.output_root, run_id=self.run_id,
                    attempt_id=self.attempt_id, task_uid=self.owner_id,
                    experiment_id=self.spec.experiment_id, results=self.results,
                )
                if not is_trial_outcome(result):
                    break
        except BaseException as exc:
            self.state.update({
                "state": "cancelled" if isinstance(exc, KeyboardInterrupt) else "failed",
                "failure": f"{type(exc).__name__}: {exc}",
                "phase": "terminal", "current_arm_id": None,
            })
            self._write_state()
            raise

        complete = len(self.results) == len(arms) and all(
            item.status is RunStatus.SUCCEEDED for item in self.results
        )
        for arm in arms:
            if self.state["arms"][arm.arm_id]["status"] == "pending":
                self.state["arms"][arm.arm_id]["status"] = "not_run"
        self.state.update({
            "state": "succeeded" if complete else "failed",
            "failure": (None if complete else "one or more trials failed"
                        if len(self.results) == len(arms) else "invalid trial; remaining arms were not run"),
            "phase": "terminal", "current_arm_id": None,
            "completed_unix_s": time.time(),
        })
        write_summary(
            self.output_root, run_id=self.run_id,
            attempt_id=self.attempt_id, task_uid=self.owner_id,
            experiment_id=self.spec.experiment_id, results=self.results,
        )
        self._write_state()
        return self.results


def cleanup_owned_sandboxes(
    journal: Path, task_uid: str, *, cleanup_workers: int = 8,
) -> None:
    client = CubeSandboxClient(
        journal=OwnedSandboxJournal(journal), cleanup_workers=cleanup_workers,
    )
    client.kill_owned_sandboxes(task_uid)
    from .priority import cleanup_priority_domains
    directory=journal.parent/'priority-domains'
    if directory.exists():
        cleanup_priority_domains(directory)
    from .managed_snapshot_cleanup import cleanup_managed_stores
    cleanup_managed_stores(journal.parent)


def cleanup_owned_snapshot_directories(
    journal: Path, task_uid: str, cold_root: Path,
) -> dict[str, int]:
    """Remove only COLD snapshot directories named by this run's journal."""
    sandbox_ids = OwnedSandboxJournal(journal).sandbox_ids(task_uid=task_uid)
    if not cold_root.exists():
        return {"journal_sandboxes": len(sandbox_ids), "removed_directories": 0}
    root = cold_root.resolve(strict=True)
    targets: list[Path] = []
    for sandbox_id in sandbox_ids:
        if not sandbox_id or Path(sandbox_id).name != sandbox_id or sandbox_id in {".", ".."}:
            raise RuntimeError(f"unsafe sandbox ID in cleanup journal: {sandbox_id!r}")
        candidate = root / sandbox_id
        if not candidate.exists():
            continue
        if candidate.is_symlink():
            raise RuntimeError(f"snapshot cleanup target is a symlink: {candidate}")
        target = candidate.resolve(strict=True)
        if target.parent != root or not target.is_dir():
            raise RuntimeError(f"snapshot cleanup target escaped COLD root: {candidate}")
        targets.append(target)
    for target in targets:
        shutil.rmtree(target)
    return {
        "journal_sandboxes": len(sandbox_ids),
        "removed_directories": len(targets),
    }


def cleanup_run(
    run_root: Path, *, cleanup_workers: int = 8,
    cleanup_timeout_seconds: float = 180.0,
) -> dict[str, Any]:
    if cleanup_workers < 1:
        raise ValueError("cleanup_workers must be positive")
    if cleanup_timeout_seconds <= 0:
        raise ValueError("cleanup_timeout_seconds must be positive")
    state = read_run_state(run_root)
    failures: list[str] = []
    cleaned: list[str] = []
    try:
        cleanup_arms = expand_matrix(load_experiment(run_root / "experiment.yaml"))
        cleanup_cold_roots = {
            arm.arm_id: Path(arm.resources.cold_snapshot_root)
            for arm in cleanup_arms
            if arm.resources.cold_snapshot_root
        }
        cleanup_cache_roots = {
            arm.arm_id: Path(arm.resources.warm_snapshot_root) for arm in cleanup_arms
            if arm.execution.snapshot_page_management is not None
            and arm.execution.snapshot_page_management.backend == 'warm_blocks'
        }
        unique_cleanup_cold_roots = set(cleanup_cold_roots.values())
    except Exception:
        # The existing spec-validation block below reports this as a cleanup
        # failure; sandbox destruction must still be attempted first.
        cleanup_cold_roots = {}
        cleanup_cache_roots = {}
        unique_cleanup_cold_roots = set()
    for arm_id, arm in state.get("arms", {}).items():
        task_uid = arm.get("task_uid")
        artifact_root = arm.get("artifact_root")
        if not task_uid or not artifact_root:
            continue
        artifact_path = Path(artifact_root)
        stdout_path = artifact_path / "manual-cleanup.stdout.log"
        stderr_path = artifact_path / "manual-cleanup.stderr.log"
        try:
            command = [
                sys.executable, "-m", "clawbox.experiments.supervisor", "cleanup",
                "--journal", str(artifact_path / "owned-sandboxes.jsonl"),
                "--task-uid", str(task_uid),
                "--workers", str(cleanup_workers),
            ]
            with stdout_path.open("ab") as stdout, stderr_path.open("ab") as stderr:
                process = subprocess.Popen(command, stdout=stdout, stderr=stderr)
                try:
                    return_code = process.wait(timeout=cleanup_timeout_seconds)
                except subprocess.TimeoutExpired as exc:
                    terminate_process_tree(process.pid)
                    raise RuntimeError(
                        f"cleanup timed out after {cleanup_timeout_seconds:g} seconds"
                    ) from exc
            if return_code:
                raise RuntimeError(f"cleanup process exited with status {return_code}")
            cold_root = cleanup_cold_roots.get(arm_id)
            # Older frozen runs can expand to a different arm ID after a
            # spec-model change.  A single configured root is unambiguous;
            # never guess when the frozen experiment names multiple roots.
            if cold_root is None and len(unique_cleanup_cold_roots) == 1:
                cold_root = next(iter(unique_cleanup_cold_roots))
            if cold_root is not None:
                arm["cold_snapshot_cleanup"] = cleanup_owned_snapshot_directories(
                    artifact_path / "owned-sandboxes.jsonl", str(task_uid), cold_root,
                )
            if arm_id in cleanup_cache_roots:
                if process_is_alive(arm.get('worker')):
                    raise RuntimeError('worker still active; abort it before cleaning its WARM cache')
                from .snapshot_cache import cleanup_owned_cache
                arm['warm_cache_cleanup'] = cleanup_owned_cache(
                    cleanup_cache_roots[arm_id], str(state['run_id']), arm_id)
            cleaned.append(arm_id)
            arm["cleanup_verified"] = True
            arm["cleanup_error"] = None
        except Exception as exc:
            failures.append(f"{arm_id}: {type(exc).__name__}: {exc}")
            arm["cleanup_verified"] = False
            arm["cleanup_error"] = str(exc)
        if (artifact_path / 'gpu-service' / 'process.json').exists():
            try:
                from .serving_sim_process import finalize_saved_service
                arm['gpu_service'] = finalize_saved_service(artifact_path / 'gpu-service')
            except Exception as exc:
                failures.append(f'{arm_id} GPU: {type(exc).__name__}: {exc}')
    try:
        spec = load_experiment(run_root / "experiment.yaml")
        storage = spec.resources.snapshot_scheduling_storage
        if storage is not None:
            from .snapshot_scheduling import cleanup_snapshot_run_storage
            cold_roots = {
                arm.arm_id: arm.resources.cold_snapshot_root
                for arm in expand_matrix(spec)
                if arm.resources.cold_snapshot_root
            }
            cleanup_snapshot_run_storage(
                storage, run_id=str(state["run_id"]), arms=state.get("arms", {}),
                cold_snapshot_roots=cold_roots,
            )
    except Exception as exc:
        failures.append(f"snapshot storage: {type(exc).__name__}: {exc}")
    state["state"] = "destroyed" if not failures else "failed"
    state["phase"] = "terminal"
    state["failure"] = None if not failures else "; ".join(failures)
    atomic_json(run_root / "run-state.json", state)
    if failures:
        raise RuntimeError("run cleanup incomplete: " + "; ".join(failures))
    return {"run_id": state["run_id"], "cleaned_arms": cleaned, "state": state["state"]}


def abort_run(
    run_root: Path, *, cleanup_workers: int = 8,
    cleanup_timeout_seconds: float = 180.0,
) -> dict[str, Any]:
    state = read_run_state(run_root)
    identity = state.get("supervisor")
    if process_is_alive(identity):
        spec = load_experiment(run_root / 'experiment.yaml')
        launch = spec.inference.configuration.get('serving_sim_launch')
        if launch and os.name == 'posix':
            psutil.Process(int(identity['pid'])).send_signal(signal.SIGTERM)
            deadline = time.monotonic() + float(launch.get('shutdown_timeout_seconds', 720)) + cleanup_timeout_seconds + 30
            while process_is_alive(identity) and time.monotonic() < deadline:
                time.sleep(.5)
        if process_is_alive(identity):
            terminate_process_tree(int(identity["pid"]))
    result = cleanup_run(
        run_root, cleanup_workers=cleanup_workers,
        cleanup_timeout_seconds=cleanup_timeout_seconds,
    )
    state = read_run_state(run_root)
    for arm in state.get("arms", {}).values():
        if arm.get("status") in {"pending", "running"}:
            arm["status"] = "cancelled"
    state["state"] = "cancelled"
    state["failure"] = "cancelled by user"
    atomic_json(run_root / "run-state.json", state)
    return {**result, "state": "cancelled"}


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    cleanup = sub.add_parser("cleanup")
    cleanup.add_argument("--journal", type=Path, required=True)
    cleanup.add_argument("--task-uid", required=True)
    cleanup.add_argument("--workers", type=int, default=8)
    args = parser.parse_args(argv)
    if args.command == "cleanup":
        try:
            cleanup_owned_sandboxes(
                args.journal, args.task_uid, cleanup_workers=args.workers,
            )
        except Exception as exc:
            print(f"cleanup failed: {type(exc).__name__}: {exc}", file=sys.stderr)
            return 1
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
