from pathlib import Path
import os
import errno
import subprocess
import sys

import psutil
import pytest

from clawbox.experiments import owned_process_cleanup as cleanup


def test_reap_only_retired_owned_native_shim(tmp_path, monkeypatch):
    leaf = tmp_path / 'vm'
    leaf.mkdir()
    (leaf / 'cgroup.procs').write_text('10\n11\n12\n13\n14\n15\n')
    calls = []
    commands = {
        10: ['/bin/containerd-shim-cube-rs', '-id', 'owned'],
        11: ['/bin/containerd-shim-cube-rs', '-id', 'other-project'],
        12: ['/bin/python', '-id', 'owned'],
        13: ['/bin/containerd-shim-cube-rs', '-id', 'owned-suffix'],
        14: ['/bin/containerd-shim-cube-rs', '-id'],
    }

    class Process:
        def __init__(self, pid): self.pid = pid
        def cmdline(self):
            if self.pid == 15: raise psutil.NoSuchProcess(self.pid)
            return commands[self.pid]
        def create_time(self): return 123
        def terminate(self): calls.append(('term', self.pid))
        def kill(self): calls.append(('kill', self.pid))

    def wait(processes, timeout):
        assert timeout == 2
        return (processes, []) if ('kill', 10) in calls else ([], processes)

    monkeypatch.setattr(cleanup.psutil, 'Process', Process)
    monkeypatch.setattr(cleanup.psutil, 'wait_procs', wait)
    rows = cleanup.reap_retired_vm_shims({'owned'}, cgroup_root=tmp_path)
    assert calls == [('term', 10), ('kill', 10)]
    assert rows == [{'pid': 10, 'sandbox_id': 'owned', 'created_at': 123,
                     'signals': ['SIGTERM', 'SIGKILL']}]


def test_cleanup_accepts_normal_native_exit_without_signals(tmp_path, monkeypatch):
    (tmp_path / 'cgroup.procs').write_text('10')

    class Process:
        pid = 10
        def __init__(self, pid): pass
        def cmdline(self): return ['/bin/containerd-shim-cube-rs', '-id', 'owned']
        def create_time(self): return 123

    monkeypatch.setattr(cleanup.psutil, 'Process', Process)
    monkeypatch.setattr(cleanup.psutil, 'wait_procs', lambda processes, timeout: (processes, []))
    assert cleanup.reap_retired_vm_shims({'owned'}, cgroup_root=tmp_path)[0]['signals'] == []


def test_missing_local_cgroup_does_not_touch_processes(tmp_path, monkeypatch):
    monkeypatch.setattr(cleanup.psutil, 'Process', lambda pid: pytest.fail('unexpected process access'))
    assert cleanup.reap_retired_vm_shims({'owned'}, cgroup_root=tmp_path / 'absent') == []


def test_disappearing_native_cgroup_is_already_clean(tmp_path, monkeypatch):
    (tmp_path / 'cgroup.procs').write_text('10')
    def vanished(path, *args, **kwargs): raise FileNotFoundError(errno.ENOENT, 'gone', str(path))
    monkeypatch.setattr(Path, 'read_text', vanished)
    assert cleanup.reap_retired_vm_shims({'owned'}, cgroup_root=tmp_path) == []


def test_threaded_leaf_process_listing_is_supplied_by_parent(tmp_path, monkeypatch):
    (tmp_path / 'cgroup.procs').write_text('')
    leaf = tmp_path / 'vcpu'
    leaf.mkdir()
    (leaf / 'cgroup.procs').write_text('')
    (leaf / 'cgroup.type').write_text('threaded')
    original = Path.read_text
    def read(path, *args, **kwargs):
        if path == leaf / 'cgroup.procs': raise OSError(errno.EOPNOTSUPP, 'threaded cgroup')
        return original(path, *args, **kwargs)
    monkeypatch.setattr(Path, 'read_text', read)
    assert cleanup.reap_retired_vm_shims({'owned'}, cgroup_root=tmp_path) == []


@pytest.mark.skipif(not Path('/sys/fs/cgroup/cube_sandbox/sandbox').is_dir(),
                    reason='native Cube cgroup layout is available only on the VM host')
def test_native_cgroup_layout_can_be_inspected_without_signaling():
    assert cleanup.reap_retired_vm_shims({'clawbox-test-no-such-sandbox'}) == []


def test_signal_pid_reuse_is_not_retried_against_new_process(tmp_path, monkeypatch):
    (tmp_path / 'cgroup.procs').write_text('10')
    calls = []
    class Process:
        pid = 10
        def __init__(self, pid): pass
        def cmdline(self): return ['/bin/containerd-shim-cube-rs', '-id', 'owned']
        def create_time(self): return 123
        def terminate(self):
            calls.append('identity-gone')
            raise psutil.NoSuchProcess(10)
        def kill(self): pytest.fail('must not signal the replacement process')
    monkeypatch.setattr(cleanup.psutil, 'Process', Process)
    monkeypatch.setattr(cleanup.psutil, 'wait_procs',
                        lambda processes, timeout: (processes, []) if calls else ([], processes))
    assert cleanup.reap_retired_vm_shims({'owned'}, cgroup_root=tmp_path)[0]['signals'] == []


@pytest.mark.skipif(os.name != 'posix', reason='POSIX process and signal lifecycle')
def test_real_retired_process_exits_and_unowned_process_survives(tmp_path):
    program = ('import signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); '
               'print("READY", flush=True); time.sleep(30)')
    children = []
    try:
        for identity in ['owned', 'unowned']:
            child = subprocess.Popen(['/test/containerd-shim-cube-rs', '-c', program, '-id', identity],
                                     executable=sys.executable, stdout=subprocess.PIPE, text=True)
            children.append(child)
            assert child.stdout.readline().strip() == 'READY'
        (tmp_path / 'cgroup.procs').write_text('\n'.join(str(child.pid) for child in children))
        rows = cleanup.reap_retired_vm_shims({'owned'}, cgroup_root=tmp_path)
        assert rows[0]['signals'] == ['SIGTERM', 'SIGKILL']
        assert rows[0]['pid'] == children[0].pid
        assert not psutil.pid_exists(children[0].pid)
        assert children[1].poll() is None
    finally:
        for child in children:
            if child.poll() is None: child.kill()
            child.wait()
