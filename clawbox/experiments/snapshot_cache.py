"""Expendable immutable WARM blocks; SSD lineage always owns checkpoint state."""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass, field
import hashlib
import json
import os
from pathlib import Path
from threading import RLock
from typing import Any


def validate_backend(spec, root: Path, numa_node: int) -> None:
    import subprocess
    if os.name != 'posix' or os.sysconf('SC_PAGE_SIZE') != 4096:
        raise RuntimeError('WARM block cache requires Linux with 4 KiB host pages')
    mount = json.loads(subprocess.run(
        ['findmnt', '--json', '--target', str(root), '-o', 'FSTYPE,OPTIONS'],
        check=True, capture_output=True, text=True).stdout)['filesystems'][0]
    options = mount['options'].split(',')
    if mount['fstype'] != 'tmpfs' or 'noswap' not in options or f'mpol=bind:{numa_node}' not in options:
        raise RuntimeError('WARM block cache requires tmpfs noswap and the configured NUMA bind; run experiment host apply')
    marker = b'CLAWBOX_WARM_BLOCKS_V1'
    previous = b''
    with open(spec.warm_cache_vmm_binary, 'rb') as binary:
        while data := binary.read(1024 * 1024):
            if marker in previous + data:
                return
            previous = data[-len(marker):]
    raise RuntimeError('installed shim lacks CLAWBOX_WARM_BLOCKS_V1; build/install the matching CubeSandbox patch set')


