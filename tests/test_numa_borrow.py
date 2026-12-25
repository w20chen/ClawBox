from pathlib import Path
import shutil
import subprocess
from threading import Event, Thread
from concurrent.futures import ThreadPoolExecutor
import time

import pytest

from clawbox.experiments.numa_borrow import (
    NumaBorrowUnavailable,
    SandboxNumaBorrower,
    read_numa_anon_bytes,
    read_numa_lru_bytes,
)
from clawbox.experiments.snapshot_pool import WarmSnapshotPool


def make_tree(tmp_path: Path):
    cgroup = tmp_path / "sys/fs/cgroup/cube_sandbox/sandbox"
    leaf = cgroup / "42"
    leaf.mkdir(parents=True)
    (cgroup / "memory.current").write_text("120")
    (cgroup / "memory.numa_stat").write_text(
        "inactive_anon N0=40 N1=10\nactive_anon N0=20 N1=10\n"
        "inactive_file N0=10 N1=5\nactive_file N0=10 N1=5\n"
        "unevictable N0=0 N1=0\n"
    )
    (leaf / "cpuset.mems").write_text("0")
    (leaf / "cpuset.mems.effective").write_text("0")
    (leaf / "memory.current").write_text("80")
    (leaf / "memory.numa_stat").write_text("active_anon N0=80 N1=0\n")
    (leaf / "cgroup.events").write_text("populated 0\n")
    proc = tmp_path / "proc/7"
    proc.mkdir(parents=True)
    (proc / "cmdline").write_bytes(b"qemu\x00sandbox-abc")
    (proc / "cgroup").write_text("0::/cube_sandbox/sandbox/42\n")
    return cgroup, leaf, tmp_path / "proc"


def test_numa_usage_assigns_unattributed_charge_to_local(tmp_path: Path) -> None:
    cgroup, _, _ = make_tree(tmp_path)
    resident, unattributed = read_numa_lru_bytes(cgroup)
    assert resident == {0: 80, 1: 30}
    assert unattributed == 10


def test_anonymous_numa_usage_excludes_shared_file_cache(tmp_path: Path) -> None:
    _, leaf, _ = make_tree(tmp_path)
    (leaf / "memory.numa_stat").write_text(
        "inactive_anon N0=1 N1=20\nactive_anon N0=1 N1=40\n"
        "inactive_file N0=100 N1=0\nactive_file N0=100 N1=0\n"
    )
    assert read_numa_anon_bytes(leaf) == {0: 2, 1: 60}


def test_verified_vm_lookup_does_not_rescan_all_processes(tmp_path, monkeypatch):
    root, leaf, proc = make_tree(tmp_path)
    borrower = SandboxNumaBorrower(root, local_node=0, shared_node=1,
        shared_pool=WarmSnapshotPool(128), proc_root=proc,
        cgroup_mount=tmp_path/'sys/fs/cgroup')
    assert borrower._leaf_for('sandbox-abc') == leaf
    original = Path.iterdir
    def forbidden_scan(path):
        if path == proc:
            raise AssertionError('cached VM lookup scanned /proc')
        return original(path)
    monkeypatch.setattr(Path, 'iterdir', forbidden_scan)
    assert borrower._leaf_for('sandbox-abc') == leaf


def test_preallocated_leaf_avoids_initial_process_scan_and_is_reused(tmp_path, monkeypatch):
    root, leaf, proc = make_tree(tmp_path)
    borrower = SandboxNumaBorrower(root, local_node=0, shared_node=1,
        shared_pool=WarmSnapshotPool(128), proc_root=proc,
        cgroup_mount=tmp_path/'sys/fs/cgroup')
    original = Path.iterdir
    def forbidden_scan(path):
        if path == proc:
            raise AssertionError('preallocated VM lookup scanned /proc')
        return original(path)
    monkeypatch.setattr(Path, 'iterdir', forbidden_scan)
    borrower.pin_local('sandbox-abc', verified_cgroup=leaf)
    assert borrower._leaf_for('sandbox-abc') == leaf


