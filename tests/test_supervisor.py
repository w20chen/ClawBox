from __future__ import annotations
from experiment_fixtures import worker_fixture

import json
import sys
import pytest
from pathlib import Path

from clawbox.cube import OwnedSandboxJournal, Ownership
from clawbox.experiments.results import ResultEnvelope, RunStatus, utcnow
from clawbox.experiments.spec import expand_matrix, load_experiment
from clawbox.experiments.supervisor import (
    ExperimentSupervisor, cleanup_owned_snapshot_directories, status_for_run,
)
from clawbox.experiments.worker import atomic_json, atomic_marker


class _NoCubeSupervisor(ExperimentSupervisor):
    def _cleanup(self, *, task_uid: str, journal: Path,
                 artifact_root: Path) -> tuple[bool, str | None]:
        return True, None


class _HangingWorkerSupervisor(_NoCubeSupervisor):
    def _worker_command(self, frozen_spec, arm, task_uid, artifact_root):
        return [sys.executable, "-c", "import time; time.sleep(60)"]


class _BrokenWorkerSupervisor(_NoCubeSupervisor):
    def _worker_command(self, frozen_spec, arm, task_uid, artifact_root):
        return [sys.executable, '-c', 'raise RuntimeError("infrastructure failure")']


class _ResultWorkerSupervisor(_NoCubeSupervisor):
    def _worker_command(self, frozen_spec, arm, task_uid, artifact_root):
        result = ResultEnvelope(
            run_id=self.run_id, attempt_id=self.attempt_id,
            sandbox_task_uid=task_uid, experiment_id=self.spec.experiment_id,
            arm=arm, status=RunStatus.SUCCEEDED,
            started_at=utcnow(), completed_at=utcnow(),
            correctness={"validation_passed": True},
            performance={"large_raw_series": list(range(1000))},
        )
        child = artifact_root / "arms" / f"{arm.arm_id}.json"
        atomic_json(child, result.model_dump(mode="json"))
        atomic_marker(child.with_suffix(".complete"), arm.spec_digest)
        return [sys.executable, "-c", "pass"]


def test_snapshot_cleanup_is_limited_to_journal_owner(tmp_path: Path) -> None:
    journal = OwnedSandboxJournal(tmp_path / "owned.jsonl")
    owner = Ownership("run", "attempt", "task", "experiment", "session", "policy")
    other = Ownership("run", "attempt", "other", "experiment", "session", "policy")
    journal.record("owned-sandbox", owner)
    journal.record("other-sandbox", other)
    cold = tmp_path / "cold"
    (cold / "owned-sandbox").mkdir(parents=True)
    (cold / "owned-sandbox" / "runtime-g1.mem").write_bytes(b"owned")
    (cold / "other-sandbox").mkdir()
    (cold / "other-sandbox" / "tool-g1.mem").write_bytes(b"other")
    (cold / "layers").mkdir()

    result = cleanup_owned_snapshot_directories(journal.path, "task", cold)

    assert result == {"journal_sandboxes": 1, "removed_directories": 1}
    assert not (cold / "owned-sandbox").exists()
    assert (cold / "other-sandbox" / "tool-g1.mem").read_bytes() == b"other"
    assert (cold / "layers").is_dir()


def test_cleanup_run_uses_single_cold_root_for_legacy_arm_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    run_root = tmp_path / "run"
    artifact = run_root / "attempts" / "attempt" / "legacy-arm"
    artifact.mkdir(parents=True)
    cold = tmp_path / "cold"
    (cold / "owned-sandbox").mkdir(parents=True)
    journal = OwnedSandboxJournal(artifact / "owned-sandboxes.jsonl")
    owner = Ownership("run", "attempt", "task", "experiment", "session", "policy")
    journal.record("owned-sandbox", owner)
    atomic_json(run_root / "run-state.json", {
        "schema_version": 1,
        "run_id": "run",
        "state": "failed",
        "arms": {"legacy-arm": {
            "task_uid": "task", "artifact_root": str(artifact),
        }},
    })
    (run_root / "experiment.yaml").write_text("placeholder", encoding="utf-8")

    class _Arm:
        arm_id = "current-arm"
        resources = type("Resources", (), {"cold_snapshot_root": str(cold)})()
        execution = type("Execution", (), {"snapshot_page_management": None})()

    class _Spec:
        resources = type("Resources", (), {"snapshot_scheduling_storage": None})()

    class _SuccessfulCleanupProcess:
        pid = 123

        def __init__(self, *args, **kwargs):
            pass

        def wait(self, timeout: float) -> int:
            return 0

    monkeypatch.setattr("clawbox.experiments.supervisor.load_experiment", lambda path: _Spec())
    monkeypatch.setattr("clawbox.experiments.supervisor.expand_matrix", lambda spec: (_Arm(),))
    monkeypatch.setattr("clawbox.experiments.supervisor.subprocess.Popen", _SuccessfulCleanupProcess)

    from clawbox.experiments.supervisor import cleanup_run
    cleanup_run(run_root)

    assert not (cold / "owned-sandbox").exists()
    state = json.loads((run_root / "run-state.json").read_text(encoding="utf-8"))
    assert state["arms"]["legacy-arm"]["cold_snapshot_cleanup"] == {
        "journal_sandboxes": 1, "removed_directories": 1,
    }


