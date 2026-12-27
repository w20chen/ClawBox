import os
import subprocess
from unittest.mock import Mock

import pytest

from clawbox.cube.lifecycle import CubeSandboxLifecycle
from clawbox.experiments import memory
from clawbox.experiments.spec import ManagedSnapshotSpec
from clawbox.experiments.worker import _runtime_probe_command


def test_runtime_prefetch_preserves_serialization_and_separates_budgets():
    legacy = ManagedSnapshotSpec(hot_prefetch_mib=32)
    assert 'runtime_hot_prefetch_mib' not in legacy.model_dump(mode='json')
    assert legacy.prefetch_mib('runtime') == 32
    assert legacy.model_dump_json() == ManagedSnapshotSpec(
        hot_prefetch_mib=32, runtime_hot_prefetch_mib=None).model_dump_json()
    for tool, runtime in [(32, 0), (0, 16), (0, 32), (0, 64)]:
        spec = ManagedSnapshotSpec(hot_prefetch_mib=tool, runtime_hot_prefetch_mib=runtime)
        assert spec.prefetch_mib('tool') == tool
        assert spec.prefetch_mib('runtime') == spec.model_dump()['runtime_hot_prefetch_mib'] == runtime
    with pytest.raises(ValueError):
        ManagedSnapshotSpec(runtime_hot_prefetch_mib=-1)


@pytest.mark.parametrize('exited', [False, True])
def test_runtime_fault_windows_are_incremental_and_consumed_once(monkeypatch, exited):
    vm = CubeSandboxLifecycle(None, template='t', node_name='n', ownership=None, role='runtime')
    sampler = memory.SandboxRSSSampler.__new__(memory.SandboxRSSSampler)
    sampler.sandbox_id, sampler._process_paths, sampler._counter_baseline = 'vm', (), None
    sampler.close = Mock()
    vm._restore_fault_sampler = sampler

    def counters(value):
        return {('123', 42): dict(minor_faults=value, major_faults=value*2, disk_read_bytes=value*4096)}

    monkeypatch.setattr(memory, 'sandbox_process_fault_counters', Mock(side_effect=[
        counters(10), counters(13), None if exited else counters(18)]))
    vm.begin_runtime_window()
    assert not vm.runtime_window_delta('model_relay_reconnected')
    first = vm.runtime_window_delta('sandbox_restored')
    assert first['host_vm_minor_faults_delta'] == 3
    assert first['host_vm_major_faults_delta'] == 6
    assert first['host_vm_disk_read_bytes_delta'] == 12288
    last = vm.runtime_window_delta('model_relay_reconnected')
    assert last['host_vm_minor_faults_delta'] == (None if exited else 5)
    assert last['host_vm_major_faults_delta'] == (None if exited else 10)
    assert last['host_vm_disk_read_bytes_delta'] == (None if exited else 20480)
    assert not vm.runtime_window_delta('model_relay_reconnected')
    sampler.close.assert_called_once()


@pytest.mark.parametrize('relay_status,pid', [(0, 'live'), (1, 'live'), (0, '0'), (0, 'invalid')])
def test_restore_probe_requires_checkpoint_and_live_pid(tmp_path, relay_status, pid):
    path = tmp_path / 'agent pid'
    path.write_text(str(os.getpid()) if pid == 'live' else pid)
    command = _runtime_probe_command(str(path), checkpoint=True)
    result = subprocess.run(['sh', '-c', f'curl() {{ echo response; return {relay_status}; }}; ' + command],
                            capture_output=True, text=True)
    success = relay_status == 0 and pid == 'live'
    assert (result.returncode == 0) == success
    assert result.stdout == (str(os.getpid()) if success else '')
