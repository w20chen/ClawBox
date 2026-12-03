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
from clawbox.experiments.worker import session_worker_count
from clawbox.experiments.numa_borrow import NumaBorrowRecord
from clawbox.experiments.spec import (
    expand_matrix, load_experiment, load_workload_cases, spec_digest,
)


EXAMPLE = Path("tests/fixtures/experiments/getting-started.yaml")


def test_warm_restore_receipt_requires_success_for_each_node_and_both_roles():
    import copy
    module = qualification_module
    restored = {"operation": "restore", "status": "ok", "storage_observations": {
        "warm_expansion_fallback": {"tier": "cold"}}}
    leaf = {"passed": True, "pair_checkpoint_verified": True,
            "timings": [restored], "runtime_timings": [restored]}
    evidence = {"passed": True, "templates": {"tpl": {"passed": True,
        "nodes": {"node0": leaf, "node1": copy.deepcopy(leaf)}}}}
    assert module._warm_restore_fallback_proven(evidence)
    node1 = evidence["templates"]["tpl"]["nodes"]["node1"]
    node1["runtime_timings"] = []
    assert not module._warm_restore_fallback_proven(evidence)
    node1["runtime_timings"] = [dict(restored, status="error")]
    assert not module._warm_restore_fallback_proven(evidence)
    assert not module._warm_restore_fallback_proven({"passed": True,
        "cold_relocation_verified": True})  # Old background-spill-only receipt.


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


def test_snapshot_probe_uses_one_template_per_vm_shape() -> None:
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


def test_template_sharing_probe_releases_each_pair_before_next_template(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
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
        "resources": spec.resources.model_copy(update={"template_base_sharing": "required"}),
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
        spec, artifact_root=tmp_path / "probe", prior_results=(prior,),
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
            "dependency_install_concurrency": 8,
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


@pytest.mark.parametrize('page_backend', [None, 'page_cache', 'warm_blocks'])
def test_receipt_reuse_rehashes_inputs_without_repeating_semantic_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, page_backend,
) -> None:
    spec = worker_fixture(EXAMPLE)
    if page_backend is not None:
        from clawbox.experiments.spec import SnapshotPageManagementSpec
        shim = tmp_path / 'shim'
        shim.write_bytes(b'CLAWBOX_WARM_BLOCKS_V1')
        pages = SnapshotPageManagementSpec(prefetch_budget_mib=128,
            backend=page_backend, warm_cache_vmm_binary=str(shim))
        spec = spec.model_copy(update={'execution': spec.execution.model_copy(
            update={'snapshot_page_management': pages})})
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


@pytest.mark.parametrize('pair,eviction', [(False, 'wait_aware_pressure'),
    (True, 'wait_aware_pressure'), (True, 'gpu_aware_pressure')])
