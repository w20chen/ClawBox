"""Reclaim a stopped worker's owned store after verified VM destruction."""
from contextlib import ExitStack
import json
import os
from pathlib import Path
import re
import shutil

import psutil


def process_is_alive(identity):
    try:
        process = psutil.Process(identity['pid'])
        return abs(process.create_time()-identity['create_time']) < .05 and process.status() != psutil.STATUS_ZOMBIE
    except psutil.Error:
        return False


def cleanup_managed_stores(artifact_root: Path, *, config_path=Path('/run/clawbox-snapshot-store.json'),
                           guard_path=Path('/run/clawbox-snapshot-store.lock')):
    import fcntl
    removed = []
    for manifest in artifact_root.glob('**/clawbox-pages-*/store.json'):
        root = manifest.parent.resolve(strict=True)
        if not root.is_relative_to(artifact_root.resolve(strict=True)):
            raise RuntimeError('managed store manifest escaped its artifact directory')
        if not re.fullmatch(r'clawbox-pages-[0-9a-f]{32}', root.name):
            raise RuntimeError('invalid managed store ownership directory')
        state = json.loads(manifest.read_text())
        if process_is_alive(state['owner']):
            raise RuntimeError('snapshot worker is still alive; abort it before cleaning its store')
        targets = []
        for value in state['directories']:
            path = Path(value)
            if not re.fullmatch(re.escape(root.name)+r'(?:-node[0-9]+)?', path.name):
                raise RuntimeError('snapshot cleanup directory does not match its owner')
            if path.is_symlink():
                raise RuntimeError('snapshot cleanup refuses a symlink directory')
            if path.exists():
                targets.append(path.resolve(strict=True))
        with ExitStack() as stack:
            config = json.loads(config_path.read_text()) if config_path.exists() else None
            owns_config = config is not None and Path(config['registry']).resolve() == root/'objects'
            if owns_config:
                guard = stack.enter_context(guard_path.open('a'))
                fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
                socket = Path(config['socket'])
                if socket != Path(state['socket']):
                    raise RuntimeError('snapshot service socket differs from its owner manifest')
            # Native handles hold these shared leases, including across CoW
            # mappings. Probe all leases before deleting any directory.
            for target in targets:
                for path in target.glob('*.lease'):
                    fd = os.open(path, os.O_RDWR | os.O_CLOEXEC | os.O_NOFOLLOW)
                    lease = stack.enter_context(os.fdopen(fd, 'r+b'))
                    fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
            for target in targets:
                shutil.rmtree(target)
                removed.append(str(target))
            if owns_config:
                socket.unlink(missing_ok=True)
                config_path.unlink()
    return removed