@pytest.mark.parametrize('worker_alive', [False, True])
def test_cleanup_run_cleans_cache_only_after_worker_stops(tmp_path, monkeypatch, worker_alive):
    from types import SimpleNamespace
    from clawbox.experiments import supervisor, snapshot_cache
    artifact = tmp_path / 'artifacts'
    artifact.mkdir()
    atomic_json(tmp_path / 'run-state.json', {
        'schema_version': 1, 'run_id': 'run', 'state': 'failed', 'arms': {'arm': {
            'task_uid': 'task', 'artifact_root': str(artifact), 'worker': {'pid': 123},
        }},
    })
    spec = SimpleNamespace(resources=SimpleNamespace(snapshot_scheduling_storage=None))
    arm = SimpleNamespace(arm_id='arm',
        resources=SimpleNamespace(cold_snapshot_root=None, warm_snapshot_root=str(tmp_path)),
        execution=SimpleNamespace(snapshot_page_management=SimpleNamespace(backend='warm_blocks')))
    monkeypatch.setattr(supervisor, 'load_experiment', lambda _: spec)
    monkeypatch.setattr(supervisor, 'expand_matrix', lambda _: [arm])
    monkeypatch.setattr(supervisor.subprocess, 'Popen', lambda *a, **k: SimpleNamespace(wait=lambda timeout: 0))
    monkeypatch.setattr(supervisor, 'process_is_alive', lambda _: worker_alive)
    calls = []
    monkeypatch.setattr(snapshot_cache, 'cleanup_owned_cache', lambda *a: calls.append(a) or {'removed_blocks': 1})
    if worker_alive:
        with pytest.raises(RuntimeError, match='worker still active'):
            supervisor.cleanup_run(tmp_path)
        assert not calls
    else:
        supervisor.cleanup_run(tmp_path)
        assert calls == [(tmp_path, 'run', 'arm')]
    state = json.loads((tmp_path / 'run-state.json').read_text())
    assert state['arms']['arm']['cleanup_verified'] == (not worker_alive)


@pytest.mark.parametrize('worker', [_ResultWorkerSupervisor, _BrokenWorkerSupervisor, _HangingWorkerSupervisor])
@pytest.mark.parametrize('finalize_ok', [True, False])
def test_owned_gpu_finalizes_on_success_failure_and_timeout(tmp_path, monkeypatch, worker, finalize_ok):
    instances = []
    class GPU:
        def __init__(self, config, root):
            self.stops = 0
            self.receipt = {}
            instances.append(self)
        def start(self): pass
        def check(self): pass
        def stop(self):
            self.stops += 1
            return dict(stopped=True, finalized=finalize_ok)
    monkeypatch.setattr('clawbox.experiments.serving_sim_process.ServingSimProcess', GPU)
    from clawbox.experiments.spec import InferenceSpec
    spec = _short_spec()
    spec = spec.model_copy(update={'inference': InferenceSpec(backend='serving_sim', configuration={
        'model': 'test', 'serving_sim_catalog_manifest': '/manifest.json',
        'base_url': 'http://127.0.0.1:8000', 'serving_sim_launch': dict(cpu_affinity=[999],
        cores=1, topology='8A', sim_root='/sim', venv='/venv', trace_catalog='/catalog.json')})})
    supervisor = worker(spec, run_id='gpu', attempt_id='a', owner_id='o',
                        output_root=tmp_path/'run', poll_interval_seconds=.02)
    results = supervisor.run()
    assert instances and all(gpu.stops == 1 for gpu in instances)
    assert all(result.correctness['gpu_service_finalized'] == finalize_ok for result in results)
    if not finalize_ok:
        assert all(result.status is RunStatus.FAILED for result in results)
    elif worker is _ResultWorkerSupervisor:
        assert all(result.status is RunStatus.SUCCEEDED for result in results)


