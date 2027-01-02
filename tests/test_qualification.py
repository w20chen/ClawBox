from __future__ import annotations
from experiment_fixtures import worker_fixture
from experiment_fixtures import policy as fixture_policy

import json
from pathlib import Path

import pytest
import yaml

import clawbox.experiments.qualification as qualification_module
from clawbox.experiments.qualification import (
    QUALIFICATION_SCHEMA_VERSION, current_qualification_input_manifest,
    implementation_digest, qualification_contract_digest,
    live_borrow_roundtrip_test, qualification_spec, snapshot_roundtrip_test,
    qualification_input_manifest, template_base_sharing_test, validate_receipt,
)
from clawbox.experiments.arrivals import session_worker_count
from clawbox.experiments.numa_borrow import NumaBorrowRecord
from clawbox.experiments.spec import (
    expand_matrix, load_experiment, load_workload_cases, spec_digest,
)


EXAMPLE = Path("tests/fixtures/experiments/getting-started.yaml")



@pytest.fixture(autouse=True)
def model_binary_identity(monkeypatch):
    # Receipt-model tests have synthetic template IDs, not installed VM images.
    # Real path/hash identity is exercised by test_managed_snapshot_store.
    monkeypatch.setattr(qualification_module, '_managed_snapshot_binary_identity',
                        lambda spec: {'test-shim': 'a'*64, 'test-library': 'b'*64})




@pytest.mark.parametrize('assignment,count,tool_mib,tool_cpus', [
    ('round_robin', 5, 3 * 3072 + 2 * 16384, 3 * 2 + 2 * 4),
    ('unique', 2, 3072 + 16384, 2 + 4),
    ('single_case', 5, 5 * 16384, 5 * 4),
])
def test_host_capacity_counts_assigned_shapes(assignment, count, tool_mib, tool_cpus):
    from clawbox.experiments.spec_types import SessionAssignment
    spec = worker_fixture(EXAMPLE)
    cases = tuple(spec.workload.cases[0].model_copy(update={
        'case_id': f'case-{i}', 'sandbox': spec.sandbox.model_copy(update={
            'memory_mib': memory, 'vcpu': cpus})})
        for i, (memory, cpus) in enumerate([(3072, 2), (16384, 4)]))
    spec = spec.model_copy(update={
        'workload': spec.workload.model_copy(update={'cases': cases,
            'session_assignment': SessionAssignment(assignment)}),
        'execution': spec.execution.model_copy(update={'concurrency_levels': (count,)})})
    demand = qualification_module.host_profile_for(spec)['cube_capacity_demand']
    assert demand['vm_count'] == 2 * count
    assert demand['memory_mib'] == count * spec.runtime.memory_mib + tool_mib
    assert demand['cpu_milli'] == (count * spec.runtime.vcpu + tool_cpus) * 1000
    assert demand['max_vm_memory_mib'] == 16384


def test_active_session_bound_preserves_cases_and_budgets_later_large_shapes():
    from clawbox.experiments.spec_types import SessionAssignment
    spec = worker_fixture(EXAMPLE)
    cases = tuple(spec.workload.cases[0].model_copy(update={
        'case_id': f'case-{i}', 'sandbox': spec.sandbox.model_copy(update={
            'memory_mib': memory, 'vcpu': cpus})})
        for i, (memory, cpus) in enumerate([(1024, 2), (16384, 4), (8192, 8)]))
    spec = spec.model_copy(update={
        'workload': spec.workload.model_copy(update={
            'cases': cases, 'session_assignment': SessionAssignment.UNIQUE}),
        'execution': spec.execution.model_copy(update={
            'concurrency_levels': (3,), 'max_active_sessions': 2})})
    arm = expand_matrix(spec)[0]
    assert session_worker_count(arm) == 2
    assert arm.concurrency == 3
    assert len(arm.session_cases) == 3
    demand = qualification_module.host_profile_for(spec)['cube_capacity_demand']
    assert demand['vm_count'] == 4
    assert demand['memory_mib'] == 2 * spec.runtime.memory_mib + 16384 + 8192
    assert demand['cpu_milli'] == (2 * spec.runtime.vcpu + 4 + 8) * 1000
    qualified = qualification_spec(spec, concurrency=1)
    assert session_worker_count(expand_matrix(qualified)[0]) == 1


def test_file_mapping_totals_include_split_segments_of_the_same_ram_file(monkeypatch):
    smaps = """10000000-50000000 rw-p 00000000 08:01 42 /data/volumes/tpl-memory
Size:            1048576 kB
Rss:                 32 kB
Pss:                 16 kB
Shared_Clean:        32 kB
Shared_Dirty:       16 kB
60000000-70000000 rw-p 00000000 00:00 0
Size:             262144 kB
Rss:               1024 kB
80000000-240000000 rw-p 40000000 08:01 42 /data/volumes/tpl-memory
Size:            7340032 kB
Rss:                 80 kB
Pss:                 40 kB
Shared_Clean:        80 kB
Shared_Dirty:       40 kB
"""
    monkeypatch.setattr(Path, 'read_text', lambda self, **kwargs: smaps)
    assert qualification_module._file_mappings(123) == {
        ('08:01', 42): {'path': '/data/volumes/tpl-memory', 'size_kib': 8388608,
                       'rss_kib': 112, 'pss_kib': 56, 'shared_clean_kib': 112, 'shared_dirty_kib': 56},
    }


def test_worker_gc_changes_run_identity_without_invalidating_vm_capability():
    deferred = worker_fixture(EXAMPLE)
    assert deferred.execution.worker_cyclic_gc_enabled is False
    automatic = deferred.model_copy(update={
        'execution': deferred.execution.model_copy(update={'worker_cyclic_gc_enabled': True}),
    })
    assert spec_digest(deferred) != spec_digest(automatic)
    assert qualification_contract_digest(deferred) == qualification_contract_digest(automatic)


def test_sandbox_mapping_aggregation_does_not_double_first_process(monkeypatch):
    identity = ("00:01", 7)
    monkeypatch.setattr(qualification_module, "_sandbox_pids", lambda _sandbox: [11, 12])
    monkeypatch.setattr(
        qualification_module,
        "_file_mappings",
        lambda pid: {identity: {
            "path": "/warm/base.mem", "size_kib": 100,
            "rss_kib": pid, "pss_kib": 5, "shared_clean_kib": 4, "shared_dirty_kib": 2,
        }},
    )

    result = qualification_module._sandbox_file_mappings("sandbox-a")[identity]

    assert result == {
        "path": "/warm/base.mem", "size_kib": 200,
        "rss_kib": 23, "pss_kib": 10, "shared_clean_kib": 8, "shared_dirty_kib": 4,
    }


def test_template_sharing_evidence_excludes_shared_root_filesystems():
    ram = {"path": "/data/cubelet/storage/xfs/objects/volumes/tpl-a-memory/tpl-a-memory"}
    rootfs = {"path": "/var/lib/cube/images/rootfs.ext4"}

    assert qualification_module._same_template_ram_mapping(ram, dict(ram))
    assert not qualification_module._same_template_ram_mapping(rootfs, dict(rootfs))


