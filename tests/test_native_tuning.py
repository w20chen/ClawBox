"""Acceptance tests for signed, immutable native ClawTune ingestion."""

from __future__ import annotations

import base64
import hashlib
import importlib.util
import json

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from clawbox.tuning.native import NativeTelemetryManifest, sign_native_manifest
from clawbox.tuning.native_projector import (
    ingest_native_batch,
    latest_native_snapshot,
    native_snapshot_to_dict,
    rollback_native,
)
from clawbox.tuning.store import (
    TuningNativeArtifactRow,
    TuningNativeBatchRow,
    init_tuning_db,
    make_tuning_engine,
)

REVISION = "76eab6fa5c6333f4e80901c030f10cab0e4ce605"
SECRET = "native-test-secret"
REPO = "github.com/acme/foo"


@pytest.fixture()
def db(tmp_path):
    engine = make_tuning_engine(f"sqlite:///{tmp_path}/native.db")
    init_tuning_db(engine)
    with Session(engine) as session:
        yield session
    engine.dispose()


def _artifact(kind: str, execution_id: str, payload: dict) -> dict:
    raw = (json.dumps(payload, sort_keys=True, separators=(",", ":")) + "\n").encode()
    return {
        "kind": kind,
        "execution_id": execution_id,
        "filename": f"{kind}-{execution_id}.json",
        "sha256": hashlib.sha256(raw).hexdigest(),
        "content_b64": base64.b64encode(raw).decode(),
    }


def make_manifest(
    execution_id: str = "exec-a", *, run_id: str = "run-a", tenant: str = "tenant-a",
    repo: str = REPO, revision: str = REVISION, cpu: float = 1.25, rss: int = 16 * 1024**2,
) -> NativeTelemetryManifest:
    start = 1_780_000_000.0 + (10 if execution_id.endswith("b") else 0)
    clause = {
        "version": 2,
        "mode": "clause",
        "status_model": "call_granular_v1",
        "telemetry_quality": "ok",
        "collection_validity": "valid",
        "formal_completeness": "complete",
        "integrity": {"status": "ok", "errors": []},
        "cleanup": "ok",
        "replay_execution": "completed",
        "telemetry_loss_total": {"total": 0},
        "provenance": {"repo": repo},
        "calls": [{
            "tool_call_id": execution_id,
            "command": "python -m pytest -q",
            "eligible_for_kb": True,
            "provenance": {"source_replay_control_flow_fidelity": {"replay_exit_code": 0}},
            "clauses": [{
                "availability": {"latency": "ok", "cpu": "ok", "memory": "ok", "cpu_time": "ok"},
                "cpu_time_seconds": cpu * 2.0,
                "latency_ms": 2000.0,
                "ts_start": start,
                "ts_end": start + 2.0,
                "argv": ["python", "-m", "pytest", "-q"],
                "bin": "python",
                "peak_cpu_cores": cpu,
                "sampled_peak_rss_mb": rss / 1024**2,
                "cpu_ns_cumulative": 1_000_000_000,
                "in_loop": False,
                "in_pipe": False,
                "in_subst": False,
                "pipeline_position": -1,
            }],
        }],
    }
    cgroup = {
        "schema": "cgroup_resource_v1",
        "execution_id": execution_id,
        "tool_name": "exec",
        "source": "cgroup-v2",
        "sampling_quality": "valid",
        "ts_start": start,
        "ts_end": start + 2.0,
        "cpu_utilization_avg_cores": cpu,
        "cpu_time_s": cpu * 2.0,
        "memory_rss_peak_bytes": rss,
        "memory_baseline_bytes": 64 * 1024**2,
        "memory_total_peak_bytes": 64 * 1024**2 + rss,
        "memory_extra_peak_bytes": rss,
        "memory_measurement": "guest_memtotal_minus_memavailable",
        "memory_environment_id": "cube:test:boot-a",
        "memory_eligible": True,
        "memory_timeline": [[start - 0.001, 64 * 1024**2],
                            *[[start + i / 10, 64 * 1024**2 + rss] for i in range(1, 21)]],
        "collector_errors": [],
        "cgroup_setup_error": None,
        "cgroup_read_error": None,
    }
    return NativeTelemetryManifest.model_validate({
        "schema": "clawbox.native_telemetry_manifest_v1",
        "tenant_id": tenant,
        "repo_fingerprint": repo,
        "run_id": run_id,
        "attempt_id": f"attempt-{run_id}",
        "cell_id": f"cell-{run_id}",
        "collector_version": "guest-collector-v1",
        "clawtune_revision": revision,
        "artifacts": [
            _artifact("clause_telemetry_v2", execution_id, clause),
            _artifact("cgroup_resource_v1", execution_id, cgroup),
        ],
    })


