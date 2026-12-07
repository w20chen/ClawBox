#!/usr/bin/env python3
"""Run the frozen paper snapshot ablations and two scalability points once."""

from __future__ import annotations

import json
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
import time


ROOT = Path("/data/clawbox-cpu-gpu-joint-20261206")
MANIFEST = ROOT / "inputs/paper-followup-20261207/manifest.json"
RESULTS = ROOT / "results"
CAMPAIGN = ROOT / "formal-campaign-paper-followup-20261207"
STATE = CAMPAIGN / "state.json"
LOGS = CAMPAIGN / "logs"
MACHINE_ENV = ROOT / "inputs/machine.env"

support = runpy.run_path(str(ROOT / "run-formal-matrix-followup.py"))
runtime = support["main"].__globals__

SOURCE = ROOT / "source-b8ed39f"
ARCHIVE = ROOT / "source-b8ed39f.tar"
NATIVE = SOURCE / "serving_sim/native/target/release/libsim_native.so"
MOONCAKE = SOURCE / "serving_sim/engine/kv_pool/mooncake_shim/lib/libmooncake_sim.so"
DYNAMO = SOURCE / "serving_sim/routers/dynamo_shim_d66/target/release/libdynamo_shim_d66.so"

runtime.update({
    "SOURCE": SOURCE,
    "SOURCE_ARCHIVE": ARCHIVE,
    "SOURCE_ARCHIVE_SHA256": "044863fb059c828d248c75d62d8e97b028c1fb5a809e0ec25b5a720a9c5bbf70",
    "IMPLEMENTATION_COMMIT": "b8ed39f",
    "CAMPAIGN": CAMPAIGN,
    "STATE": STATE,
    "LOGS": LOGS,
    "NATIVE_LIBRARY": NATIVE,
    "MOONCAKE_LIBRARY": MOONCAKE,
    "DYNAMO_LIBRARY": DYNAMO,
    "LIBRARY_DIGESTS": {
        NATIVE: "bf45b3555013faa28dd9674bc701071e196747038601dcf34de3443a1071d349",
        MOONCAKE: "1e88ada722a0a74a321b84310e5ff0f8a55c93d72feca97be16a735080012841",
        DYNAMO: "0b172e95091c8188f287b73ca3f72c44a4cd733d6fbeec82b83cd95a9f5ab945",
    },
})

sha256 = support["sha256"]
verify_source = support["verify_source"]
verify_result = support["verify_result"]
signal_evidence = support["signal_evidence"]
wait_for_host_idle = support["wait_for_host_idle"]
wait_for_simulator_ports = support["wait_for_simulator_ports"]


def save_state(state: dict) -> None:
    temporary = STATE.with_suffix(".tmp")
    temporary.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n")
    os.replace(temporary, STATE)


def verify_frozen_inputs(manifest: dict) -> None:
    expected = {MANIFEST: sha256(MANIFEST)}
    expected[ROOT / manifest["creation_standard"]["path"]] = manifest["creation_standard"]["sha256"]
    reference = manifest["reference"]
    expected[ROOT / reference["baseline"]] = reference["baseline_sha256"]
    expected[ROOT / reference["workload"]] = reference["workload_sha256"]
    for point in manifest["points"]:
        expected[ROOT / point["baseline"]] = point["baseline_sha256"]
        expected[ROOT / point["workload"]] = point["workload_sha256"]
    mismatches = {
        str(path): {"expected": digest, "observed": sha256(path)}
        for path, digest in expected.items()
        if path != MANIFEST and sha256(path) != digest
    }
    if mismatches:
        raise RuntimeError(f"frozen input hash mismatch: {mismatches}")