def test_preallocated_leaf_must_be_inside_borrower_domain(tmp_path):
    root, _leaf, proc = make_tree(tmp_path)
    outside = tmp_path/'outside'
    outside.mkdir()
    (outside/'cpuset.mems').write_text('0')
    borrower = SandboxNumaBorrower(root, local_node=0, shared_node=1,
        shared_pool=WarmSnapshotPool(128), proc_root=proc,
        cgroup_mount=tmp_path/'sys/fs/cgroup')
    with pytest.raises(RuntimeError, match='outside the configured domain'):
        borrower.pin_local('sandbox-abc', verified_cgroup=outside)


def test_cached_vm_lookup_rechecks_pid_identity_and_cgroup(tmp_path):
    root, leaf, proc = make_tree(tmp_path)
    borrower = SandboxNumaBorrower(root, local_node=0, shared_node=1,
        shared_pool=WarmSnapshotPool(128), proc_root=proc,
        cgroup_mount=tmp_path/'sys/fs/cgroup')
    assert borrower._leaf_for('sandbox-abc') == leaf
    replacement = root/'43'
    replacement.mkdir()
    (replacement/'cpuset.mems').write_text('0')
    (proc/'7/cgroup').write_text('0::/cube_sandbox/sandbox/43\n')
    assert borrower._leaf_for('sandbox-abc') == replacement
    # PID reuse must not retain the old VM's authority over this leaf.
    (proc/'7/cmdline').write_bytes(b'qemu\0other-sandbox')
    (proc/'8').mkdir()
    (proc/'8/cmdline').write_bytes(b'qemu\0sandbox-abc')
    (proc/'8/cgroup').write_text('0::/cube_sandbox/sandbox/42\n')
    assert borrower._leaf_for('sandbox-abc') == leaf


def test_live_borrow_rebinds_leaf_and_conserves_pool(tmp_path: Path) -> None:
    cgroup, leaf, proc = make_tree(tmp_path)
    pool = WarmSnapshotPool(128, borrow_capacity_bytes=64)

    def write(path: Path, value: str) -> None:
        assert path == leaf / "cpuset.mems"
        path.write_text(value)
        (leaf / "cpuset.mems.effective").write_text(value)

    borrower = SandboxNumaBorrower(
        cgroup, local_node=0, shared_node=1, shared_pool=pool,
        proc_root=proc, cgroup_mount=tmp_path / "sys/fs/cgroup", writer=write,
    )
    record = borrower.borrow("sandbox-abc", 60)
    assert record.target_node == 1
    assert record.effective_mems_before == "0"
    assert record.effective_mems_after == "1"
    assert record.physical_effect == "allocation_policy_changed_no_immediate_shared_growth"
    assert borrower.residency("sandbox-abc").charged_bytes == 80
    assert pool.borrowed_bytes == 60
    assert borrower.borrowed() == ("sandbox-abc",)
    borrower.return_local("sandbox-abc")
    assert pool.borrowed_bytes == 0
    assert leaf.joinpath("cpuset.mems.effective").read_text() == "0"


@pytest.mark.parametrize('resident_headroom', [None, 10])
def test_checkpoint_does_not_touch_reused_leaf_or_lose_shared_cache(tmp_path, resident_headroom):
    root, leaf, proc = make_tree(tmp_path)
    pool = WarmSnapshotPool(128, borrow_capacity_bytes=128,
                            borrow_resident_headroom_bytes=resident_headroom)
    writes = []
    def write(path, value):
        writes.append((path, value))
        path.write_text(value)
        path.with_name(path.name + '.effective').write_text(value)
    borrower = SandboxNumaBorrower(root, local_node=0, shared_node=1,
        shared_pool=pool, proc_root=proc, cgroup_mount=tmp_path/'sys/fs/cgroup',
        writer=write)
    borrower.pin_local('sandbox-abc', verified_cgroup=leaf)
    borrower.borrow('sandbox-abc', 60)
    # The native snapshot completed and another VM took the old pooled leaf.
    (proc/'7/cmdline').write_bytes(b'qemu\0unrelated-vm')
    (leaf/'cgroup.events').write_text('populated 1\n')
    (root/'memory.numa_stat').write_text('active_file N0=0 N1=90\n')
    writes.clear()
    borrower.checkpoint_destroyed('sandbox-abc')
    assert writes == []
    assert borrower.borrowed() == ()
    assert pool.borrowed_bytes == 0
    assert pool.accounted_bytes == 90
    assert pool.borrow_headroom_bytes == 38 - (resident_headroom or 0)
    assert 'sandbox-abc' not in borrower._verified_leaves
    assert 'sandbox-abc' not in borrower._leaf_cache
    # Physical charge falls only after a new aggregate observation proves it.
    pool.observe_shared_live(20)
    assert pool.accounted_bytes == 20
    # Restoring the same identity binds to its new leaf, not the reused one.
    restored = root/'43'
    shutil.copytree(leaf, restored)
    (restored/'cpuset.mems').write_text('0')
    (restored/'cpuset.mems.effective').write_text('0')
    borrower.pin_local('sandbox-abc', verified_cgroup=restored)
    assert borrower._leaf_for('sandbox-abc') == restored
    assert writes == []


