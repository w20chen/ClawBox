from __future__ import annotations

import importlib.util
import json
import os
import subprocess
from pathlib import Path

import pytest

from clawbox.clawtune_integration import seed_directory, source_revision
from clawbox.replay.trace import load_trace
from clawbox.tuning.clawtune import predict_native_call_load


def script(name):
    path = Path(__file__).resolve().parents[1] / "scripts" / name
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_clawtune_package_export_and_kunpeng_use_one_revision():
    import tomllib

    root = Path(__file__).resolve().parents[1]
    selected = json.loads((root / 'configs/experiments/full1280/paper12/manifest.json').read_text())
    revision = selected['clawtune_revision']
    assert script('prepare-clawtune.py').PINNED_REVISION == revision
    dependencies = tomllib.loads((root / 'pyproject.toml').read_text(encoding='utf-8'))['project']['dependencies']
    sidecar, = [d for d in dependencies if d.startswith('clawtune-sidecar ')]
    assert sidecar.endswith(f'@{revision}#subdirectory=services/sidecar')


def test_export_fetches_pinned_revision_without_touching_checkout(tmp_path, monkeypatch):
    def git(root, *args):
        return subprocess.check_output(["git", "-C", str(root), *args], text=True).strip()
    remote = tmp_path / "remote"
    remote.mkdir()
    git(remote, "init", "-b", "main")
    git(remote, "config", "user.email", "test@example.invalid")
    git(remote, "config", "user.name", "Test")
    (remote / "value").write_text("first")
    git(remote, "add", ".")
    git(remote, "commit", "-m", "first")
    checkout = tmp_path / "checkout"
    subprocess.run(["git", "clone", str(remote), str(checkout)], check=True, capture_output=True)
    (checkout / "value").write_text("local edits")
    (remote / "value").write_text("latest")
    git(remote, "commit", "-am", "latest")
    output = tmp_path / "export"
    exporter = script("prepare-clawtune.py")
    monkeypatch.setattr(exporter, 'PINNED_REVISION', git(remote, 'rev-parse', 'main'))
    revision = exporter.prepare(checkout, output)
    assert revision == git(remote, "rev-parse", "main")
    assert source_revision(output) == revision
    assert (output / "value").read_text() == "latest"
    assert (checkout / "value").read_text() == "local edits"
    with pytest.raises(FileExistsError):
        script("prepare-clawtune.py").prepare(checkout, output)


def test_dirty_source_revision_matches_working_tree_export(tmp_path):
    root = tmp_path / "source"
    root.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=root, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.invalid"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=root, check=True)
    (root / "tracked").write_text("before", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=root, check=True)
    subprocess.run(["git", "commit", "-m", "initial"], cwd=root, check=True, capture_output=True)
    clean_export = script("prepare-clawtune.py").prepare(root, tmp_path / "clean", working_tree=True)
    assert clean_export == source_revision(root)
    (root / "tracked").write_text("after", encoding="utf-8")
    (root / "untracked").write_text("new", encoding="utf-8")
    output = tmp_path / "export"
    exported = script("prepare-clawtune.py").prepare(root, output, working_tree=True)
    assert source_revision(root) == exported


def test_native_state_isolated_resumable_and_seed_unchanged(tmp_path):
    from clawtune_kb import FILES, StateStore
    seed = seed_directory()
    before = {p.name: p.read_bytes() for p in seed.iterdir() if p.is_file()}
    initialize = script("initialize-clawtune-state.py").initialize
    first, second = tmp_path / "first", tmp_path / "second"
    initialize(first, "runtime-a", seed)
    initialize(second, "runtime-b", seed)
    initialize(first, "runtime-a", seed)
    with pytest.raises(ValueError, match="another Runtime"):
        initialize(first, "runtime-b", seed)
    with StateStore(first):
        assert all((first / name).is_file() for name in FILES)
        state = json.loads((first / "state.json").read_text(encoding="utf-8"))
        assert "edge-kappa-kb.json" not in state["snapshots"]
        assert not (first / "edge-kappa-kb.json").exists()
    assert before == {p.name: p.read_bytes() for p in seed.iterdir() if p.is_file()}