def ingest(db, manifest: NativeTelemetryManifest, *, signature: str | None = None):
    outcome = ingest_native_batch(
        db,
        manifest=manifest,
        signature=signature or sign_native_manifest(manifest, SECRET),
        ingest_secret=SECRET,
        expected_clawtune_revision=REVISION,
    )
    db.commit()
    return outcome


def test_signed_native_ingest_is_immutable_loadable_and_idempotent(db):
    manifest = make_manifest()
    outcome = ingest(db, manifest)
    assert outcome.accepted and outcome.generation == 1
    assert db.scalar(select(func.count()).select_from(TuningNativeArtifactRow)) == 2

    snapshot = native_snapshot_to_dict(latest_native_snapshot(
        db, tenant_id="tenant-a", repo_fingerprint=REPO
    ))
    from tool_resource.runtime_kb import ClauseResourceKB, RuntimeToolResourceKB
    from tool_time.lattice_kb import LatticeTimeKB
    ClauseResourceKB.from_json_obj(snapshot["clause_snapshot"])
    RuntimeToolResourceKB.from_json_obj(snapshot["runtime_snapshot"])
    LatticeTimeKB.from_json_obj(snapshot["lattice_snapshot"])
    assert snapshot["artifact_count"] == 2
    assert snapshot["evidence"]["runs"] == ["run-a"]

    replay = ingest(db, manifest)
    assert replay.duplicate and not replay.accepted and replay.generation == 1
    assert db.scalar(select(func.count()).select_from(TuningNativeArtifactRow)) == 2


def test_identity_signature_revision_and_numeric_values_are_hard_gates(db):
    manifest = make_manifest()
    bad_signature = ingest(db, manifest, signature="0" * 64)
    assert not bad_signature.accepted and "HMAC" in bad_signature.rejection_reason
    assert db.scalar(select(func.count()).select_from(TuningNativeBatchRow)) == 0

    wrong_repo = make_manifest(execution_id="exec-b", run_id="run-b", repo="other/repo")
    raw = wrong_repo.model_dump(mode="json", by_alias=True)
    raw["repo_fingerprint"] = REPO
    crossed = NativeTelemetryManifest.model_validate(raw)
    rejected = ingest(db, crossed)
    assert not rejected.accepted and "repository identity" in rejected.rejection_reason

    wrong_revision = make_manifest(execution_id="exec-c", run_id="run-c", revision="0" * 40)
    rejected = ingest(db, wrong_revision)
    assert not rejected.accepted and "incompatible ClawTune revision" in rejected.rejection_reason

    zero_cpu = make_manifest(execution_id="exec-d", run_id="run-d", cpu=-1.0)
    rejected = ingest(db, zero_cpu)
    assert not rejected.accepted and "invalid cpu" in rejected.rejection_reason
    assert latest_native_snapshot(db, tenant_id="tenant-a", repo_fingerprint=REPO) is None