def test_checkpoint_accounting_failure_retains_borrow(tmp_path):
    root, leaf, proc = make_tree(tmp_path)
    pool = WarmSnapshotPool(128, borrow_capacity_bytes=64)
    def write(path, value):
        path.write_text(value)
        path.with_name(path.name + '.effective').write_text(value)
    borrower = SandboxNumaBorrower(root, local_node=0, shared_node=1,
        shared_pool=pool, proc_root=proc, cgroup_mount=tmp_path/'sys/fs/cgroup',
        writer=write)
    borrower.borrow('sandbox-abc', 60)
    (root/'memory.numa_stat').unlink()
    with pytest.raises(FileNotFoundError):
        borrower.checkpoint_destroyed('sandbox-abc')
    assert pool.borrowed_bytes == 60
    assert borrower.borrowed() == ('sandbox-abc',)


def test_destroy_settles_only_proven_cube_leaf_reuse(tmp_path):
    root, leaf, proc = make_tree(tmp_path)
    pool = WarmSnapshotPool(128, borrow_capacity_bytes=128)
    writes = []

    def write(path, value):
        writes.append(path)
        path.write_text(value)
        path.with_name(path.name + '.effective').write_text(value)

    borrower = SandboxNumaBorrower(root, local_node=0, shared_node=1,
        shared_pool=pool, proc_root=proc, cgroup_mount=tmp_path/'sys/fs/cgroup', writer=write)
    borrower.pin_local('sandbox-abc', verified_cgroup=leaf)
    borrower.borrow('sandbox-abc', 60)
    writes.clear()
    (leaf/'cgroup.events').write_text('populated 1\n')
    (leaf/'cgroup.procs').write_text('7\n')
    (root/'memory.numa_stat').write_text('active_file N0=0 N1=90\n')
    shim = b'/usr/bin/containerd-shim-cube-rs\0-id\0'
    for cmd in (b'unknown', shim, shim + b'sandbox-abc'):
        (proc/'7/cmdline').write_bytes(cmd)
        with pytest.raises(RuntimeError, match='reservation retained'):
            borrower.release_destroyed('sandbox-abc')
        assert pool.borrowed_bytes == 60
    (proc/'7/cmdline').write_bytes(shim + b'new-owner\0')
    borrower.release_destroyed('sandbox-abc')
    assert writes == []
    assert borrower.borrowed() == () and pool.borrowed_bytes == 0
    assert pool.accounted_bytes == 90
    assert 'sandbox-abc' not in borrower._verified_leaves