def test_template_ram_backing_binds_the_observed_device_and_inode(monkeypatch):
    from types import SimpleNamespace
    monkeypatch.setattr(qualification_module.os, 'makedev', lambda major, minor: major * 256 + minor,
                        raising=False)

    class RamFile:
        def __str__(self):
            return '/data/volumes/template-memory'

        def stat(self):
            return SimpleNamespace(st_dev=64768, st_ino=42, st_size=3 * 1024**3)

    assert qualification_module._template_ram_backing(('fd:00', 42), RamFile())['size_bytes'] == 3 * 1024**3
    for identity in [('fd:00', 43), ('08:01', 42)]:
        with pytest.raises(ValueError, match='identity changed'):
            qualification_module._template_ram_backing(identity, RamFile())


@pytest.mark.parametrize('backing_bytes,shared_kib,passes', [
    (3 * 1024**3, 32, True), (1024**2, 32, False), (3 * 1024**3, 0, False),
])
def test_reclaimed_mapping_still_requires_real_large_ram_backing_and_shared_pages(
    tmp_path, monkeypatch, backing_bytes, shared_kib, passes,
):
    spec = worker_fixture(EXAMPLE)
    template = spec.sandbox.template
    path = f'/data/volumes/{template}-memory/{template}-memory'
    small_mapping = dict(path=path, size_kib=64, rss_kib=64, pss_kib=48,
                         shared_clean_kib=shared_kib)
    prior = tmp_path/'prior.json'
    prior.write_text(json.dumps(dict(cleanup_errors=[], guest_free_page_reporting=True,
        templates={template: [dict(device_inode=['fd:00', 42],
                                   vm_0=small_mapping, vm_1=small_mapping)]})))
    monkeypatch.setattr(qualification_module, '_template_ram_backing',
        lambda identity, path: dict(path=str(path), device_inode=list(identity), size_bytes=backing_bytes))

    def check():
        return qualification_module._validated_prior_template_evidence(
            prior, {template: spec.sandbox}, guest_free_page_reporting=True)

    if passes:
        observed, _ = check()
        assert observed[template][0]['backing_file']['size_bytes'] == backing_bytes
    else:
        with pytest.raises(ValueError, match='too small|not shared'):
            check()


def test_cached_template_proof_uses_registered_identity_not_cache_filename(monkeypatch):
    from clawbox.experiments import base_cache
    path = Path('/warm/.clawbox-base-cache/prepared-one/000000.mem')
    row = {'path': str(path)}
    monkeypatch.setattr(base_cache, 'status', lambda: {
        'entries': [{'cache': str(path), 'templates': ['tool-a', 'tool-alias']}],
    })
    assert qualification_module._same_template_ram_mapping(row, dict(row))
    assert qualification_module._ram_path_identifies_template(path, 'tool-a')
    assert qualification_module._ram_path_identifies_template(path, 'tool-alias')
    assert not qualification_module._ram_path_identifies_template(path, 'tool-b')
    monkeypatch.setattr(base_cache, 'status', lambda: {'entries': []})
    assert not qualification_module._same_template_ram_mapping(row, dict(row))


def test_template_sharing_retries_only_explicit_cube_ttrpc_create_errors():
    class ApiError(RuntimeError):
        pass

    assert qualification_module._retryable_template_probe_error(ApiError(
        "failed to create shim task: ttrpc err: Receive packet timeout Elapsed(())"
    ))
    assert qualification_module._retryable_template_probe_error(ApiError(
        "failed to create shim task: ttrpc err: Send packet to sender error SendError"
    ))
    assert qualification_module._retryable_template_probe_error(ApiError(
        "failed to create shim task: Recv len invalid:0"
    ))
    assert not qualification_module._retryable_template_probe_error(ApiError(
        "template has no physically shared mapping"
    ))
    assert not qualification_module._retryable_template_probe_error(RuntimeError(
        "ttrpc err: Receive packet timeout"
    ))


def test_snapshot_probe_uses_one_template_per_vm_shape(tmp_path, monkeypatch) -> None:
    spec = worker_fixture(EXAMPLE)
    cases = []
    for index, memory_mib in enumerate((3072, 3072, 4096)):
        sandbox = spec.sandbox.model_copy(update={
            "template_alias": f"tool-{index}",
            "image_digest": "sha256:" + f"{index + 1:064x}",
            "memory_mib": memory_mib,
        })
        cases.append(spec.workload.cases[0].model_copy(update={
            "case_id": f"case-{index}", "sandbox": sandbox,
        }))
    spec = spec.model_copy(update={
        "workload": spec.workload.model_copy(update={"cases": tuple(cases)}),
    })

    observed, representatives = (
        qualification_module._snapshot_sandbox_representatives(spec)
    )

    assert observed == 3
    assert list(representatives) == ["tool-0", "tool-2"]

    def probe(spec, *, artifact_root, _template):
        return {"required": True, "passed": True}

    roundtrip = qualification_module.snapshot_roundtrip_test
    monkeypatch.setattr(qualification_module, "snapshot_roundtrip_test", probe)
    result = roundtrip(spec, artifact_root=tmp_path)
    assert result["observed_template_count"] == 3
    assert result["representative_template_count"] == 2
    assert "all_templates_exercised_by_qualification_replay" not in result


def test_qualification_rejects_populated_vm_domain_before_expensive_work(
    tmp_path: Path,
) -> None:
    (tmp_path / "cgroup.events").write_text(
        "populated 1\nfrozen 0\n", encoding="utf-8",
    )

    with pytest.raises(RuntimeError, match="populated before qualification"):
        qualification_module.require_empty_vm_domain(tmp_path)

    (tmp_path / "cgroup.events").write_text(
        "populated 0\nfrozen 0\n", encoding="utf-8",
    )
    qualification_module.require_empty_vm_domain(tmp_path)


