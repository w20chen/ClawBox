"""Finish native process cleanup after the owned sandboxes leave Cube's API."""
from pathlib import Path
import errno

import psutil


def reap_retired_vm_shims(owned_ids: set[str], *,
                          cgroup_root: Path = Path('/sys/fs/cgroup/cube_sandbox/sandbox')) -> list[dict]:
    """Reap only exact journal identities in this host's native VM cgroup.

    Call after successful semantic API deletion, once the worker has stopped.
    API absence alone does not prove that a detached native shim exited.
    psutil's Process identity checks protect signal delivery against PID reuse.
    """
    if not owned_ids or not cgroup_root.is_dir():
        return []
    root = cgroup_root.resolve()
    processes, records = [], []
    pids = set()
    for path in root.rglob('cgroup.procs'):
        try:
            pids.update(int(pid) for pid in path.read_text().split())
        except OSError as error:
            # Cube can remove an empty leaf while we enumerate it. Threaded
            # vCPU leaves expose threads, not process membership; their domain
            # parent supplies cgroup.procs and remains in this traversal.
            if error.errno == errno.ENOENT:
                continue
            if (error.errno == errno.EOPNOTSUPP
                    and (path.parent / 'cgroup.type').read_text().strip() == 'threaded'):
                continue
            raise
    for pid in sorted(pids):
        try:
            process = psutil.Process(pid)
            argv = process.cmdline()
            if (not argv or Path(argv[0]).name != 'containerd-shim-cube-rs'
                    or argv.count('-id') != 1):
                continue
            index = argv.index('-id') + 1
            if index >= len(argv) or argv[index] not in owned_ids:
                continue
            processes.append(process)
            records.append({'pid': pid, 'sandbox_id': argv[index],
                            'created_at': process.create_time(), 'signals': []})
        except psutil.NoSuchProcess:
            continue
    # Native teardown can outlive the delete response briefly. Avoid sending
    # signals to a shim which is already completing its normal exit path.
    _, alive = psutil.wait_procs(processes, timeout=2)
    by_pid = {row['pid']: row for row in records}
    for method, label in [('terminate', 'SIGTERM'), ('kill', 'SIGKILL')]:
        for process in alive:
            try:
                getattr(process, method)()
                by_pid[process.pid]['signals'].append(label)
            except psutil.NoSuchProcess:
                pass
        _, alive = psutil.wait_procs(alive, timeout=2)
    if alive:
        raise RuntimeError('owned retired VM shims did not exit: '
                           + ', '.join(str(process.pid) for process in alive))
    return records