@pytest.mark.parametrize('storage,scheduling,fail_spill', [('warm-only', 'static', False), ('tiered', 'snapshot_only', False), ('tiered', 'joint', False), ('tiered', 'joint', True)])
def test_snapshot_roundtrip_uses_configured_mechanism_and_cleans(
    tmp_path: Path, monkeypatch, storage, scheduling, fail_spill, pair, eviction,
) -> None:
    import clawbox.experiments.qualification as module
    from clawbox.experiments.spec_types import EvictionPolicy

    spec = worker_fixture(EXAMPLE)
    spec = spec.model_copy(update={
        "policies": (fixture_policy("predicted-wait-snapshot").model_copy(
            update={"runtime_snapshot": pair, "eviction": EvictionPolicy(eviction)}),),
        "resources": spec.resources.model_copy(update={
            "prediction_artifact": "/data/p50.json",
            "snapshot_storage": storage,
            "snapshot_compression": "none",  # This fake models raw snapshot spills.
            "memory_scheduling": scheduling,
            "pool_transfer_concurrency": 2,
            "pool_transfer_timeout_seconds": 17,
            "warm_snapshot_root": "/mnt/warm",
            "warm_memory_capacity_mib": 8192,
        }),
    })
    calls: list[str] = []

    class CommandResult:
        exit_code = 0
        stdout = ""

    class Commands:
        def run(self, command, timeout):
            calls.append(command)
            result = CommandResult()
            result.stdout = ("4242" if command.startswith("nohup sleep")
                             else command.removeprefix("printf "))
            return result

    class Files:
        value = ""

        def write(self, path, value):
            assert path == "/tmp/clawbox-qualification-state"
            self.value = value

        def read(self, path):
            assert path == "/tmp/clawbox-qualification-state"
            return self.value

    class Client:
        def __init__(self, **kwargs):
            pass

        def kill_owned_sandboxes(self, task_uid):
            calls.append("cleanup:" + task_uid)

        def list_owned_sandboxes(self, task_uid):
            return []

    class Lifecycle:
        def __init__(self, client, **kwargs):
            assert kwargs["snapshot_mechanism"] == "incremental-cow"
            assert kwargs["snapshot_storage"] == storage
            assert kwargs['default_snapshot_tier'].value == 'warm'
            assert kwargs['snapshot_pool'].transfer_concurrency == 2
            assert kwargs['snapshot_pool'].transfer_timeout_seconds == 17
            self.sandbox = type(
                "Sandbox", (), {"commands": Commands(), "files": Files()},
            )()
            self.numa_borrower = kwargs.get("numa_borrower")
            self.timings = []
            self.generation = 0
            self.pool = kwargs['snapshot_pool']
            self.snapshot_key = None
            self.role = kwargs['role']
            self.resident = False

        def start(self):
            calls.append("start")
            self.resident = True

        def checkpoint_and_evict(self):
            from clawbox.experiments.snapshot_pool import SnapshotKey
            calls.append("checkpoint")
            self.generation += 1
            if self.snapshot_key is not None:
                self.pool.remove(self.snapshot_key)
            self.snapshot_key = SnapshotKey('qualification', self.role, self.generation)
            self.pool.reserve(self.snapshot_key, 128)
            def spill(_manifest):
                assert self.pool.accounted_bytes == self.pool.capacity_bytes
                calls.append('spill')
                if fail_spill:
                    raise LookupError('external Base unavailable')
            self.pool.commit(
                self.snapshot_key, path=f'/warm/g{self.generation}.mem',
                logical_bytes=4096, allocated_bytes=128,
                transferred_bytes=128,
                spiller=spill,
            )
            self.timings.append({
                "operation": "checkpoint", "status": "ok",
                "snapshot_metrics": {
                    "full_base": self.generation == 1,
                    "lineage_layers": self.generation,
                    "logical_bytes": 4096,
                    "transferred_bytes": 4096 if self.generation == 1 else 128,
                },
            })
            self.resident = False
            return .1

        def restore(self):
            calls.append("restore")
            self.resident = True

        def close(self):
            calls.append("close")

    monkeypatch.setattr(module, "CubeSandboxClient", Client)
    monkeypatch.setattr(module, "CubeSandboxLifecycle", Lifecycle)
    if fail_spill:
        with pytest.raises(RuntimeError, match="snapshot qualification failed.*external Base unavailable"):
            snapshot_roundtrip_test(spec, artifact_root=tmp_path / "probe")
        receipt = json.loads((tmp_path / "probe/result.json").read_text())
        assert receipt["passed"] is False and receipt["cleanup_errors"] == []
        assert calls[-2] == "close" and calls[-1].startswith("cleanup:")
        return
    result = snapshot_roundtrip_test(spec, artifact_root=tmp_path / "probe")

    assert result["passed"] is True
    assert result["incremental_delta_verified"] is True
    assert result['pair_checkpoint_verified'] is pair
    assert spec.policies[0].eviction is EvictionPolicy(eviction)
    assert result['pair_probe_eligibility'] == ('known_idle_pair' if pair else None)
    if pair:
        assert calls.count('checkpoint') == 4
        assert calls.count('restore') == 4
        assert calls.count('kill -0 4242') == 2
        assert calls.count('close') == 2
        assert len(result['runtime_timings']) == 2
        assert result['cold_relocation_verified'] is (True if storage == 'tiered' else None)
        return
    assert calls[0:5] == [
        "start", "printf qualification-before", "checkpoint", "restore",
        "checkpoint",
    ]
    tail = ["spill", "restore", "close"] if storage == "tiered" else ["restore", "close"]
    assert calls[5:5 + len(tail)] == tail
    assert calls[5 + len(tail)].startswith("cleanup:qualification-snapshot-")
    assert result["cold_relocation_verified"] == (
        True if storage == "tiered" else None
    )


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
