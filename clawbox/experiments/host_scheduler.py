"""Read-only host vCPU scheduler accounting over a Tool VM execution window."""
from pathlib import Path
from functools import lru_cache
import time


@lru_cache(maxsize=4096)
def _vcpu_paths(processes, process_identities, expected_vcpus):
    # PID/start-time identities come from the existing VM fault-counter read.
    # A restored VM has a new identity, so it cannot reuse old thread paths.
    paths = []
    for process in processes:
        for thread in (process / 'task').iterdir():
            fields = (thread / 'stat').read_text().rsplit(')', 1)
            if fields[0].split('(', 1)[1].startswith('vcpu'):
                paths.append(thread)
    if len(paths) != expected_vcpus:
        raise ValueError(f'expected {expected_vcpus} vCPU threads, found {len(paths)}')
    return tuple(paths)


class HostVcpuSchedulerObservation:
    def __init__(self, sandbox_id: str, processes: tuple[Path, ...], expected_vcpus: int,
                 *, process_identities: tuple | None = None):
        self.sandbox_id = sandbox_id
        self.processes = processes
        self.expected_vcpus = expected_vcpus
        self.process_identities = process_identities
        self.threads = None
        started = time.monotonic()
        cpu_started = time.thread_time()
        self.before, self.error = self._read()
        self.started = time.monotonic()
        self.read_seconds = self.started - started
        self.read_cpu_seconds = time.thread_time()-cpu_started

    def _read(self):
        rows = {}
        try:
            for process in self.processes:
                if self.sandbox_id.encode() not in (process / 'cmdline').read_bytes():
                    raise ValueError('VM process identity changed')
            if self.threads is None:
                discover = (_vcpu_paths if self.process_identities is not None
                            else _vcpu_paths.__wrapped__)
                self.threads = discover(self.processes, self.process_identities, self.expected_vcpus)
            for thread in self.threads:
                fields = (thread / 'stat').read_text().rsplit(')', 1)
                if not fields[0].split('(', 1)[1].startswith('vcpu'):
                    raise ValueError('vCPU thread identity changed')
                start_ticks = int(fields[1].split()[19])
                counters = tuple(map(int, (thread / 'schedstat').read_text().split()))
                if len(counters) != 3 or min(counters) < 0:
                    raise ValueError('invalid schedstat counters')
                rows[(thread.parent.parent.name, thread.name, start_ticks)] = counters
        except (OSError, ValueError, IndexError) as exc:
            return None, f'{type(exc).__name__}: {exc}'
        return rows, None

    def stop(self) -> dict:
        started = time.monotonic()
        cpu_started = time.thread_time()
        after, error = self._read()
        ended = time.monotonic()
        result = {'scope': 'host_vm_vcpu_threads_execution_window',
                  'status': 'unavailable', 'error': self.error or error,
                  'window_seconds': ended-self.started,
                  'read_seconds': self.read_seconds+ended-started,
                  'read_cpu_seconds': self.read_cpu_seconds+time.thread_time()-cpu_started,
                  'runtime_ns': None, 'runqueue_wait_ns': None,
                  'timeslices': None, 'threads': []}
        if self.before is None or after is None:
            return result
        if self.before.keys() != after.keys():
            result['error'] = 'vCPU thread identity changed'
            return result
        for key, old in self.before.items():
            delta = tuple(b-a for a,b in zip(old, after[key]))
            if min(delta) < 0:
                result['error'] = 'vCPU scheduler counter reset'
                result['threads'] = []
                return result
            result['threads'].append(dict(pid=key[0], tid=key[1], start_ticks=key[2],
                                          runtime_ns=delta[0], runqueue_wait_ns=delta[1],
                                          timeslices=delta[2]))
        result.update(status='measured', error=None)
        for metric in ('runtime_ns', 'runqueue_wait_ns', 'timeslices'):
            result[metric] = sum(row[metric] for row in result['threads'])
        return result