def test_infrastructure_failure_still_stops_the_matrix(tmp_path):
    supervisor = _BrokenWorkerSupervisor(_short_spec(), run_id='broken', attempt_id='a',
        owner_id='o', output_root=tmp_path / 'broken', poll_interval_seconds=.02)
    results = supervisor.run()
    assert len(results) == 1
    assert results[0].failure_category.value == 'infrastructure'
    assert not (tmp_path / 'broken' / 'arms' / f'{results[0].arm.arm_id}.complete').exists()


def test_supervisor_retains_one_canonical_result_and_compact_summary(tmp_path):
    run_root = tmp_path / "compact"
    supervisor = _ResultWorkerSupervisor(
        _short_spec(), run_id="compact", attempt_id="attempt-1",
        owner_id="owner-1", output_root=run_root, poll_interval_seconds=.02,
    )

    results = supervisor.run()

    result = results[0]
    canonical = run_root / "arms" / f"{result.arm.arm_id}.json"
    child = (
        run_root / "attempts" / "attempt-1" / result.arm.arm_id
        / "arms" / f"{result.arm.arm_id}.json"
    )
    summary = json.loads((run_root / "summary.json").read_text())
    entry = summary["arms"][0]
    assert canonical.is_file()
    assert not child.exists()
    assert not child.with_suffix(".complete").exists()
    assert entry["result"] == f"arms/{result.arm.arm_id}.json"
    assert "performance" not in entry
    assert json.loads(canonical.read_text())["performance"]["large_raw_series"][-1] == 999


class _RecordingCleanupSupervisor(_NoCubeSupervisor):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.cleaned: list[str] = []

    def _cleanup(self, *, task_uid: str, journal: Path,
                 artifact_root: Path) -> tuple[bool, str | None]:
        self.cleaned.append(task_uid)
        return True, None


def test_explicit_new_attempt_runs_again_and_preserves_previous_results(tmp_path):
    tmp_path = tmp_path / 'run'
    first = _ResultWorkerSupervisor(_short_spec(), run_id='new-attempt', attempt_id='a',
        owner_id='owner', output_root=tmp_path, poll_interval_seconds=.02)
    original = first.run()[0]
    first.state['supervisor'] = {'pid': 999_999_999, 'create_time': 0}
    first._write_state()
    second = _ResultWorkerSupervisor(_short_spec(), run_id='new-attempt', attempt_id='b',
        owner_id='owner', output_root=tmp_path, resume=True, poll_interval_seconds=.02)
    assert second.run()[0].attempt_id == 'b'
    archived = tmp_path / 'attempts/a/results' / f'{original.arm.arm_id}.json'
    assert json.loads(archived.read_text())['attempt_id'] == 'a'
    assert (tmp_path / 'attempts/b' / original.arm.arm_id / 'worker.stdout.log').is_file()


def _short_spec():
    spec = worker_fixture(Path("tests/fixtures/experiments/getting-started.yaml"))
    return spec.model_copy(update={
        "execution": spec.execution.model_copy(update={
            "arm_timeout_seconds": 1,
            "arm_finalization_timeout_seconds": 1,
            "stabilization_seconds": 0,
        }),
    })