def test_main_native_model_recording_is_replayable(tmp_path):
    from clawtune_sidecar.trace import AgentTestBenchTraceWriter
    from clawtune_sidecar.contracts.models import ModelEvent
    common = dict(schema_version="clawtune.v1", event_id="event", plugin_version="test",
                  run_id="run", session_id="session", session_key=None, agent_id="agent",
                  gateway_id="gateway", runtime_id="runtime", call_id="model-1",
                  provider="test", model="test", outcome="completed")
    messages = [{"role": "user", "content": "hello"}]
    writer = AgentTestBenchTraceWriter(
        tmp_path, include_llm_messages=True, include_model_outputs=True,
    )
    try:
        writer.record_model(ModelEvent(**common, event_type="model_call_started",
            occurred_at="2026-09-13T00:00:00Z", raw_input=messages))
        writer.record_model(ModelEvent(**common, event_type="model_call_ended",
            occurred_at="2026-09-13T00:00:01Z", duration_ms=1000,
            raw_output={"role": "assistant", "content": "hello"}))
        assert writer.flush()
    finally:
        writer.close()
    actions = load_trace(next(tmp_path.glob("*.jsonl")))
    assert len(actions) == 1 and actions[0].duration_s == 1
    assert actions[0].input == messages


def test_canonical_prediction_does_not_invent_peak_cpu_or_rss(clawtune_shell_parser):
    from tool_resource.runtime_kb import ClauseObservation, ToolCallQuery
    from tool_time.lattice_kb import LatticeTimeKB
    kb = LatticeTimeKB.fit([ClauseObservation(
        repo="repo", bin="python", argv=("python", "-m", "pytest"), ts_start=0, ts_end=2,
        latency_ms=2000, cpu_ns_cumulative=1000000000,
    )])
    prediction = predict_native_call_load(None, ToolCallQuery("repo", "exec", "python -m pytest", 3), lattice=kb)
    assert prediction.targets["cpu_avg_cores"].p90 == 0.5
    assert prediction.targets["cpu_peak_cores"].status == "unavailable"
    assert prediction.targets["memory_extra_peak_bytes"].status == "unavailable"


def test_native_predictions_expose_only_current_backends(clawtune_shell_parser):
    from clawbox.tuning.clawtune import predict_native_call_load_models
    from tool_resource.runtime_kb import ClauseResourceKB, RuntimeToolResourceKB, ToolCallQuery
    from tool_time.lattice_kb import LatticeTimeKB

    seed = seed_directory()
    def read(name):
        return json.loads((seed / name).read_text(encoding="utf-8"))

    models = predict_native_call_load_models(
        RuntimeToolResourceKB.from_json_obj(read("runtime-tool-resource-kb.json")),
        ToolCallQuery("clawbox/current-backends", "exec", "python -m pytest -q", 1e12),
        clause=ClauseResourceKB.from_json_obj(read("clause-resource-kb.json")),
        lattice=LatticeTimeKB.from_json_obj(read("clause-lattice-time-kb.json")),
    )
    assert set(models) == {"tool", "trie", "lattice"}
    for model, backend in (("tool", "runtime"), ("trie", "trie"), ("lattice", "lattice")):
        assert models[model].targets
        assert {target.backend for target in models[model].targets.values()} == {backend}


def test_integration_check_rejects_configured_edge_kappa_seed(tmp_path, monkeypatch, clawtune_shell_parser):
    manifest = json.loads((seed_directory() / "manifest.json").read_text(encoding="utf-8"))
    manifest["snapshots"]["edge-kappa-kb.json"] = "0" * 64
    (tmp_path / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    root = Path(os.environ.get("CLAWTUNE_ROOT", Path(__file__).resolve().parents[2] / "ClawTune"))
    monkeypatch.setenv("CLAWTUNE_KB_SEED", str(tmp_path))
    monkeypatch.setattr("sys.argv", ["validate_clawtune_integration.py", "--clawtune-root", str(root)])
    with pytest.raises(SystemExit, match="regenerate a custom seed"):
        script("validate_clawtune_integration.py").main()