def test_return_keeps_reservation_for_residual_remote_pages(tmp_path):
    cgroup, leaf, proc = make_tree(tmp_path)
    pool = WarmSnapshotPool(128, borrow_capacity_bytes=64)
    def write(path, value):
        path.write_text(value)
        path.with_name(path.name + '.effective').write_text(value)
    b = SandboxNumaBorrower(cgroup, local_node=0, shared_node=1, shared_pool=pool,
        proc_root=proc, cgroup_mount=tmp_path/'sys/fs/cgroup', writer=write)
    b.borrow('sandbox-abc', 60)
    (leaf/'memory.numa_stat').write_text('active_anon N0=50 N1=30\n')
    record = b.return_local('sandbox-abc')
    assert not record.reservation_released and record.shared_bytes_after == 30
    assert record.shared_reclaimed_bytes == 0
    assert record.physical_effect == 'local_policy_restored_residual_shared_residency'
    assert pool.borrowed_bytes == 60
    again = b.borrow('sandbox-abc', 60)
    assert again.reservation_reused
    assert again.effective_mems_after == '1'
    assert pool.borrowed_bytes == 60
    with pytest.raises(RuntimeError, match='already using shared'):
        b.borrow('sandbox-abc', 60)
    assert not b.return_local('sandbox-abc').reservation_released
    (leaf/'cgroup.events').write_text('populated 1\n')
    with pytest.raises(RuntimeError, match='reservation retained'):
        b.release_destroyed('sandbox-abc')
    (leaf/'memory.numa_stat').write_text('active_anon N0=80 N1=0\n')
    assert b.return_local('sandbox-abc').reservation_released
    assert pool.borrowed_bytes == 0


def test_local_pin_accepts_native_broad_cpuset_without_rewriting_it(tmp_path):
    root,leaf,proc=make_tree(tmp_path)
    (leaf/'cpuset.cpus.effective').write_text('0-3')
    (leaf/'cpuset.mems.effective').write_text('0-1')
    writes=[]
    def write(path,value):
        writes.append(path.name)
        path.write_text(value)
        path.with_name(path.name+'.effective').write_text(value)
    borrower=SandboxNumaBorrower(root,local_node=0,shared_node=1,cpus='0-1',
        shared_pool=WarmSnapshotPool(128),proc_root=proc,cgroup_mount=tmp_path/'sys/fs/cgroup',writer=write)
    borrower.pin_local('sandbox-abc')
    borrower._verify_cpus(leaf)
    assert (leaf/'cpuset.mems.effective').read_text()=='0-1'
    assert writes==[]


def test_local_pin_uses_effective_policy_and_records_pre_policy_remote_pages(tmp_path):
    root, leaf, proc = make_tree(tmp_path)
    borrower = SandboxNumaBorrower(
        root, local_node=0, shared_node=1, cpus=None,
        shared_pool=WarmSnapshotPool(128), proc_root=proc,
        cgroup_mount=tmp_path/'sys/fs/cgroup',
    )
    (leaf/'memory.numa_stat').write_text('active_file N0=1 N1=100\n')
    borrower.pin_local('sandbox-abc')
    assert borrower.placements[-1]['residency_basis'] == 'insufficient_anonymous_sample_initial_create'
    assert borrower.placements[-1]['local_residency_fraction'] is None
    (leaf/'memory.numa_stat').write_text(
        'active_anon N0=1 N1=100\nactive_file N0=100 N1=0\n'
    )
    borrower._initial_placement_verified.clear()
    (leaf/'memory.numa_stat').write_text(
        'active_anon N0=1 N1=16777216\nactive_file N0=100 N1=0\n'
    )
    observation = borrower.pin_local('sandbox-abc')
    assert observation['remote_anon_residency_bytes'] == 16777216
    (leaf/'cpuset.mems.effective').write_text('1')
    with pytest.raises(RuntimeError, match='excludes requested node'):
        borrower.pin_local('sandbox-abc')


def test_local_pin_does_not_misclassify_warm_snapshot_pages_after_restore(tmp_path):
    root, leaf, proc = make_tree(tmp_path)
    borrower = SandboxNumaBorrower(
        root, local_node=0, shared_node=1, cpus=None,
        shared_pool=WarmSnapshotPool(128), proc_root=proc,
        cgroup_mount=tmp_path/'sys/fs/cgroup',
    )
    borrower.pin_local('sandbox-abc')
    (leaf/'memory.numa_stat').write_text('active_anon N0=1 N1=100\n')
    borrower.pin_local('sandbox-abc')
    assert borrower.placements[-1]['residency_basis'] == 'restore_policy_only'