def test_generations_are_cumulative_and_rollback_as_atomic_pairs(db):
    first = ingest(db, make_manifest("exec-a", run_id="run-a"))
    second = ingest(db, make_manifest("exec-b", run_id="run-b"))
    assert (first.generation, second.generation) == (1, 2)
    snapshot = native_snapshot_to_dict(latest_native_snapshot(
        db, tenant_id="tenant-a", repo_fingerprint=REPO
    ))
    assert snapshot["artifact_count"] == 4
    assert snapshot["evidence"]["runs"] == ["run-a", "run-b"]
    assert rollback_native(db, tenant_id="tenant-a", repo_fingerprint=REPO) == 1
    db.commit()
    restored = native_snapshot_to_dict(latest_native_snapshot(
        db, tenant_id="tenant-a", repo_fingerprint=REPO
    ))
    assert restored["generation"] == 1
    assert restored["evidence"]["runs"] == ["run-a"]


def test_rejected_manifest_does_not_poison_corrected_subset(db):
    good = make_manifest("exec-a", run_id="run-a")
    bad = make_manifest("exec-b", run_id="run-a", cpu=-1.0)
    combined = good.model_dump(mode="json", by_alias=True)
    combined["artifacts"].extend(
        bad.model_dump(mode="json", by_alias=True)["artifacts"]
    )
    rejected = ingest(db, NativeTelemetryManifest.model_validate(combined))
    assert not rejected.accepted
    accepted = ingest(db, good)
    assert accepted.accepted and accepted.generation == 1
    assert db.scalar(select(func.count()).select_from(TuningNativeArtifactRow)) == 4
    replayed_artifacts = good.model_copy(update={"run_id": "run-later"})
    reused = ingest(db, replayed_artifacts)
    assert not reused.accepted
    assert "already belongs" in reused.rejection_reason


def test_run_b_native_prediction_loads_exact_run_a_generation(db):
    ingest(db, make_manifest("exec-a", run_id="run-a"))
    snapshot = native_snapshot_to_dict(latest_native_snapshot(
        db, tenant_id="tenant-a", repo_fingerprint=REPO
    ))
    from tool_resource.runtime_kb import (
        ClauseResourceKB,
        LatencyBuckets,
        RuntimeToolResourceKB,
        ToolCallQuery,
    )

    clause_kb = ClauseResourceKB.from_json_obj(snapshot["clause_snapshot"])
    clause = clause_kb.predict_command_latency_bucket_from_clauses(
        REPO,
        [{"bin": "python", "argv": ["python", "-m", "pytest", "-q"]}],
        1_800_000_000.0,
        LatencyBuckets((100.0, 500.0, 2_000.0, 10_000.0)),
        command="python -m pytest -q",
    )
    runtime_kb = RuntimeToolResourceKB.from_json_obj(snapshot["runtime_snapshot"])
    runtime = runtime_kb.query(ToolCallQuery(
        repo=REPO,
        tool_name="exec",
        command="python -m pytest -q",
        ts_start=1_800_000_000.0,
    ))

    assert snapshot["generation"] == 1
    assert snapshot["evidence"]["runs"] == ["run-a"]
    assert clause.prediction.scope == "repo"
    assert clause.prediction.key_kind == "exact_clause"
    assert clause.prediction.evidence_count == 1
    assert runtime["cpu_peak_cores"].scope == "public"
    assert runtime["cpu_peak_cores"].conditional_p90 > 0
    assert runtime["latency_ms"].scope == "repo"
    assert runtime["latency_ms"].key_kind == "exact_command"
    assert runtime["latency_ms"].evidence_count == 1


def test_each_identity_domain_refines_the_same_cold_start_independently(db):
    ingest(db, make_manifest("exec-a", tenant="tenant-a", rss=16 * 1024**2))
    ingest(db, make_manifest("exec-a", tenant="tenant-b", rss=64 * 1024**2))

    snapshots = [
        native_snapshot_to_dict(latest_native_snapshot(
            db, tenant_id=tenant, repo_fingerprint=REPO,
        ))
        for tenant in ("tenant-a", "tenant-b")
    ]
    from tool_resource.runtime_kb import RuntimeToolResourceKB, ToolCallQuery

    predictions = []
    for snapshot in snapshots:
        kb = RuntimeToolResourceKB.from_json_obj(snapshot["runtime_snapshot"])
        predictions.append(kb.query(ToolCallQuery(
            repo=REPO,
            tool_name="exec",
            command="python -m pytest -q",
            ts_start=1_800_000_000.0,
        ))["memory_extra_peak_bytes"])

    assert [snapshot["generation"] for snapshot in snapshots] == [1, 1]
    assert predictions[0].conditional_p90 == predictions[1].conditional_p90
    assert predictions[0].conditional_p90 is not None
    assert snapshots[0]["evidence"]["cold_start"] == snapshots[1]["evidence"]["cold_start"]


