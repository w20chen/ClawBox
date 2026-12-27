import os
import sys
from pathlib import Path

import pytest


# Native tuning tests intentionally exercise the explicitly selected ClawTune
# implementation when one is configured, then the main-branch sibling used by
# a developer checkout.  This must match the source selected by ClawBox itself;
# otherwise one process can mix an older checkout with a newer installed wheel.
_configured_clawtune_src = os.getenv("CLAWTUNE_SIDECAR_SRC")
_clawtune_src = (
    Path(_configured_clawtune_src).expanduser()
    if _configured_clawtune_src
    else Path(__file__).resolve().parents[2] / "ClawTune" / "services" / "sidecar" / "src"
)
if _configured_clawtune_src and not _clawtune_src.is_dir():
    raise RuntimeError(f"CLAWTUNE_SIDECAR_SRC does not exist: {_clawtune_src}")
if _clawtune_src.is_dir():
    sys.path.insert(0, str(_clawtune_src.resolve()))


@pytest.fixture(scope="session")
def clawtune_shell_parser() -> Path:
    """Require ClawTune's native parser on Linux; unsupported clients may skip."""
    if sys.platform != "linux":
        pytest.skip("ClawTune's pinned mvdan adapter is exercised on Linux")

    from tool_resource.mvdan_client import MvdanClientError, ensure_compatible_adapter

    try:
        return ensure_compatible_adapter()
    except MvdanClientError:
        raise


@pytest.fixture
def paper_cases():
    """Include the Python replay exceptions with the same workspace as the real cases."""
    from clawbox.experiments.configuration import read_document

    path = Path(__file__).parents[1] / 'configs/experiments/full1280/paper12/baseline.yaml'
    baseline = read_document(path)
    sandbox = dict(baseline['environment']['sandbox'], workspace='/testbed')
    sandbox.pop('allow_internet_access')
    return [dict(case_id=x, source='swe_rebench', source_reference=x, sandbox=sandbox)
            for x in ('a', 'b', *baseline['execution']['replay_system_python_cases'])]


@pytest.fixture
def paper(tmp_path, monkeypatch, paper_cases):
    """Synthetic cases and matching peer evidence for offline policy tests."""
    import hashlib
    import json

    from clawbox.experiments import snapshot_host
    from clawbox.experiments.configuration import WorkloadConfig, read_document

    root = Path(__file__).parents[1] / 'configs/experiments/full1280/paper12'
    baseline = read_document(root / 'baseline.yaml')
    # Peer policies are explicit experiments; the deployment default uses
    # shared storage. Keep their receipt/calibration contract covered here.
    baseline['environment']['resources']['managed_snapshot'].update(
        private_storage='tool_warm', hot_prefetch_mib=0)
    baseline['peer_storage'] = dict(
        host_receipt='/data/clawbox-paper12-peer/receipt.json',
        native_control_socket='/data/clawbox-paper12-peer/control/native.sock',
        restore_calibration='/data/clawbox-paper12-peer/restore-calibration.json',
    )
    baseline['environment']['resources']['cold_snapshot_root'] = None
    baseline['mechanisms']['placement']['resume_policy'] = 'cost-aware'
    raw = read_document(root / 'workload.yaml')
    raw['tasks']['cases'] = paper_cases
    path = tmp_path / 'host.yaml'
    snapshot_host.init(path)
    plan = snapshot_host.load(path).model_dump()
    plan['shared_dram']['capacity_mib'] = 102400
    plan['receipt'] = baseline['peer_storage']['host_receipt']
    storage = snapshot_host.storage_configuration(snapshot_host.SnapshotStorageHostSpec.model_validate(plan))
    receipt = dict(status='applied', schema_version=2, host_configuration=plan, storage=storage)
    data = json.dumps(receipt).encode()
    calibration = dict(measured=True, host_receipt_sha256=hashlib.sha256(data).hexdigest(),
                       provenance='unit-test-only', costs=dict(effective_transfer_mib_per_second=100,
                       import_seconds=.1, native_restore_seconds=.2, resource_wait_seconds=1))
    paths = dict(baseline['peer_storage'])
    read_bytes, read_text = Path.read_bytes, Path.read_text

    def read_receipt(file):
        if file == Path(paths['host_receipt']):
            return json.dumps(receipt).encode()
        return read_bytes(file)

    def read_calibration(file, *args, **kw):
        if file == Path(paths['restore_calibration']):
            return json.dumps(calibration)
        return read_text(file, *args, **kw)

    monkeypatch.setattr(Path, 'read_bytes', read_receipt)
    monkeypatch.setattr(Path, 'read_text', read_calibration)
    return baseline, WorkloadConfig.model_validate(raw), receipt, calibration