def test_local_pin_reuses_fresh_priority_placement_evidence(monkeypatch, tmp_path):
    root, leaf, proc = make_tree(tmp_path)
    borrower = SandboxNumaBorrower(
        root, local_node=0, shared_node=1, cpus=None,
        shared_pool=WarmSnapshotPool(128), proc_root=proc,
        cgroup_mount=tmp_path/'sys/fs/cgroup',
    )
    monkeypatch.setattr(
        'clawbox.experiments.numa_borrow.read_numa_lru_bytes',
        lambda _path: pytest.fail('duplicate NUMA residency read'),
    )
    monkeypatch.setattr(
        'clawbox.experiments.numa_borrow.read_numa_anon_bytes',
        lambda _path: pytest.fail('duplicate NUMA anonymous read'),
    )
    borrower.pin_local(
        'sandbox-abc', verified_cgroup=leaf,
        verified_placement={
            'actual_residency_bytes': {0: 24 * 1024 * 1024},
            'actual_anon_residency_bytes': {0: 16 * 1024 * 1024},
            'unattributed_bytes': 4096,
        },
    )
    assert borrower.placements[-1]['actual_residency_bytes'] == {0: 24 * 1024 * 1024}
    assert borrower.placements[-1]['local_residency_fraction'] == 1.0


def test_local_pin_rejects_cgroup_that_excludes_requested_cpus(tmp_path):
    root,leaf,proc=make_tree(tmp_path)
    (leaf/'cpuset.cpus.effective').write_text('2-3')
    borrower=SandboxNumaBorrower(root,local_node=0,shared_node=1,cpus='0-1',
        shared_pool=WarmSnapshotPool(128),proc_root=proc,cgroup_mount=tmp_path/'sys/fs/cgroup')
    with pytest.raises(RuntimeError, match='excludes requested CPUs'):
        borrower.pin_local('sandbox-abc')


def test_local_pin_accepts_retained_borrow_reservation_after_restore(tmp_path):
    root, leaf, proc = make_tree(tmp_path)
    pool = WarmSnapshotPool(128, borrow_capacity_bytes=64)

    def write(path, value):
        path.write_text(value)
        path.with_name(path.name + '.effective').write_text(value)

    borrower = SandboxNumaBorrower(
        root, local_node=0, shared_node=1, shared_pool=pool,
        proc_root=proc, cgroup_mount=tmp_path / 'sys/fs/cgroup', writer=write,
    )
    borrower.borrow('sandbox-abc', 60)
    (leaf / 'memory.numa_stat').write_text('active_anon N0=50 N1=1\n')
    assert not borrower.return_local('sandbox-abc').reservation_released
    borrower.pin_local('sandbox-abc', verified_cgroup=leaf)
    assert borrower.borrowed() == ('sandbox-abc',)
    assert pool.borrowed_bytes == 60
    (leaf / 'memory.numa_stat').write_text('active_anon N0=50 N1=0\n')
    borrower.pin_local('sandbox-abc', verified_cgroup=leaf)
    assert borrower.borrowed() == ()
    assert pool.borrowed_bytes == 0


def test_post_write_failure_keeps_capacity_until_verified_cleanup(tmp_path):
    cgroup, leaf, proc = make_tree(tmp_path)
    pool = WarmSnapshotPool(128, borrow_capacity_bytes=64)
    def write(path, value):
        if value == '0':
            raise OSError('rollback failed')
        path.write_text(value)
        (leaf/'cpuset.mems.effective').write_text('0-1')
        (leaf/'memory.numa_stat').write_text('active_anon N0=50 N1=30\n')
    b = SandboxNumaBorrower(cgroup, local_node=0, shared_node=1, shared_pool=pool,
        proc_root=proc, cgroup_mount=tmp_path/'sys/fs/cgroup', writer=write)
    with pytest.raises(RuntimeError, match='did not take effect'):
        b.borrow('sandbox-abc', 60)
    assert pool.borrowed_bytes == 60 and b.borrowed() == ('sandbox-abc',)
    (leaf/'memory.numa_stat').write_text('active_anon N0=0 N1=0\n')
    (leaf/'memory.current').write_text('0')
    b.release_destroyed('sandbox-abc')
    assert pool.borrowed_bytes == 0