def test_runtime_loader_publishes_the_exact_atomic_pair(db, tmp_path):
    ingest(db, make_manifest("exec-a", run_id="run-a"))
    snapshot = native_snapshot_to_dict(latest_native_snapshot(
        db, tenant_id="tenant-a", repo_fingerprint=REPO
    ))
    path = __import__("pathlib").Path(__file__).resolve().parents[1] / "scripts" / "native-kb-pull.py"
    spec = importlib.util.spec_from_file_location("native_kb_pull", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    from clawbox.clawtune_integration import seed_directory
    from clawtune_kb import initialize_state, StateStore
    state = tmp_path / "state"
    initialize_state(state, seed_directory(), owner="runtime")
    tmp_path = state
    metadata = module.publish_response(snapshot, tmp_path)
    with StateStore(tmp_path):
        pass  # Restore the committed generation, as the sidecar does at startup.
    assert metadata["generation"] == 1
    assert metadata["evidence"]["runs"] == ["run-a"]
    assert json.loads((tmp_path / "clause-resource-kb.json").read_text()) == snapshot["clause_snapshot"]
    assert json.loads((tmp_path / "runtime-tool-resource-kb.json").read_text()) == snapshot["runtime_snapshot"]
    assert json.loads((tmp_path / "clause-lattice-time-kb.json").read_text()) == snapshot["lattice_snapshot"]
    assert json.loads((tmp_path / "native-kb-load.json").read_text())["pair_digest"] == snapshot["pair_digest"]


def test_lattice_memory_requires_clause_window_samples():
    from clawbox.tuning.native import native_clause_observations
    manifest = make_manifest()
    artifact = json.loads(base64.b64decode(manifest.artifacts[0].content_b64))
    cgroup = json.loads(base64.b64decode(manifest.artifacts[1].content_b64))
    call = artifact["calls"][0]
    labels = native_clause_observations(REPO, call, cgroup)
    assert labels[0].memory_extra_peak_bytes == 16 * 1024**2
    cgroup.pop("memory_timeline")
    without_samples = native_clause_observations(REPO, call, cgroup)
    assert not without_samples[0].memory_eligible
    assert without_samples[0].memory_extra_peak_bytes is None
    assert "memory_extra_peak_bytes" not in without_samples[0].imputed_targets


def test_native_snapshot_export_selects_lattice(
    db, tmp_path, monkeypatch, clawtune_shell_parser,
):
    import sys
    from pathlib import Path
    ingest(db, make_manifest())
    snapshot = native_snapshot_to_dict(latest_native_snapshot(
        db, tenant_id="tenant-a", repo_fingerprint=REPO,
    ))
    source, output = tmp_path / "snapshot.json", tmp_path / "p90.json"
    source.write_text(json.dumps(snapshot), encoding="utf-8")
    path = Path(__file__).resolve().parents[1] / "scripts" / "export-p90-from-native-snapshot.py"
    spec = importlib.util.spec_from_file_location("export_native_p90", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(sys, "argv", [str(path), str(source), "--output", str(output),
                                      "--command", "python -m pytest -q"])
    module.main()
    payload = json.loads(output.read_text(encoding="utf-8"))
    assert payload["command"] == "python -m pytest -q"
    assert all(payload["call_prediction"]["targets"][name]["backend"] == "lattice"
               for name in ("duration_ms", "cpu_avg_cores", "memory_extra_peak_bytes"))