@pytest.mark.parametrize('prove', [False, True])
def test_template_sharing_probe_releases_each_pair_before_next_template(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, prove,
) -> None:
    spec = worker_fixture(EXAMPLE)
    cases = []
    for index in range(3):
        sandbox = spec.sandbox.model_copy(update={
            "template_alias": f"tool-{index}",
            "image_digest": "sha256:" + f"{index + 1:064x}",
        })
        cases.append(spec.workload.cases[0].model_copy(update={
            "case_id": f"case-{index}", "sandbox": sandbox,
        }))
    spec = spec.model_copy(update={
        "workload": spec.workload.model_copy(update={"cases": tuple(cases)}),
        "execution": spec.execution.model_copy(update={"sandbox_create_concurrency": 1}),
        "resources": spec.resources.model_copy(update={
            "template_base_sharing": "disabled" if prove else "required",
        }),
    })
    active = 0
    peak = 0
    template_by_id = {}
    cleanup_calls = []
    start_attempts = {}

    class ApiError(RuntimeError):
        pass

    class Client:
        def __init__(self, **_kwargs):
            pass

        def kill_owned_sandboxes(self, owner_id):
            cleanup_calls.append(owner_id)

    class Lifecycle:
        def __init__(self, _client, *, template, **_kwargs):
            self.template = template
            self.sandbox_id = f"sandbox-{template}-{len(template_by_id)}"

        def start(self):
            nonlocal active, peak
            attempt = start_attempts.get(self.template, 0)
            start_attempts[self.template] = attempt + 1
            if self.template == "tool-1" and attempt == 0:
                raise ApiError(
                    "failed to create shim task: ttrpc err: Receive packet timeout Elapsed(())"
                )
            template_by_id[self.sandbox_id] = self.template
            active += 1
            peak = max(peak, active)

        def close(self):
            nonlocal active
            active -= 1

    def mappings(sandbox_id):
        template = template_by_id[sandbox_id]
        return {("00:01", 7): {
            "path": f"/data/cubelet/volumes/{template}-memory/{template}-memory",
            "size_kib": 3 * 1024 * 1024,
            "rss_kib": 1, "pss_kib": 1, "shared_clean_kib": 0, "shared_dirty_kib": 1,
        }}

    monkeypatch.setattr(qualification_module, "CubeSandboxClient", Client)
    monkeypatch.setattr(qualification_module, "CubeSandboxLifecycle", Lifecycle)
    monkeypatch.setattr(qualification_module, "_sandbox_file_mappings", mappings)
    monkeypatch.setattr(qualification_module, '_template_ram_backing',
        lambda identity, path: dict(path=str(path), device_inode=list(identity), size_bytes=3 * 1024**3))

    prior = tmp_path / "prior-result.json"
    prior.write_text(json.dumps({
        "passed": False,
        "cleanup_errors": [],
        "templates": {"tool-0": [{
            "device_inode": ["00:01", 7],
            "vm_0": {
                "path": "/data/cubelet/volumes/tool-0-memory/tool-0-memory",
                "size_kib": 3 * 1024 * 1024,
                "rss_kib": 1, "pss_kib": 1, "shared_clean_kib": 1,
            },
            "vm_1": {
                "path": "/data/cubelet/volumes/tool-0-memory/tool-0-memory",
                "size_kib": 3 * 1024 * 1024,
                "rss_kib": 1, "pss_kib": 1, "shared_clean_kib": 1,
            },
        }], "replaced-template": []},
    }), encoding="utf-8")

    result = template_base_sharing_test(
        spec, artifact_root=tmp_path / "probe", prior_results=(prior,), prove=prove,
    )

    assert result["passed"] is True
    assert result["template_count"] == 3
    assert result["max_parallel_templates"] == 1
    assert result["live_probe_vm_bound"] == 2
    assert result["peak_live_probe_vms"] == 2
    assert result["template_retry_attempts"] == 1
    assert list(result["template_retry_errors"]) == ["tool-1"]
    assert result["template_count_reused"] == 1
    assert 'replaced-template' not in result['templates']
    assert result["template_count_probed_this_attempt"] == 2
    assert "tool-0" not in start_attempts
    assert peak == 2 and active == 0
    assert len(cleanup_calls) == 1
    assert cleanup_calls[0].startswith("qualification-base-")