def test_removed_leaf_settles_residual_charge_above_pre_borrow_baseline(tmp_path):
    cgroup, leaf, proc = make_tree(tmp_path)
    pool = WarmSnapshotPool(128, borrow_capacity_bytes=64)

    def write(path, value):
        path.write_text(value)
        path.with_name(path.name + '.effective').write_text(value)

    borrower = SandboxNumaBorrower(
        cgroup, local_node=0, shared_node=1, shared_pool=pool,
        proc_root=proc, cgroup_mount=tmp_path / 'sys/fs/cgroup', writer=write,
    )
    borrower.borrow('sandbox-abc', 60)
    shutil.rmtree(leaf)
    (cgroup / 'memory.numa_stat').write_text(
        'active_anon N0=80 N1=50\n'
    )
    (cgroup / 'memory.current').write_text('130')
    borrower.release_destroyed('sandbox-abc')
    assert pool.borrowed_bytes == 0
    assert pool.accounted_bytes == 50
    pool.observe_shared_live(30)
    assert pool.accounted_bytes == 30


def test_destroy_cleanup_waits_for_delayed_cgroup_removal(tmp_path):
    cgroup, leaf, proc = make_tree(tmp_path)
    pool = WarmSnapshotPool(128, borrow_capacity_bytes=64)

    def write(path, value):
        path.write_text(value)
        path.with_name(path.name + '.effective').write_text(value)

    borrower = SandboxNumaBorrower(
        cgroup, local_node=0, shared_node=1, shared_pool=pool,
        proc_root=proc, cgroup_mount=tmp_path / 'sys/fs/cgroup', writer=write,
        cleanup_timeout_seconds=0.5,
    )
    borrower.borrow('sandbox-abc', 60)
    (leaf/'cgroup.events').write_text('populated 1\n')

    def remove_leaf():
        time.sleep(0.05)
        shutil.rmtree(leaf)

    remover = Thread(target=remove_leaf)
    remover.start()
    borrower.release_destroyed('sandbox-abc')
    remover.join()
    assert pool.borrowed_bytes == 0


@pytest.mark.parametrize('resident_headroom', [None, 10])
def test_destroy_cleanup_keeps_unreclaimable_cache_without_waiting(tmp_path, resident_headroom):
    cgroup, leaf, proc = make_tree(tmp_path)
    pool = WarmSnapshotPool(128, borrow_capacity_bytes=128,
                            borrow_resident_headroom_bytes=resident_headroom)
    (leaf / 'memory.reclaim').write_text('')
    writes = []

    def write(path, value):
        writes.append((path, value))
        if path.name == 'cpuset.mems':
            path.write_text(value)
            path.with_name(path.name + '.effective').write_text(value)
        elif path.name == 'memory.reclaim':
            raise AssertionError('destroy must not reclaim a reusable pooled leaf')

    borrower = SandboxNumaBorrower(
        cgroup, local_node=0, shared_node=1, shared_pool=pool,
        proc_root=proc, cgroup_mount=tmp_path / 'sys/fs/cgroup', writer=write,
    )
    borrower.borrow('sandbox-abc', 60)
    (leaf / 'memory.numa_stat').write_text('active_anon N0=50 N1=30\n')
    (cgroup / 'memory.numa_stat').write_text('active_file N0=0 N1=90\n')
    writes.clear()

    borrower.release_destroyed('sandbox-abc')

    assert writes == []
    assert pool.borrowed_bytes == 0
    assert pool.accounted_bytes == 90
    assert pool.borrow_headroom_bytes == 38 - (resident_headroom or 0)
    assert borrower.borrowed() == ()
    assert 'sandbox-abc' not in borrower._leaf_cache
    # Only a later physical observation can make these bytes available.
    pool.observe_shared_live(20)
    assert pool.accounted_bytes == 20