def test_overload_classification_preserves_failed_trials_without_hiding_infrastructure_errors():
    from clawbox.experiments.worker import classify_arm_failure
    from clawbox.experiments.results import FailureCategory
    from clawbox.experiments.supervisor import is_trial_outcome

    rpc_error = RuntimeError('CubeSandbox command failed: HTTP 504')
    assert classify_arm_failure(rpc_error, domain_oom_kills=1) is FailureCategory.OOM
    assert classify_arm_failure(TimeoutError('command stream exceeded deadline')) is FailureCategory.TIMEOUT
    assert classify_arm_failure(rpc_error, domain_oom_kills=1,
        infrastructure_error=RuntimeError('controller failed')) is FailureCategory.INFRASTRUCTURE
    arm = expand_matrix(_short_spec())[0]
    result = ResultEnvelope(run_id='r', attempt_id='a', experiment_id='e', arm=arm,
        status=RunStatus.FAILED, failure_category=FailureCategory.OOM,
        started_at=utcnow(), completed_at=utcnow(),
        correctness={'cleanup_verified': True, 'native_tool_telemetry_loss_total': 1})
    assert is_trial_outcome(result)  # an OOM may prevent final telemetry delivery
    assert not is_trial_outcome(result.model_copy(update={'failure_category': FailureCategory.INFRASTRUCTURE}))
    assert not is_trial_outcome(result.model_copy(update={'correctness': {'cleanup_verified': False}}))
    isolated = result.model_copy(update={
        'failure_category': FailureCategory.AGENT,
        'correctness': {
            'cleanup_verified': True, 'arm_interrupted': False,
            'infrastructure_failure': None,
            'session_failures': [{'session_id': 'arm-0001', 'error': 'agent failed'}],
        },
    })
    assert is_trial_outcome(isolated)
    assert not is_trial_outcome(isolated.model_copy(update={'correctness': {
        **isolated.correctness, 'arm_interrupted': True,
    }}))
    assert not is_trial_outcome(isolated.model_copy(update={
        'failure_category': FailureCategory.INFRASTRUCTURE,
    }))


def test_interruption_cleans_owned_vms_after_terminating_worker(tmp_path, monkeypatch):
    from clawbox.experiments import supervisor as module

    class Interrupted(_RecordingCleanupSupervisor):
        def _worker_command(self, *args):
            return [sys.executable, '-c', 'import time; time.sleep(60)']

    instance = Interrupted(_short_spec(), run_id='interrupt', attempt_id='a', owner_id='o',
                           output_root=tmp_path/'run')
    real_sleep = module.time.sleep
    def interrupt_once(seconds):
        monkeypatch.setattr(module.time, 'sleep', real_sleep)
        raise KeyboardInterrupt
    monkeypatch.setattr(module.time, 'sleep', interrupt_once)
    with pytest.raises(KeyboardInterrupt):
        instance.run()
    assert len(instance.cleaned) == 1
    state = json.loads((tmp_path/'run/run-state.json').read_text())
    assert state['state'] == 'cancelled'
    arm = next(a for a in state['arms'].values() if a['status'] == 'cancelled')
    assert arm['cleanup_verified'] is True
    assert not module.process_is_alive(arm['worker'])


def test_supervisor_preserves_timeouts_and_continues_remaining_trials(tmp_path: Path) -> None:
    spec = _short_spec()
    run_root = tmp_path / "run-timeout"
    supervisor = _HangingWorkerSupervisor(
        spec, run_id="run-timeout", attempt_id="attempt-1", owner_id="owner-1",
        output_root=run_root, poll_interval_seconds=0.02,
    )

    results = supervisor.run()

    assert len(results) == len(expand_matrix(spec))
    assert results[0].status is RunStatus.TIMED_OUT
    assert results[0].correctness["cleanup_verified"] is True
    assert (run_root / "arms" / f"{results[0].arm.arm_id}.complete").exists()
    state = status_for_run(run_root)
    assert state["state"] == "failed"
    assert state["supervisor_alive"] is True
    statuses = [item["status"] for item in state["arms"].values()]
    assert statuses[0] == "timed_out"
    assert all(item == "timed_out" for item in statuses)
    # A resume retains timeouts as outcomes and does not launch another worker.
    supervisor.state['supervisor'] = {'pid': 999_999_999, 'create_time': 0}
    supervisor._write_state()
    resumed = _NoCubeSupervisor(spec, run_id='run-timeout', attempt_id='attempt-1',
        owner_id='owner-1', output_root=run_root, resume=True)
    assert all(r.status is RunStatus.TIMED_OUT for r in resumed.run())
    assert not list((run_root / 'attempts' / 'attempt-1').glob('*/invocations/*'))