def main() -> int:
    CAMPAIGN.mkdir(parents=True, exist_ok=True)
    LOGS.mkdir(parents=True, exist_ok=True)
    manifest = json.loads(MANIFEST.read_text())
    if manifest["single_run_per_point"] is not True:
        raise RuntimeError("campaign must remain one run per point")
    verify_frozen_inputs(manifest)
    verify_source()
    reference = manifest["reference"]
    reference_evidence = verify_result(RESULTS / reference["run_id"])
    state = {
        "schema_version": 1,
        "status": "running",
        "started_unix_s": time.time(),
        "manifest": str(MANIFEST),
        "manifest_sha256": sha256(MANIFEST),
        "implementation_commit": manifest["source"]["implementation_commit"],
        "single_run_per_point": True,
        "execution_order": manifest["execution_order"],
        "reference": {**reference, "evidence": reference_evidence},
        "qualification_mode": "auto-policy-specific-for-all-new-points",
        "free_bytes_at_start": shutil.disk_usage(ROOT).free,
        "points": [],
    }
    save_state(state)

    creation_standard = ROOT / manifest["creation_standard"]["path"]
    by_label = {point["label"]: point for point in manifest["points"]}
    for label in manifest["execution_order"]:
        definition = by_label[label]
        run_root = RESULTS / definition["run_id"]
        point = {**definition, "queued_unix_s": time.time()}
        state["points"].append(point)
        state["current"] = label
        if run_root.exists():
            point["evidence"] = verify_result(run_root)
            point["signals"] = signal_evidence(run_root, "T+")
            point["status"] = "valid_existing_single_run"
            save_state(state)
            continue

        point["status"] = "waiting_for_host_idle"
        save_state(state)
        point["host_idle_wait_seconds"] = wait_for_host_idle()
        point["simulator_port_drain_wait_seconds"] = wait_for_simulator_ports()
        point.update({
            "status": "running",
            "started_unix_s": time.time(),
            "free_bytes_before": shutil.disk_usage(ROOT).free,
            "log": str(LOGS / f"{label}.log"),
        })
        save_state(state)
        command = [
            "bash", str(SOURCE / "scripts/clawbox"),
            "--machine-env", str(MACHINE_ENV), "--sudo",
            "--output-root", str(RESULTS), "experiment", "launch",
            "--baseline", str(ROOT / definition["baseline"]),
            "--workload", str(ROOT / definition["workload"]),
            "--creation-standard", str(creation_standard),
            "--run-id", definition["run_id"],
            "--cleanup-timeout-seconds", "1200",
        ]
        print(f"START {label} {definition['run_id']}", flush=True)
        with Path(point["log"]).open("wb") as log:
            completed = subprocess.run(
                command,
                cwd=SOURCE,
                env={**os.environ, "PYTHONUNBUFFERED": "1"},
                stdout=log,
                stderr=subprocess.STDOUT,
            )
        point.update({
            "returncode": completed.returncode,
            "finished_unix_s": time.time(),
            "free_bytes_after": shutil.disk_usage(ROOT).free,
        })
        try:
            point["evidence"] = verify_result(run_root)
            point["signals"] = signal_evidence(run_root, "T+")
        except Exception as exc:
            point["status"] = "invalid"
            point["verification_error"] = f"{type(exc).__name__}: {exc}"
            state["status"] = "stopped_on_invalid_result"
            state["finished_unix_s"] = time.time()
            save_state(state)
            print(f"INVALID {label}: {exc}", flush=True)
            return 2
        point["status"] = "valid"
        save_state(state)
        print(f"DONE {label}", flush=True)

    state.pop("current", None)
    state["status"] = "succeeded"
    state["finished_unix_s"] = time.time()
    state["free_bytes_at_end"] = shutil.disk_usage(ROOT).free
    save_state(state)
    print("CAMPAIGN SUCCEEDED", flush=True)
    return 0


if __name__ == "__main__":
    if sys.argv[1:] == ["--verify-only"]:
        frozen_manifest = json.loads(MANIFEST.read_text())
        verify_frozen_inputs(frozen_manifest)
        verify_source()
        frozen_reference = frozen_manifest["reference"]
        print(json.dumps({
            "manifest_sha256": sha256(MANIFEST),
            "point_count": len(frozen_manifest["points"]),
            "reference": verify_result(RESULTS / frozen_reference["run_id"]),
        }, sort_keys=True))
        raise SystemExit(0)
    raise SystemExit(main())