@pytest.mark.parametrize('removed', [False, True])
def test_destroy_missing_parent_sample_retains_reservation(tmp_path, removed):
    root, leaf, proc = make_tree(tmp_path)
    pool = WarmSnapshotPool(128, borrow_capacity_bytes=64)
    def write(path, value):
        path.write_text(value)
        path.with_name(path.name + '.effective').write_text(value)
    borrower = SandboxNumaBorrower(root, local_node=0, shared_node=1,
        shared_pool=pool, proc_root=proc, cgroup_mount=tmp_path/'sys/fs/cgroup', writer=write)
    borrower.borrow('sandbox-abc', 60)
    if removed:
        shutil.rmtree(leaf)
    (root/'memory.numa_stat').unlink()
    with pytest.raises(FileNotFoundError):
        borrower.release_destroyed('sandbox-abc')
    assert pool.borrowed_bytes == 60
    assert borrower.borrowed() == ('sandbox-abc',)


def test_borrow_failure_rolls_back_capacity(tmp_path: Path) -> None:
    cgroup, _, proc = make_tree(tmp_path)
    pool = WarmSnapshotPool(128, borrow_capacity_bytes=64)
    borrower = SandboxNumaBorrower(
        cgroup, local_node=0, shared_node=1, shared_pool=pool,
        proc_root=proc, cgroup_mount=tmp_path / "sys/fs/cgroup",
        writer=lambda *_: (_ for _ in ()).throw(OSError("denied")),
    )
    with pytest.raises(OSError, match="denied"):
        borrower.borrow("sandbox-abc", 60)
    assert pool.borrowed_bytes == 0


def test_timed_out_borrow_is_recoverable_after_verified_local_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from clawbox.experiments.numa_borrow import _NumaRebindTimeout
    cgroup, leaf, proc = make_tree(tmp_path)
    pool = WarmSnapshotPool(128, borrow_capacity_bytes=64)

    def write(path, value):
        if value == "1":
            raise _NumaRebindTimeout("timed out updating cpuset.mems")
        (leaf / "cpuset.mems").write_text("0")
        (leaf / "cpuset.mems.effective").write_text("0")
    borrower = SandboxNumaBorrower(
        cgroup, local_node=0, shared_node=1, shared_pool=pool,
        proc_root=proc, cgroup_mount=tmp_path / "sys/fs/cgroup",
        cleanup_timeout_seconds=30, writer=write,
    )

    with pytest.raises(NumaBorrowUnavailable, match="timed out updating"):
        borrower.borrow("sandbox-abc", 60)

    assert pool.borrowed_bytes == 0
    assert borrower.borrowed() == ()


@pytest.mark.parametrize("failure", ["timeout", "killed", "failed"])
def test_incomplete_process_migration_never_accepts_effective_mask_or_queues_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str,
) -> None:
    cgroup, leaf, proc = make_tree(tmp_path)
    pool = WarmSnapshotPool(128, borrow_capacity_bytes=64)
    calls = []

    def run(command, **kwargs):
        calls.append(command)
        # Linux publishes the new mask before its migration queue finishes.
        (leaf / "cpuset.mems.effective").write_text("1")
        assert command[-1] == "1"
        assert command[-3].endswith("numa_rebind.py")
        if failure == "timeout":
            raise subprocess.TimeoutExpired(command, 31)
        return subprocess.CompletedProcess(command, 137 if failure == "killed" else 1, "", "incomplete")

    monkeypatch.setattr(subprocess, "run", run)
    borrower = SandboxNumaBorrower(
        cgroup, local_node=0, shared_node=1, shared_pool=pool,
        proc_root=proc, cgroup_mount=tmp_path / "sys/fs/cgroup",
        cleanup_timeout_seconds=30,
    )
    with pytest.raises(RuntimeError, match="retain the reservation"):
        borrower.borrow("sandbox-abc", 60)
    assert len(calls) == 1
    assert pool.borrowed_bytes == 60
    assert borrower.borrowed() == ("sandbox-abc",)