def identity(path: Path) -> dict[str, int]:
    stat = path.stat()
    if path.is_symlink():
        raise ValueError(f"snapshot cache does not accept symlinks: {path}")
    return dict(dev=stat.st_dev, ino=stat.st_ino, size=stat.st_size,
                mtime_sec=stat.st_mtime_ns // 10**9, mtime_nsec=stat.st_mtime_ns % 10**9)


def manifest_path(snapshot: Path) -> Path:
    return Path(str(snapshot) + ".warm-cache.json")


def cleanup_owned_cache(warm_root: Path, run_id: str, arm_id: str,
                        *, proc_root: Path = Path('/proc')) -> dict[str, Any]:
    """Called after owned worker/VM cleanup by experiment abort/cleanup.

    Only this run/arm's expendable blocks are removed. A mapped file, symlink,
    or unexpected entry fails cleanup instead of deleting uncertain ownership.
    """
    import re
    if any(not re.fullmatch(r'[A-Za-z0-9_.-]+', value) for value in (run_id, arm_id)):
        raise ValueError('invalid run/arm identity for cache cleanup')
    root = warm_root.resolve(strict=True)
    target = root / f'.clawbox-blocks-{run_id}-{arm_id}'
    if target.is_symlink() or target.resolve().parent != root:
        raise RuntimeError('unsafe WARM cache cleanup target')
    if not target.exists():
        return dict(path=str(target), removed_bytes=0, removed_blocks=0)
    files = list(target.iterdir())
    if any(p.is_symlink() or not p.is_file() or not re.fullmatch('[a-f0-9]{64}',p.name) for p in files):
        raise RuntimeError(f'unexpected entries in owned WARM cache: {target}')
    for proc in proc_root.iterdir():
        if not proc.name.isdigit():
            continue
        try:
            if str(target) + '/' in (proc / 'maps').read_text():
                raise RuntimeError(f'WARM cache still mapped by PID {proc.name}: {target}')
        except (FileNotFoundError, ProcessLookupError):
            pass
    removed = sum(p.stat().st_size for p in files)
    for path in files:
        path.unlink()
    target.rmdir()
    return dict(path=str(target), removed_bytes=removed, removed_blocks=len(files))


@dataclass
class _Block:
    path: Path
    size: int
    source: dict[str, int]
    cached: dict[str, int]
    pins: set[str] = field(default_factory=set)


class WarmBlockCache:
    """LRU copies, pinned from publication through native VM destruction.

    A fixed reservation includes every cached byte, even pinned copies. Admission
    skips when only pinned blocks remain. Eviction never mutates authoritative RAM.
    The caller serializes prepare/restore/release with the VM snapshot lock.
    """

    def __init__(self, root: Path, capacity: int, pool: Any):
        self.root, self.capacity, self.pool = root, capacity, pool
        self._lock = RLock()
        self._blocks: OrderedDict[str, _Block] = OrderedDict()
        self._owners: dict[str, set[str]] = {}
        self._used = 0
        self._evicted = 0
        pool.reserve_cache(str(root), capacity)
        try:
            root.mkdir(parents=False, exist_ok=False)
        except BaseException:
            pool.release_cache(str(root))
            raise

    def add(self, snapshot: Path, item: Any, read: Any) -> tuple[dict[str, Any] | None, bool]:
        source = identity(item.path)
        key = hashlib.sha256(json.dumps(
            [source, item.offset, item.length], sort_keys=True).encode()).hexdigest()
        owner = str(snapshot)
        # Serializing cache admission/copy avoids double reservations and races
        # with eviction. I/O is chunk bounded by candidate_chunk_kib.
        with self._lock:
            block = self._blocks.get(key)
            hit = block is not None
            if block is None:
                if item.length > self.capacity:
                    return None, False
                for victim, candidate in list(self._blocks.items()):
                    if self._used + item.length <= self.capacity:
                        break
                    if not candidate.pins:
                        candidate.path.unlink()
                        self._used -= candidate.size
                        self._evicted += candidate.size
                        del self._blocks[victim]
                if self._used + item.length > self.capacity:
                    return None, False
                data = read(item)
                if data is None:
                    return None, False
                if len(data) != item.length or identity(item.path) != source:
                    raise RuntimeError("snapshot cache source changed or short read")
                path = self.root / key
                try:
                    with path.open("xb") as output:
                        output.write(data)
                    path.chmod(0o444)
                    block = _Block(path, item.length, source, identity(path))
                except BaseException:
                    path.unlink(missing_ok=True)
                    raise
                self._blocks[key] = block
                self._used += item.length
            self._blocks.move_to_end(key)
            block.pins.add(owner)
            self._owners.setdefault(owner, set()).add(key)
            return dict(gpa=item.gpa, length=item.length, source_path=str(item.path),
                        source_offset=item.offset, source_identity=source,
                        cache_path=str(block.path), cache_identity=block.cached), hit

    def publish(self, snapshot: Path, entries: list[dict[str, Any]]) -> None:
        target = manifest_path(snapshot)
        temporary = Path(str(target) + ".tmp")
        temporary.write_text(json.dumps(dict(schema_version=1, entries=entries)), encoding="utf-8")
        os.replace(temporary, target)

    def release(self, snapshot: Path) -> None:
        with self._lock:
            manifest_path(snapshot).unlink(missing_ok=True)
            for key in self._owners.pop(str(snapshot), ()):
                self._blocks[key].pins.discard(str(snapshot))

    def metrics(self) -> dict[str, Any]:
        with self._lock:
            return dict(cache_root=str(self.root), cache_capacity_bytes=self.capacity, cache_used_bytes=self._used,
                        cache_pinned_bytes=sum(b.size for b in self._blocks.values() if b.pins),
                        cache_evicted_bytes=self._evicted, cache_blocks=len(self._blocks))

    def evict_unpinned(self) -> int:
        with self._lock:
            released = 0
            for key, block in list(self._blocks.items()):
                if not block.pins:
                    block.path.unlink()
                    released += block.size
                    del self._blocks[key]
            self._used -= released
            self._evicted += released
            return released

    def close(self) -> None:
        with self._lock:
            if self._owners:
                raise RuntimeError("WARM block cache still pinned: finish VM cleanup before cache cleanup")
            for block in self._blocks.values():
                block.path.unlink()
            self._blocks.clear()
            self.root.rmdir()
            self._used = 0
            self.pool.release_cache(str(self.root))