def test_resume_skips_only_cleanup_verified_successes(tmp_path: Path) -> None:
    spec = _short_spec()
    run_root = tmp_path / "run-resume"
    first = _NoCubeSupervisor(
        spec, run_id="run-resume", attempt_id="attempt-1", owner_id="owner-1",
        output_root=run_root,
    )
    arms = list(expand_matrix(spec))
    first._initialize(arms)
    for arm in arms:
        result = ResultEnvelope(
            run_id="run-resume", attempt_id="attempt-1", sandbox_task_uid="task",
            experiment_id=spec.experiment_id, arm=arm, status=RunStatus.SUCCEEDED,
            started_at=utcnow(), completed_at=utcnow(),
            correctness={"validation_passed": True, "cleanup_verified": True},
        )
        atomic_json(
            run_root / "arms" / f"{arm.arm_id}.json",
            result.model_dump(mode="json"),
        )
        atomic_marker(run_root / "arms" / f"{arm.arm_id}.complete", arm.spec_digest)
    first.state["state"] = "failed"
    first._write_state()

    resumed = _NoCubeSupervisor(
        spec, run_id="run-resume", attempt_id="attempt-1", owner_id="owner-1",
        output_root=run_root, resume=True,
    )
    results = resumed.run()

    assert len(results) == len(arms)
    assert all(item.status is RunStatus.SUCCEEDED for item in results)
    assert not (run_root / "attempts" / "attempt-1").exists()
    assert json.loads((run_root / "summary.json").read_text())["attempt_id"] == "attempt-1"


def test_resume_cleans_an_interrupted_attempt_before_starting(tmp_path: Path) -> None:
    spec = _short_spec()
    arms = list(expand_matrix(spec))
    run_root = tmp_path / "run-interrupted"
    first = _NoCubeSupervisor(
        spec, run_id="run-interrupted", attempt_id="attempt-1", owner_id="owner-1",
        output_root=run_root,
    )
    first._initialize(arms)
    arm = arms[0]
    artifact_root = run_root / "attempts" / "attempt-1" / arm.arm_id
    artifact_root.mkdir(parents=True)
    first.state["supervisor"] = {"pid": 999_999_999, "create_time": 0}
    first.state["arms"][arm.arm_id].update({
        "status": "running",
        "task_uid": "interrupted-task",
        "artifact_root": str(artifact_root),
        "cleanup_verified": False,
    })
    first._write_state()

    resumed = _RecordingCleanupSupervisor(
        spec, run_id="run-interrupted", attempt_id="attempt-2", owner_id="owner-1",
        output_root=run_root, resume=True,
    )
    resumed._initialize(arms)

    assert resumed.cleaned == ["interrupted-task"]
    assert resumed.state["resume_recovery"]["recovered_arms"] == [arm.arm_id]
    assert resumed.state["arms"][arm.arm_id]["status"] == "interrupted"
    assert resumed.state["arms"][arm.arm_id]["cleanup_verified"] is True


def test_abort_updates_active_arms_and_preserves_terminal_outcomes(tmp_path, monkeypatch):
    from clawbox.experiments import supervisor as module
    statuses = ('pending', 'running', 'succeeded', 'failed', 'timed_out', 'cancelled')
    state = {'schema_version': 1, 'run_id': 'r', 'state': 'running', 'arms': {
        status: {'status': status} for status in statuses}}
    atomic_json(tmp_path/'run-state.json', state)
    monkeypatch.setattr(module, 'process_is_alive', lambda identity: False)
    monkeypatch.setattr(module, 'cleanup_run', lambda *a, **kw: {'state': 'destroyed'})
    assert module.abort_run(tmp_path)['state'] == 'cancelled'
    saved = json.loads((tmp_path/'run-state.json').read_text())
    assert {key: value['status'] for key, value in saved['arms'].items()} == {
        status: 'cancelled' if status in {'pending', 'running'} else status
        for status in statuses}


def test_abort_does_not_claim_cancellation_when_cleanup_fails(tmp_path, monkeypatch):
    from clawbox.experiments import supervisor as module
    atomic_json(tmp_path/'run-state.json', {'schema_version': 1, 'run_id': 'r', 'state': 'running',
        'arms': {'a': {'status': 'running'}}})
    monkeypatch.setattr(module, 'process_is_alive', lambda identity: False)
    def failed(*args, **kwargs):
        state = json.loads((tmp_path/'run-state.json').read_text())
        state.update(state='failed', failure='cleanup incomplete')
        state['arms']['a'].update(cleanup_verified=False, cleanup_error='still present')
        atomic_json(tmp_path/'run-state.json', state)
        raise RuntimeError('cleanup incomplete')
    monkeypatch.setattr(module, 'cleanup_run', failed)
    with pytest.raises(RuntimeError, match='cleanup incomplete'):
        module.abort_run(tmp_path)
    saved = json.loads((tmp_path/'run-state.json').read_text())
    assert saved['state'] == 'failed'
    assert saved['arms']['a']['cleanup_verified'] is False
    assert saved['arms']['a']['cleanup_error'] == 'still present'