def test_busy_shared_rebind_defers_borrow_without_reserving(tmp_path):
    from threading import Event
    root, leaf, proc = make_tree(tmp_path)
    pool = WarmSnapshotPool(128, borrow_capacity_bytes=128)
    borrower = SandboxNumaBorrower(root, local_node=0, shared_node=1,
        shared_pool=pool, proc_root=proc, cgroup_mount=tmp_path/'sys/fs/cgroup',
        writer=lambda *_: pytest.fail("busy rebind must not change the VM"))
    held, release = Event(), Event()
    def hold_other_domain_rebind():
        with pool.rebind_lock:
            held.set()
            release.wait(5)
    thread = Thread(target=hold_other_domain_rebind)
    thread.start()
    assert held.wait(2)
    try:
        with pytest.raises(NumaBorrowUnavailable, match="in progress"):
            borrower.borrow('sandbox-abc', 80)
        assert pool.borrowed_bytes == 0
        assert (leaf/'cpuset.mems').read_text() == '0'
        assert pool.snapshot()['active_transfers'] == {}
    finally:
        release.set()
        thread.join(2)


@pytest.mark.parametrize('operation', ['borrow', 'return', 'destroy', 'incomplete'])
def test_slow_vm_operation_does_not_block_other_vm_placement(tmp_path, monkeypatch, operation):
    from clawbox.experiments.numa_borrow import NumaRebindIncomplete
    root, leaf, proc = make_tree(tmp_path)
    other = root / '43'
    shutil.copytree(leaf, other)
    pool = WarmSnapshotPool(128, borrow_capacity_bytes=128)
    entered, release, same_started = Event(), Event(), Event()
    should_block = False

    def write(path, value):
        if should_block:
            entered.set()
            assert release.wait(5), 'test did not release the slow operation'
            if operation == 'incomplete':
                raise NumaRebindIncomplete('migration outcome unknown')
        if path.name == 'memory.reclaim':
            (leaf / 'memory.numa_stat').write_text('active_anon N0=80 N1=0\n')
        else:
            path.write_text(value)
            path.with_name(path.name + '.effective').write_text(value)

    borrower = SandboxNumaBorrower(root, local_node=0, shared_node=1,
        shared_pool=pool, proc_root=proc, cgroup_mount=tmp_path/'sys/fs/cgroup',
        writer=write)
    borrower.pin_local('sandbox-abc', verified_cgroup=leaf)
    borrower.pin_local('sandbox-other', verified_cgroup=other)
    if operation in {'return', 'destroy'}:
        borrower.borrow('sandbox-abc', 60)
    if operation == 'destroy':
        original = borrower._shared_usage
        def blocked_parent_sample(path):
            entered.set()
            assert release.wait(5), 'test did not release the parent observation'
            return original(path)
        monkeypatch.setattr(borrower, '_shared_usage', blocked_parent_sample)
    should_block = True

    def slow_operation():
        if operation == 'return':
            return borrower.return_local('sandbox-abc')
        if operation == 'destroy':
            return borrower.release_destroyed('sandbox-abc')
        return borrower.borrow('sandbox-abc', 60)

    def same_vm_observation():
        same_started.set()
        return borrower.observe_resident('sandbox-abc')

    with ThreadPoolExecutor(max_workers=4) as workers:
        slow = workers.submit(slow_operation)
        try:
            assert entered.wait(2)
            assert pool.borrowed_bytes == 60
            assert workers.submit(borrower.borrowed).result(timeout=1) == ('sandbox-abc',)
            same = workers.submit(same_vm_observation)
            assert same_started.wait(1)
            # The actual placement path must finish while migration is blocked.
            observation = workers.submit(borrower.pin_local, 'sandbox-other',
                                         verified_cgroup=other).result(timeout=1)
            assert observation['effective_mems'] == '0'
            assert not same.done()
            if operation in {'borrow', 'return', 'incomplete'}:
                with pytest.raises(NumaBorrowUnavailable, match='in progress'):
                    workers.submit(borrower.borrow, 'sandbox-other', 60).result(timeout=1)
                assert pool.borrowed_bytes == 60
        finally:
            release.set()
        if operation == 'incomplete':
            with pytest.raises(NumaRebindIncomplete):
                slow.result(timeout=2)
            assert pool.borrowed_bytes == 60
        else:
            slow.result(timeout=2)
            assert pool.borrowed_bytes == (60 if operation == 'borrow' else 0)
        same.result(timeout=2)
