from clawbox.experiments.host_scheduler import HostVcpuSchedulerObservation


def thread(process, tid, *, name='vcpu0', ticks=500, counters=(100, 30, 2)):
    path = process / 'task' / str(tid)
    path.mkdir(parents=True, exist_ok=True)
    fields = ['0'] * 20
    fields[0], fields[19] = 'S', str(ticks)
    (path / 'stat').write_text(f'{tid} ({name}) ' + ' '.join(fields))
    (path / 'schedstat').write_text(' '.join(map(str, counters)))
    return path


def process(tmp_path):
    p = tmp_path / '100'
    p.mkdir()
    (p / 'cmdline').write_bytes(b'cube\0sandbox-a\0')
    return p


def test_two_vcpus_exclude_vmm_threads_and_retain_measured_zero(tmp_path):
    p = process(tmp_path)
    thread(p, 101)
    thread(p, 102, name='vcpu1')
    thread(p, 103, name='io (worker)')
    observer = HostVcpuSchedulerObservation('sandbox-a', (p,), 2)
    thread(p, 101, counters=(400, 80, 4))
    thread(p, 103, name='io (worker)', counters=(10000, 8000, 100))
    result = observer.stop()
    assert result['status'] == 'measured'
    assert (result['runtime_ns'], result['runqueue_wait_ns'], result['timeslices']) == (300, 50, 2)
    assert next(t for t in result['threads'] if t['tid'] == '102')['runtime_ns'] == 0
    assert result['read_seconds'] >= 0


def test_reused_tid_and_counter_reset_are_unavailable(tmp_path):
    p = process(tmp_path)
    thread(p, 101)
    observer = HostVcpuSchedulerObservation('sandbox-a', (p,), 1)
    thread(p, 101, ticks=501)
    assert observer.stop()['error'] == 'vCPU thread identity changed'
    observer = HostVcpuSchedulerObservation('sandbox-a', (p,), 1)
    thread(p, 101, ticks=501, counters=(1, 0, 0))
    result = observer.stop()
    assert result['status'] == 'unavailable'
    assert result['runtime_ns'] is None
    assert result['error'] == 'vCPU scheduler counter reset'


def test_missing_thread_or_schedstat_is_not_zero(tmp_path):
    p = process(tmp_path)
    path = thread(p, 101)
    observer = HostVcpuSchedulerObservation('sandbox-a', (p,), 2)
    assert observer.stop()['status'] == 'unavailable'
    observer = HostVcpuSchedulerObservation('sandbox-a', (p,), 1)
    (path / 'schedstat').unlink()
    result = observer.stop()
    assert result['status'] == 'unavailable'
    assert result['runqueue_wait_ns'] is None


def test_cache_scoped_to_process_start_identity(tmp_path):
    from clawbox.experiments.host_scheduler import _vcpu_paths
    p = process(tmp_path)
    thread(p, 101)
    first = HostVcpuSchedulerObservation('sandbox-a', (p,), 1,
                                         process_identities=(('100', 50),))
    assert first.stop()['status'] == 'measured'
    hits = _vcpu_paths.cache_info().hits
    second = HostVcpuSchedulerObservation('sandbox-a', (p,), 1,
                                          process_identities=(('100', 50),))
    assert second.stop()['status'] == 'measured'
    assert _vcpu_paths.cache_info().hits == hits+1
    misses = _vcpu_paths.cache_info().misses
    third = HostVcpuSchedulerObservation('sandbox-a', (p,), 1,
                                         process_identities=(('100', 51),))
    assert third.stop()['status'] == 'measured'
    assert _vcpu_paths.cache_info().misses == misses+1
