"""Privileged, bounded private-RAM rebase through the running Shim's socket."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import time


def vm_process(sandbox_id: str, proc: Path = Path('/proc')) -> tuple[Path, str]:
    matches = []
    for path in proc.iterdir():
        if not path.name.isdigit():
            continue
        try:
            args = (path/'cmdline').read_bytes().decode().split('\0')
            if ('-id' in args and args[args.index('-id') + 1] == sandbox_id
                    and '-socket' in args):
                matches.append((path, args[args.index('-socket') + 1]))
        except (OSError, UnicodeError, IndexError):
            continue
    if len(matches) != 1:
        raise RuntimeError(f'expected one live Shim for {sandbox_id}, found {len(matches)}')
    return matches[0]


def _sample(process: Path) -> dict:
    relative = next(line[3:] for line in (process/'cgroup').read_text().splitlines()
                    if line.startswith('0::'))
    leaf = Path('/sys/fs/cgroup')/relative.lstrip('/')
    counters = dict(line.split() for line in (leaf/'memory.stat').read_text().splitlines())
    # pid + starttime distinguish a retained VM from PID reuse.
    return dict(pid=int(process.name), starttime=(process/'stat').read_text().rsplit(')', 1)[1].split()[19],
                cgroup=str(leaf), memory_current_bytes=int((leaf/'memory.current').read_text()),
                anon_bytes=int(counters.get('anon', 0)), file_bytes=int(counters.get('file', 0)))


def rebase(sandbox_id: str, config: dict) -> dict:
    process, socket = vm_process(sandbox_id)
    before = _sample(process)
    started = time.monotonic()
    result = subprocess.run([str(process/'exe'), '--clawbox-page-rebase', socket,
                             sandbox_id, json.dumps(config)], capture_output=True,
                            text=True, timeout=125)
    if result.returncode:
        raise RuntimeError(f'private page reclaim failed: {result.stderr.strip()}')
    after = _sample(process)
    if (before['pid'], before['starttime'], before['cgroup']) != (
            after['pid'], after['starttime'], after['cgroup']):
        raise RuntimeError('page reclaim did not retain the same VM process and cgroup')
    report = json.loads(Path(config['data_path']).with_suffix('.rebase.json').read_text())
    return dict(before=before, after=after, native=report, service_seconds=time.monotonic()-started,
                observed_reclaimed_bytes=max(0, before['memory_current_bytes']-after['memory_current_bytes']),
                retained_vm_verified=True)


def invoke(sandbox_id: str, config: dict) -> dict:
    command = [sys.executable, str(Path(__file__).resolve()), sandbox_id, json.dumps(config)]
    if os.geteuid() != 0:
        command = ['sudo', '-n', *command]
    result = subprocess.run(command, capture_output=True, text=True, timeout=135)
    if result.returncode:
        raise RuntimeError(result.stderr.strip() or 'page reclaim helper failed')
    return json.loads(result.stdout)


if __name__ == '__main__':
    print(json.dumps(rebase(sys.argv[1], json.loads(sys.argv[2]))))