def test_template_sharing_artifact_reuses_exact_templates_and_raw_proof(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    spec = worker_fixture(EXAMPLE)
    spec = spec.model_copy(update={
        "resources": spec.resources.model_copy(update={
            "template_base_sharing": "required",
        }),
    })
    template = spec.sandbox.template
    proof_root = tmp_path / "raw"
    proof_root.mkdir()
    (proof_root / "result.json").write_text('{"passed":true}', encoding="utf-8")
    result = {
        "required": True,
        "passed": True,
        "templates": {template: [{"mapping": "measured"}]},
        "template_count": 1,
        "max_parallel_templates": 1,
        "live_probe_vm_bound": 2,
        "peak_live_probe_vms": 2,
        "metric": "test mapping",
    }
    monkeypatch.setattr(
        qualification_module, "_template_sharing_backend_identity",
        lambda: {"files": {"cubelet": "a" * 64}},
    )
    artifact = tmp_path / "sharing.json"
    qualification_module.write_template_base_sharing_artifact(
        spec, result, artifact_root=proof_root, output=artifact,
    )
    reused = spec.model_copy(update={
        "resources": spec.resources.model_copy(update={
            "template_base_sharing_artifact": str(artifact),
        }),
    })
    # An unrelated Cubelet/config update does not invalidate physical mapping
    # evidence for the same immutable templates. Changes to the mapping
    # mechanism itself require an explicitly new proof contract.
    monkeypatch.setattr(
        qualification_module, "_template_sharing_backend_identity",
        lambda: {"files": {"cubelet": "b" * 64}},
    )

    verified = template_base_sharing_test(reused, artifact_root=tmp_path / "unused")

    assert verified["passed"] is True and verified["reused"] is True
    assert verified["template_count"] == 1
    manifest = qualification_input_manifest(reused)
    assert manifest["template_base_sharing_artifact"]["path"] == str(artifact)

    changed = reused.model_copy(update={
        "sandbox": reused.sandbox.model_copy(update={"memory_mib": 4096}),
    })
    with pytest.raises(ValueError, match="exact Tool templates"):
        template_base_sharing_test(changed, artifact_root=tmp_path / "changed")

    reporting = reused.model_copy(update={
        "resources": reused.resources.model_copy(update={"guest_free_page_reporting": True}),
    })
    with pytest.raises(ValueError, match="did not enable guest free-page reporting"):
        template_base_sharing_test(reporting, artifact_root=tmp_path / "reporting")
    with pytest.raises(ValueError, match="did not enable guest free-page reporting"):
        qualification_module.write_template_base_sharing_artifact(
            reporting, result, artifact_root=proof_root, output=tmp_path / "invalid.json",
        )
    with pytest.raises(ValueError, match="did not enable guest free-page reporting"):
        qualification_module._validated_prior_template_evidence(
            proof_root / "result.json", {}, guest_free_page_reporting=True,
        )


def test_dense_multi_numa_qualification_does_not_require_shared_memory(tmp_path):
    from clawbox.experiments.topology import ComputeNode
    spec = worker_fixture(EXAMPLE)
    nodes = tuple(ComputeNode(node_id=f'n{i}', numa_node=i, cpus=str(i),
        memory_capacity_mib=1024, low_watermark_mib=512, high_watermark_mib=768)
        for i in range(2))
    spec = spec.model_copy(update={'resources': spec.resources.model_copy(update={
        'compute_nodes': nodes, 'shared_memory_borrow_limit_mib': None,
        'warm_memory_capacity_mib': 0, 'warm_numa_node': None})})
    result = live_borrow_roundtrip_test(spec, artifact_root=tmp_path/'borrow')
    assert result == {'required': False, 'passed': True, 'borrow_limit_bytes': 0,
                      'shared_capacity_bytes': 0}


def _receipt(spec, *, concurrency: int | None = None) -> dict:
    qualified = qualification_spec(spec, concurrency=concurrency)
    return {
        "tool_capabilities": qualification_module._tool_capabilities(spec),
        "schema_version": QUALIFICATION_SCHEMA_VERSION,
        "source_spec_digest": spec_digest(spec),
        "qualification_contract_digest": qualification_contract_digest(spec),
        "input_manifest": qualification_input_manifest(spec),
        "implementation_digest": implementation_digest(),
        "qualification_spec_digest": spec_digest(qualified),
        "runtime_preflight_command": spec.runtime.preflight_command,
        "guest_collector_drain_ms": spec.execution.guest_collector_drain_ms,
        "qualified_unix_s": 1.0,
        "concurrency": qualified.execution.max_active_sessions,
        "qualified_session_count": max(qualified.execution.concurrency_levels),
        "qualified_case_ids": [
            case.case_id for case in load_workload_cases(qualified.workload)
        ],
        "source_case_count": len(load_workload_cases(spec.workload)),
        "qualified_simulator_cluster_count": qualified.inference.configuration.get(
            'serving_sim_launch', {}).get('cluster_count'),
        "source_case_ids_digest": qualification_module._case_ids_digest(
            load_workload_cases(spec.workload)
        ),
        "target_concurrency": max(spec.execution.concurrency_levels),
        "scope": "capability_smoke",
        "policy_names": [policy.name for policy in qualified.policies],
        "target_node": spec.resources.target_node,
        "runtime_image_digest": spec.runtime.image_digest,
        "tool_image_digest": spec.sandbox.image_digest,
        "tool_image_digests": sorted({
            (case.sandbox or spec.sandbox).image_digest
            for case in spec.workload.cases
        }, key=lambda value: value or ""),
        "run_root": "/results/qualification-test",
        "supervision_fault_test": {"passed": True},
        "runtime_control_test": {"neutral_placement_verified": True, "passed": True, "restore_verified": True},
        "cleanup_verified": True,
        "status": "succeeded",
    }


def test_qualification_uses_all_policies_at_target_concurrency() -> None:
    spec = worker_fixture(EXAMPLE)
    spec = spec.model_copy(update={
        "execution": spec.execution.model_copy(update={"arm_timeout_seconds": 1800}),
    })
    qualified = qualification_spec(spec, concurrency=3)

    assert qualified.inference.configuration["max_model_steps"] == 1
    assert qualified.inference.configuration["time_scale"] == 0.0
    assert spec.inference.configuration["time_scale"] == 1.0
    assert qualified.execution.concurrency_levels == (3,)
    assert qualified.execution.randomized_order is False
    assert qualified.execution.arm_timeout_seconds == 1800
    assert qualified.workload.repetitions == 1
    assert qualified.validation.command == "true"
    assert [item.name for item in qualified.policies] == [
        item.name for item in spec.policies
    ]


@pytest.mark.parametrize("command", [None, "command -v openclaw"])
def test_receipt_requires_executed_runtime_preflight_only_when_configured(
    tmp_path: Path, command: str | None,
) -> None:
    spec = worker_fixture(EXAMPLE)
    spec = spec.model_copy(update={
        "runtime": spec.runtime.model_copy(update={"preflight_command": command}),
    })
    receipt = _receipt(spec)
    path = tmp_path / "qualification.json"
    path.write_text(json.dumps(receipt), encoding="utf-8")
    assert validate_receipt(spec, path)["status"] == "succeeded"

    if command:
        changed = spec.model_copy(update={
            "runtime": spec.runtime.model_copy(update={"preflight_command": "false"}),
        })
        with pytest.raises(ValueError, match="runtime_preflight_command"):
            validate_receipt(changed, path)

    # Pre-fix receipts had no evidence that a Runtime command actually ran.
    receipt.pop("runtime_preflight_command")
    path.write_text(json.dumps(receipt), encoding="utf-8")
    if command:
        with pytest.raises(ValueError, match="runtime_preflight_command"):
            validate_receipt(spec, path)
    else:
        assert validate_receipt(spec, path)["status"] == "succeeded"


def test_receipt_binds_guest_capabilities_and_actual_archive(tmp_path: Path) -> None:
    import hashlib
    from clawbox.experiments.spec import ToolRuntimeOverlaySpec

    spec = worker_fixture(EXAMPLE)
    path = tmp_path / "receipt.json"
    archive = tmp_path / "overlay.tgz"
    archive.write_bytes(b"tested")
    overlay = ToolRuntimeOverlaySpec.model_construct(
        path=str(archive), sha256=hashlib.sha256(archive.read_bytes()).hexdigest())
    def changed(**kwargs):
        return spec.model_copy(update={"execution": spec.execution.model_copy(update=kwargs)})
    tested = changed(tool_runtime_overlay=overlay)
    path.write_text(json.dumps(_receipt(tested)))
    validate_receipt(tested, path)
    signals = spec.execution.clawtune_signals
    for other in (spec, changed(tool_runtime_overlay=overlay, kb_observation_mode="async"),
                  changed(tool_runtime_overlay=overlay, clawtune_signals=signals.model_copy(
                      update={"pytest_eta_smoothing": not signals.pytest_eta_smoothing})),
                  changed(tool_runtime_overlay=overlay, clawtune_signals=signals.model_copy(
                      update={"gpu_scheduler_bridge": not signals.gpu_scheduler_bridge}))):
        with pytest.raises(ValueError, match="tool_capabilities"):
            validate_receipt(other, path)
    archive.write_bytes(b"changed")
    with pytest.raises(ValueError, match="SHA256 mismatch"):
        validate_receipt(tested, path)
    replacement = overlay.model_copy(update={"sha256": hashlib.sha256(archive.read_bytes()).hexdigest()})
    with pytest.raises(ValueError, match="tool_capabilities"):
        validate_receipt(changed(tool_runtime_overlay=replacement), path)


def test_host_live_requires_real_observation_delivery(tmp_path: Path) -> None:
    from types import SimpleNamespace
    def result(valid, claimed, committed):
        return SimpleNamespace(correctness=dict(online_learning_valid=valid, host_knowledge=dict(
            scopes={"one": dict(claimed_executions=claimed, committed_executions=committed)})))
    check = qualification_module._require_verified_learning
    ok = result(True, 1, 1)
    check([ok], tmp_path)
    for bad in (result(False, 1, 1), result(True, 0, 0), result(True, 2, 1)):
        with pytest.raises(RuntimeError, match="host-live"):
            check([ok, bad], tmp_path)


def test_receipt_binds_the_tested_collector_delay(tmp_path: Path) -> None:
    spec = worker_fixture(EXAMPLE)
    path = tmp_path / "qualification.json"
    for delay in (0, 1, 50):
        tested = spec.model_copy(update={
            "execution": spec.execution.model_copy(update={"guest_collector_drain_ms": delay}),
        })
        path.write_text(json.dumps(_receipt(tested)), encoding="utf-8")
        assert validate_receipt(tested, path)["status"] == "succeeded"
        changed = tested.model_copy(update={
            "execution": tested.execution.model_copy(update={"guest_collector_drain_ms": 50 - delay}),
        })
        with pytest.raises(ValueError, match="guest_collector_drain_ms"):
            validate_receipt(changed, path)
    # Existing receipts exercised the previously fixed 50 ms delay.
    receipt = _receipt(tested)
    receipt.pop("guest_collector_drain_ms")
    path.write_text(json.dumps(receipt), encoding="utf-8")
    assert validate_receipt(tested, path)["status"] == "succeeded"
    with pytest.raises(ValueError, match="guest_collector_drain_ms"):
        validate_receipt(changed, path)


def test_receipt_reuses_capability_across_scheduling_and_same_image_template_change(
    tmp_path: Path,
) -> None:
    spec = worker_fixture(EXAMPLE)
    path = tmp_path / "qualification.json"
    path.write_text(json.dumps(_receipt(spec)), encoding="utf-8")

    assert validate_receipt(spec, path)["status"] == "succeeded"

    changed = spec.model_copy(update={
        "execution": spec.execution.model_copy(update={
            "concurrency_levels": (1, 2),
        }),
    })
    assert validate_receipt(changed, path)["status"] == "succeeded"

    transfer_tuned = spec.model_copy(update={
        "resources": spec.resources.model_copy(update={
            "pool_transfer_concurrency": 32,
            "pool_transfer_timeout_seconds": 300,
        }),
        "execution": spec.execution.model_copy(update={
            "sandbox_create_concurrency": 4,
        }),
    })
    assert validate_receipt(transfer_tuned, path)["status"] == "succeeded"

    watch_tuned = spec.model_copy(update={
        "inference": spec.inference.model_copy(update={
            "configuration": {**spec.inference.configuration,
                              "runtime_completion_watch_seconds": 30},
        }),
    })
    assert validate_receipt(watch_tuned, path)["status"] == "succeeded"

    changed_template = spec.model_copy(update={
        "runtime": spec.runtime.model_copy(update={
            "template_id": "different-runtime-template",
        }),
    })
    assert validate_receipt(changed_template, path)["status"] == "succeeded"

    changed_image = spec.model_copy(update={
        "runtime": spec.runtime.model_copy(update={
            "image_digest": "sha256:" + "1" * 64,
        }),
    })
    with pytest.raises(ValueError, match="runtime_image_digest"):
        validate_receipt(changed_image, path)

    stale = _receipt(spec)
    stale["implementation_digest"] = "0" * 64
    path.write_text(json.dumps(stale), encoding="utf-8")
    with pytest.raises(ValueError, match="implementation_digest"):
        validate_receipt(spec, path)


def test_receipt_reuse_rehashes_inputs_without_repeating_semantic_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    spec = worker_fixture(EXAMPLE)
    semantic_manifest = qualification_input_manifest(spec)
    assert current_qualification_input_manifest(spec) == semantic_manifest
    path = tmp_path / "qualification.json"
    path.write_text(json.dumps(_receipt(spec)), encoding="utf-8")
    monkeypatch.setattr(
        qualification_module,
        "validate_inputs",
        lambda _spec: pytest.fail("receipt reuse repeated semantic validation"),
    )

    assert validate_receipt(spec, path)["status"] == "succeeded"


def test_receipt_fast_manifest_matches_semantic_manifest_for_design_spec() -> None:
    spec = worker_fixture(Path("tests/fixtures/experiments/six-dimension.yaml"))
    assert current_qualification_input_manifest(spec) == qualification_input_manifest(spec)


def test_receipt_is_bound_to_trace_contents(tmp_path: Path) -> None:
    spec = worker_fixture(EXAMPLE)
    source = Path(spec.workload.cases[0].replay_trace_reference)
    trace = tmp_path / "trace.jsonl"
    trace.write_bytes(source.read_bytes())
    case = spec.workload.cases[0].model_copy(update={
        "source_reference": str(trace),
        "replay_trace_reference": str(trace),
    })
    spec = spec.model_copy(update={
        "workload": spec.workload.model_copy(update={
            "input": str(trace),
            "cases": (case,),
        }),
    })
    receipt = tmp_path / "qualification.json"
    receipt.write_text(json.dumps(_receipt(spec)), encoding="utf-8")
    assert validate_receipt(spec, receipt)["status"] == "succeeded"

    trace.write_text(trace.read_text(encoding="utf-8") + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match="input_manifest"):
        validate_receipt(spec, receipt)


def test_explicit_bounded_gate_preserves_target_and_case_coverage(tmp_path):
    spec = worker_fixture(EXAMPLE)
    case = spec.workload.cases[0]
    cases = tuple(
        case.model_copy(update={"case_id": f"qualification-case-{index}"})
        for index in range(3)
    )
    spec = spec.model_copy(update={
        "workload": spec.workload.model_copy(update={"cases": cases}),
        "execution": spec.execution.model_copy(
            update={"concurrency_levels": (320, 640, 1280)}),
    })
    path = tmp_path / 'bounded.json'
    receipt = _receipt(spec, concurrency=1)
    path.write_text(json.dumps(receipt))
    verified = validate_receipt(spec, path)
    assert verified['concurrency'] == 1
    assert verified['target_concurrency'] == 1280
    assert verified['scope'] == 'capability_smoke'
    qualified = qualification_spec(spec, concurrency=1)
    assert qualified.execution.concurrency_levels == (3,)
    assert len(qualified.workload.cases) == 3
    assert session_worker_count(expand_matrix(qualified)[0]) == 1
    assert verified['qualified_session_count'] == 3
    assert verified['qualified_case_ids'] == [case.case_id for case in cases]
    receipt['concurrency'] = 0
    path.write_text(json.dumps(receipt))
    with pytest.raises(ValueError, match='concurrency'):
        validate_receipt(spec, path)


def test_default_gate_uses_create_limit_without_repeating_cases():
    spec = worker_fixture(EXAMPLE)
    case = spec.workload.cases[0]
    cases = tuple(
        case.model_copy(update={"case_id": f"qualification-case-{index}"})
        for index in range(3)
    )
    spec = spec.model_copy(update={
        "workload": spec.workload.model_copy(update={"cases": cases}),
        "execution": spec.execution.model_copy(update={
            "concurrency_levels": (1280,),
            "sandbox_create_concurrency": 2,
        }),
    })

    qualified = qualification_spec(spec)

    assert qualified.execution.max_active_sessions == 2
    assert qualified.execution.concurrency_levels == (3,)
    assert session_worker_count(expand_matrix(qualified)[0]) == 2


def test_default_gate_samples_large_corpus_deterministically(tmp_path):
    spec = worker_fixture(EXAMPLE)
    case = spec.workload.cases[0]
    cases = tuple(
        case.model_copy(update={"case_id": f"qualification-case-{index:02d}"})
        for index in range(20)
    )
    spec = spec.model_copy(update={
        "workload": spec.workload.model_copy(update={"cases": cases}),
        "execution": spec.execution.model_copy(update={
            "concurrency_levels": (1280,), "sandbox_create_concurrency": 32,
        }),
    })

    qualified = qualification_spec(spec)

    selected = [case.case_id for case in qualified.workload.cases]
    assert len(selected) == 16
    assert selected[0] == "qualification-case-00"
    assert selected[-1] == "qualification-case-19"
    assert len(set(selected)) == 16
    assert qualified.execution.concurrency_levels == (16,)
    assert qualified.execution.max_active_sessions == 16
    path = tmp_path / 'sampled.json'
    receipt = _receipt(spec)
    path.write_text(json.dumps(receipt))
    assert validate_receipt(spec, path)['source_case_count'] == 20
    receipt['qualified_case_ids'] = receipt['qualified_case_ids'][:-1]
    path.write_text(json.dumps(receipt))
    with pytest.raises(ValueError, match='qualified_case_ids'):
        validate_receipt(spec, path)


def test_single_case_sample_serializes_round_robin_source():
    from clawbox.experiments.spec import ExperimentSpec
    from clawbox.experiments.configuration import dump_experiment
    from clawbox.experiments.spec_types import SessionAssignment

    spec = worker_fixture(EXAMPLE)
    cases = tuple(spec.workload.cases[0].model_copy(update={'case_id': f'case-{i}'})
                  for i in range(2))
    spec = spec.model_copy(update={
        'workload': spec.workload.model_copy(update={
            'cases': cases, 'session_assignment': SessionAssignment.ROUND_ROBIN}),
        'inference': spec.inference.model_copy(update={'configuration': {
            **spec.inference.configuration, 'qualification_case_limit': 1}}),
    })
    qualified = ExperimentSpec.model_validate(yaml.safe_load(dump_experiment(qualification_spec(spec)))["specification"])
    assert len(qualified.workload.cases) == 1
    assert qualified.workload.session_assignment is SessionAssignment.SINGLE_CASE


def test_serving_sim_qualification_uses_one_cluster_by_default():
    from clawbox.experiments.spec import InferenceBackend

    spec = worker_fixture(EXAMPLE)
    configuration = {
        **spec.inference.configuration,
        "serving_sim_launch": {
            "cluster_count": 16,
            "cores": 8,
            "cpu_affinity": list(range(240, 248)),
        },
    }
    spec = spec.model_copy(update={
        "inference": spec.inference.model_copy(update={
            "backend": InferenceBackend.SERVING_SIM,
            "configuration": configuration,
        }),
    })

    qualified = qualification_spec(spec)

    assert qualified.inference.configuration["serving_sim_launch"]["cluster_count"] == 1
    assert spec.inference.configuration["serving_sim_launch"]["cluster_count"] == 16


def test_qualification_limits_are_configurable():
    from clawbox.experiments.spec import InferenceBackend

    spec = worker_fixture(EXAMPLE)
    case = spec.workload.cases[0]
    cases = tuple(
        case.model_copy(update={"case_id": f"qualification-case-{index}"})
        for index in range(12)
    )
    configuration = {
        **spec.inference.configuration,
        "qualification_case_limit": 5,
        "qualification_simulator_cluster_count": 2,
        "serving_sim_launch": {"cluster_count": 16},
    }
    spec = spec.model_copy(update={
        "workload": spec.workload.model_copy(update={"cases": cases}),
        "inference": spec.inference.model_copy(update={
            "backend": InferenceBackend.SERVING_SIM,
            "configuration": configuration,
        }),
    })

    qualified = qualification_spec(spec, concurrency=16)

    assert len(qualified.workload.cases) == 5
    assert qualified.execution.max_active_sessions == 16
    assert qualified.inference.configuration["serving_sim_launch"]["cluster_count"] == 2


def test_zero_qualification_concurrency_is_rejected():
    with pytest.raises(ValueError, match="qualification concurrency must be positive"):
        qualification_spec(worker_fixture(EXAMPLE), concurrency=0)


def test_design_probes_do_not_reuse_off_result_for_native_core(tmp_path):
    from clawbox.experiments.spec import ExperimentSpec
    raw = yaml.safe_load(Path('tests/fixtures/experiments/six-dimension.yaml').read_text())
    raw['environment']['resources']['local_memory_cgroup'] = '/sys/fs/cgroup/cube_sandbox/sandbox'
    raw['workload']['cases'][0]['qos_class'] = 'be'
    raw['comparison']['arms'] = [
        {'name': 'full-off'},
        {'name': 'full-core', 'override': {'placement.cpu_qos_policy': 'idle_core'}},
    ]
    spec = ExperimentSpec.model_validate(raw)
    observed = []

    def probe(child, *, artifact_root):
        observed.append(child.execution.cpu_qos_policy)
        return {'passed': True, 'cpu_qos_policy': child.execution.cpu_qos_policy}

    result = qualification_module.design_probes(spec, probe, artifact_root=tmp_path)
    assert observed == ['off', 'idle_core']
    assert result['by_policy']['full-off'] != result['by_policy']['full-core']


def test_schema4_qualification_clears_frozen_arrivals_but_keeps_qos():
    from clawbox.experiments.configuration import dump_experiment
    from clawbox.experiments.spec import ExperimentSpec
    raw = yaml.safe_load(Path('tests/fixtures/experiments/six-dimension.yaml').read_text())
    raw['environment']['resources']['local_memory_cgroup'] = '/sys/fs/cgroup/cube_sandbox/sandbox'
    raw['workload']['cases'][0]['qos_class'] = 'be'
    raw['mechanisms']['placement']['cpu_qos_policy'] = 'idle_core'
    raw['execution']['session_arrival_offsets_seconds'] = [3.25]
    spec = ExperimentSpec.model_validate(raw)
    raw['execution']['session_arrival_offsets_seconds'] = [10.5]
    changed = ExperimentSpec.model_validate(raw)
    assert qualification_contract_digest(spec) == qualification_contract_digest(changed)
    assert spec_digest(spec) != spec_digest(changed)
    qualified = qualification_spec(spec, concurrency=1)
    restored = ExperimentSpec.model_validate(yaml.safe_load(dump_experiment(qualified))["specification"])
    assert restored.execution.session_arrival_offsets_seconds is None
    assert restored.execution.arrival_schedule.value == 'burst'
    assert restored.workload.cases[0].qos_class == 'be'
    assert expand_matrix(restored)[0].execution.cpu_qos_policy == 'idle_core'


@pytest.mark.skipif(__import__('os').name != 'posix', reason='managed store requires Linux')
@pytest.mark.parametrize('failure', [False, True])
def test_snapshot_roundtrip_routes_to_managed_probe(tmp_path, monkeypatch, failure):
    from clawbox.experiments import managed_snapshot_qualification
    spec = worker_fixture(EXAMPLE)
    observed = []
    def probe(child, artifact_root, node):
        observed.append((child.resources.snapshot_mechanism, artifact_root, node))
        if failure:
            raise RuntimeError('RAM witness mismatch')
        return {'passed': True, 'live_decoded_reclaim_verified': True}
    monkeypatch.setattr(managed_snapshot_qualification, 'probe', probe)
    if failure:
        with pytest.raises(RuntimeError, match='RAM witness mismatch'):
            snapshot_roundtrip_test(spec, artifact_root=tmp_path)
    else:
        assert snapshot_roundtrip_test(spec, artifact_root=tmp_path)['live_decoded_reclaim_verified']
    assert observed == [('incremental-cow', tmp_path, None)]


@pytest.mark.skipif(__import__('os').name != 'posix', reason='managed store requires Linux')
@pytest.mark.parametrize('residual', [0, 1])
@pytest.mark.parametrize('tool_mib', [512, 4096])
def test_live_borrow_roundtrip_executes_during_and_after_rebind(
    tmp_path: Path, monkeypatch, residual, tool_mib,
) -> None:
    import clawbox.experiments.qualification as module

    spec = worker_fixture(EXAMPLE)
    spec = spec.model_copy(update={
        "sandbox": spec.sandbox.model_copy(update={"memory_mib": tool_mib}),
        "resources": spec.resources.__class__.model_validate({
            **spec.resources.model_dump(),
            "pool_memory_budget_mib": 32768,
            "local_memory_low_watermark_mib": 28672,
            "local_memory_high_watermark_mib": 32768,
            "local_memory_capacity_mib": 36864,
            "shared_memory_borrow_limit_mib": 65536,
            "warm_memory_capacity_mib": 131072,
            "local_numa_node": 0,
            "warm_numa_node": 1,
            "local_memory_cgroup": "/sys/fs/cgroup/cube_sandbox/sandbox",
        }),
    })
    calls = []

    class Result:
        exit_code = 0

        def __init__(self, stdout):
            self.stdout = stdout

    class Commands:
        def run(self, command, timeout):
            calls.append(command)
            if command.startswith('free='):
                return Result('CLAWBOX_ALLOCATION_MIB=8')
            return Result(command.removeprefix("printf "))

    class Client:
        def __init__(self, **kwargs):
            pass

        def kill_owned_sandboxes(self, task_uid):
            calls.append("cleanup")

        def list_owned_sandboxes(self, task_uid):
            return []

    class Borrower:
        placements = []
        shared_node = 1
        def borrowed(self):
            return ()
        def __init__(self, *args, shared_pool, **kwargs):
            self.shared_pool = shared_pool

    def record(source, target, local_before, local_after, shared_before, shared_after,
               *, reservation_reused=False):
        return NumaBorrowRecord(
            sandbox_id="sandbox", cgroup="/cgroup/leaf",
            reserved_bytes=4096 * 1024 ** 2, source_node=source,
            target_node=target, started_unix_s=1, completed_unix_s=2,
            service_seconds=.1, local_bytes_before=local_before,
            local_bytes_after=local_after, shared_bytes_before=shared_before,
            shared_bytes_after=shared_after,
            reservation_reused=reservation_reused,
            reservation_released=target == 0 and shared_after == 0,
        )

    class Lifecycle:
        sandbox_id = 'sandbox'
        def __init__(self, client, **kwargs):
            self.sandbox = type("Sandbox", (), {"commands": Commands()})()
            self.borrower = kwargs["numa_borrower"]
            self.reserved = False

        def start(self):
            calls.append("start")

        def borrow_shared(self):
            reused = self.reserved
            if not self.reserved:
                self.borrower.shared_pool.reserve_borrow("sandbox", 4096 * 1024 ** 2)
                self.reserved = True
            return record(0, 1, 5, 1, 0, 4, reservation_reused=reused)

        def return_local_memory(self):
            if not residual:
                self.borrower.shared_pool.release_borrow("sandbox")
                self.reserved = False
            return record(1, 0, 1, 5, 4, residual)

        def close(self):
            calls.append("close")
            if residual:
                self.borrower.shared_pool.release_borrow("sandbox")

    monkeypatch.setattr(module, "CubeSandboxClient", Client)
    monkeypatch.setattr(module, "CubeSandboxLifecycle", Lifecycle)
    monkeypatch.setattr(module, "SandboxNumaBorrower", Borrower)
    monkeypatch.setattr(module, '_capture_borrow_residency',
                        lambda *args: {'resident_bytes': {0: 1, 1: 8}})

    from clawbox.cube.managed_snapshot import SnapshotStore
    from types import SimpleNamespace
    monkeypatch.setattr(SnapshotStore, 'for_experiment', lambda *args, **kwargs:
        SimpleNamespace(register_template=lambda *args: None, start=lambda: None, close=lambda: None))

    result = live_borrow_roundtrip_test(spec, artifact_root=tmp_path / "borrow")

    assert result["passed"] is True
    assert calls[:3] == ["start", "printf local-ready", "printf shared-alive"]
    assert 'df -Pm /dev/shm' in calls[3]
    bound = min(128, tool_mib // 16)
    assert f'count={bound};' in calls[3]
    assert result['allocation_probe_mib'] == 8
    assert calls[4] == 'printf local-again'
    assert calls[-2:] == ["close", "cleanup"]


@pytest.mark.skipif(__import__('os').name == 'nt', reason='guest command requires a POSIX shell')
@pytest.mark.parametrize('free,maximum,expected', [(256, 32, 32), (20, 128, 16), (5, 32, 1), (4, 32, None)])
def test_borrow_probe_shell_enforces_bound_and_stops_before_dd(tmp_path, free, maximum, expected):
    import os
    import subprocess
    from clawbox.experiments.qualification import _borrow_allocation_command

    # Fake only the guest's df/dd; execute the actual shell control flow.
    df = tmp_path / 'df'
    df.write_text(f'#!/bin/sh\nprintf "header\\ntmpfs 1024 0 {free} 0 /dev/shm\\n"\n')
    dd = tmp_path / 'dd'
    witness = tmp_path / 'dd-args'
    dd.write_text('#!/bin/sh\nprintf "%s\\n" "$@" > "$PROBE_WITNESS"\n')
    df.chmod(0o755)
    dd.chmod(0o755)
    result = subprocess.run(['sh', '-c', _borrow_allocation_command('test-probe', maximum)],
        env={**os.environ, 'PATH': str(tmp_path) + ':' + os.environ['PATH'],
             'PROBE_WITNESS': str(witness)}, text=True, capture_output=True)
    if expected is None:
        assert result.returncode != 0 and not witness.exists()
    else:
        assert result.returncode == 0
        assert result.stdout.strip() == f'CLAWBOX_ALLOCATION_MIB={expected}'
        assert f'count={expected}\n' in witness.read_text()


@pytest.mark.skipif(__import__('os').name != 'posix', reason='managed store requires Linux')
@pytest.mark.parametrize('corrupt', [False, True])
def test_peer_qualification_checks_both_new_generations_with_source_hidden(tmp_path, monkeypatch, corrupt):
    from contextlib import contextmanager
    from types import SimpleNamespace
    from clawbox.cube import peer_replica
    from clawbox.experiments.managed_snapshot_qualification import _peer_roundtrip

    nodes = [SimpleNamespace(node_id=f'n{i}', cpus=str(i), numa_node=i) for i in range(2)]
    roots = {n.node_id: tmp_path / n.node_id for n in nodes}
    for root in roots.values():
        root.mkdir()
    domain = SimpleNamespace(placements={})
    from clawbox.experiments.snapshot_pool import WarmSnapshotPool
    from clawbox.experiments.spec_types import SnapshotTier
    vm = SimpleNamespace(storage_domain='n0', peer_control_socket='socket', role='tool',
                         uses_tool_warm=False, _snapshot_tier=SnapshotTier.COLD,
                         snapshot_pool=WarmSnapshotPool(65536), _snapshot_key=None)
    hidden, restored = [], []

    @contextmanager
    def isolate(socket, source):
        hidden.append(source)
        receipt = {'restored': False}
        try:
            yield receipt
        finally:
            hidden.pop()
            receipt['restored'] = True

    def checkpoint():
        vm._replica_memory_path = roots[vm.storage_domain] / 'ram'
        Path(str(vm._replica_memory_path) + '.lineage.json').write_text(json.dumps(
            dict(full_base=False, transferred_bytes=4096)))

    def bind(ready):
        vm.storage_domain = ready['target']
        return dict(snapshot_id=ready['snapshot_id'], memory_path=roots[vm.storage_domain] / 'ram')

    def restore():
        assert hidden == ['n0' if vm.storage_domain == 'n1' else 'n1']
        assert vm.cold_snapshot_root == str(roots[vm.storage_domain] / 'cold')
        assert domain.placements[0] == (str(vm.snapshot_home_node), vm.snapshot_home_node)
        restored.append(vm.storage_domain)

    def digest(signal):
        if signal == 'USR2':
            return len(restored) + 1
        return 0 if corrupt and len(restored) == 2 else len(restored)

    monkeypatch.setattr(peer_replica, 'source_domain_unavailable', isolate)
    vm.checkpoint_and_evict = checkpoint
    vm.export_paused_generation = lambda: dict(snapshot_id=len(restored) + 1)
    vm.bind_replica, vm.restore = bind, restore
    store = SimpleNamespace(spec=SimpleNamespace(local_roots=roots),
                            stage_replica=lambda manifest, target: dict(manifest, target=target))
    if corrupt:
        with pytest.raises(RuntimeError, match='digest mismatch'):
            _peer_roundtrip(vm, domain, nodes, store, digest)
    else:
        proofs = _peer_roundtrip(vm, domain, nodes, store, digest)
        assert [p['digest'] for p in proofs] == [1, 2]
    assert restored == ['n1', 'n0']
    assert not hidden


@pytest.mark.parametrize('fault', [None, 'copy', 'wrong_tier', 'leak'])
def test_peer_warm_probe_uses_both_tiers_in_both_directions(tmp_path, monkeypatch, fault):
    import os
    import time
    from contextlib import contextmanager
    from types import SimpleNamespace as NS
    from clawbox.cube import peer_replica
    from clawbox.experiments.managed_snapshot_qualification import _peer_roundtrip
    from clawbox.experiments.snapshot_pool import WarmSnapshotPool, SnapshotKey
    from clawbox.experiments.spec_types import SnapshotTier
    warm = tmp_path/'warm'
    warm.mkdir()
    nodes = [NS(node_id=f'n{i}', cpus=str(i), numa_node=i) for i in range(2)]
    roots = {n.node_id: tmp_path/n.node_id for n in nodes}
    for root in roots.values():
        root.mkdir()
    pool = WarmSnapshotPool(65536)
    vm = NS(role='tool', storage_domain='n0', peer_control_socket='socket', uses_tool_warm=True,
            snapshot_pool=pool, managed_snapshot_store=NS(tool_warm_seconds=30), _snapshot_key=None)

    @contextmanager
    def isolate(socket, source):
        assert source != vm.storage_domain
        yield {'restored': True}

    def forecast(deadline, revision, expires_at):
        vm.revision = revision
        vm.near = deadline - time.monotonic() < 30

    def checkpoint():
        if vm._snapshot_key and vm._snapshot_tier is SnapshotTier.WARM:
            pool.remove(vm._snapshot_key)
        vm._snapshot_key = SnapshotKey('a', 'tool', vm.revision)
        vm._snapshot_tier = SnapshotTier.WARM if vm.near and fault != 'wrong_tier' else SnapshotTier.COLD
        vm.original = (warm if vm.near else roots[vm.storage_domain])/f'g{vm.revision}.mem'
        vm.original.write_bytes(b'live')
        vm._replica_memory_path = str(vm.original)
        Path(str(vm.original)+'.lineage.json').write_text(json.dumps(dict(full_base=False, transferred_bytes=4096)))
        if vm.near:
            pool.reserve(vm._snapshot_key, 4096)
            pool.commit(vm._snapshot_key, path=str(vm.original), logical_bytes=4096,
                        allocated_bytes=4096, transferred_bytes=4096)

    def bind(ready):
        vm.storage_domain = ready['target']
        alias = (warm if vm.near else roots[vm.storage_domain])/f'alias{vm.revision}.mem'
        if vm.near and fault != 'copy':
            os.link(vm.original, alias)
        else:
            alias.write_bytes(vm.original.read_bytes())
        if vm.near:
            pool.rebind_path(vm._snapshot_key, expected_path=str(vm.original), path=str(alias))
        return dict(snapshot_id=vm.revision, memory_path=str(alias))

    def restore():
        if vm.near:
            pool.retain_for_vm(vm._snapshot_key)
            if fault != 'leak':
                vm.original.unlink()

    monkeypatch.setattr(peer_replica, 'source_domain_unavailable', isolate)
    vm.set_snapshot_next_use, vm.checkpoint_and_evict = forecast, checkpoint
    vm.bind_replica, vm.restore = bind, restore
    vm.export_paused_generation = lambda: dict(snapshot_id=vm.revision)
    store = NS(spec=NS(local_roots=roots, warm_root=warm),
               stage_replica=lambda manifest, target: dict(target=target, transfer=dict(shared_warm_hits=1)))
    args = (vm, NS(placements={}), nodes, store, lambda signal: 'digest')
    if fault:
        with pytest.raises(RuntimeError, match='peer WARM|requested tier'):
            _peer_roundtrip(*args)
    else:
        proofs = _peer_roundtrip(*args)
        assert {(p['source'], p['tier']) for p in proofs} == {
            (n.node_id, tier) for n in nodes for tier in ('warm', 'cold')}
        assert vm.storage_domain == 'n0' and pool.committed_bytes == 4096
