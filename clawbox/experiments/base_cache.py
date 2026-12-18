"""Inspect and clean up historical base caches and verify peer SSD backing."""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import stat
import subprocess

import yaml
from pydantic import Field, model_validator

from .spec import StrictFrozenModel

REGISTRY = Path("/run/clawbox/base-cache.json")
MIB = 1024 * 1024


class BaseCachePlan(StrictFrozenModel):
    warm_root: str
    numa_node: int = Field(ge=0)
    capacity_mib: int = Field(gt=0)
    vmm_binary: str
    templates: dict[str, str] = Field(min_length=1)
    aliases: dict[str, list[str]] = Field(default_factory=dict)

    @model_validator(mode="after")
    def valid_paths(self):
        if set(self.aliases) - set(self.templates):
            raise ValueError("base cache aliases must name selected template identities")
        for value in (self.warm_root, self.vmm_binary, *self.templates.values(),
                      *(p for paths in self.aliases.values() for p in paths)):
            if not value.startswith("/") or ".." in Path(value).parts:
                raise ValueError(f"base cache paths must be absolute without '..': {value}")
        if any(not key.strip() for key in self.templates):
            raise ValueError("template identities must not be empty")
        return self


def load_plan(path: Path) -> BaseCachePlan:
    return BaseCachePlan.model_validate(yaml.safe_load(path.read_text()))


def identity(path: Path) -> dict:
    value = path.lstat()
    if not stat.S_ISREG(value.st_mode):
        raise ValueError(f"base cache requires a regular file, not a symlink: {path}")
    return {"dev": value.st_dev, "ino": value.st_ino, "size": value.st_size,
            "mtime_sec": value.st_mtime_ns // 1_000_000_000,
            "mtime_nsec": value.st_mtime_ns % 1_000_000_000}


def allocated(path: Path) -> int:
    return path.stat().st_blocks * 512


def digest(path: Path, *, discard_source_cache: bool = False) -> str:
    with path.open("rb") as stream:
        result = hashlib.file_digest(stream, "sha256").hexdigest()
        if discard_source_cache and hasattr(os, "posix_fadvise"):
            os.posix_fadvise(stream.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)
        return result


def _assert_idle() -> None:
    # A paused snapshot has no cache dependency: its lineage names the SSD base.
    # Do not rely just on the experiment cgroup; other Cube users may be live.
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            command = (entry / "cmdline").read_bytes().split(b"\0")
            name = Path(os.fsdecode(command[0])).name if command else ""
            if name in {"cloud-hypervisor", "cube-hypervisor", "containerd-shim-cube-rs"}:
                raise RuntimeError(f"VM process {entry.name} is still present; finish/destroy VMs before changing the base cache")
        except (FileNotFoundError, ProcessLookupError):
            pass


@contextmanager
def _maintenance():
    import fcntl
    if os.geteuid() != 0:
        raise RuntimeError("Run base-cache cleanup with bash scripts/clawbox --sudo")
    # Shared with the native cgroup registry, which requires root-only access.
    REGISTRY.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with REGISTRY.with_suffix(".lock").open("a") as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError("an experiment or cache maintenance holds the cache lease; wait for it to finish") from exc
        _assert_idle()
        yield


@contextmanager
def experiment_lease():
    """Prevent changing an active registry between an arm's VM creations."""
    if os.name != "posix" or not REGISTRY.with_suffix(".lock").exists():
        yield
        return
    import fcntl
    with REGISTRY.with_suffix(".lock").open("r") as stream:
        fcntl.flock(stream, fcntl.LOCK_SH)
        yield


def _mount(plan: BaseCachePlan) -> dict:
    result = subprocess.run(
        ["findmnt", "--json", "--target", plan.warm_root, "-o", "TARGET,FSTYPE,OPTIONS"],
        check=True, capture_output=True, text=True,
    )
    mount = json.loads(result.stdout)["filesystems"][0]
    options = mount["options"].split(",")
    if (mount["fstype"] != "tmpfs" or "noswap" not in options
            or f"mpol=bind:{plan.numa_node}" not in options):
        raise RuntimeError("WARM root must be tmpfs with noswap and mpol=bind:<numa_node>; run experiment host apply first")
    return mount


def _validate_registry(receipt: dict, *, full: bool = False) -> None:
    if receipt.get("schema_version") != 1 or not receipt.get("entries"):
        raise ValueError("invalid base cache registry; inspect the original preparation receipt")
    plan = BaseCachePlan.model_validate(receipt["plan"])
    if identity(Path(plan.vmm_binary)) != receipt["vmm_identity"]:
        raise RuntimeError("VMM binary changed since preparation; inspect the receipt before cleanup")
    _mount(plan)
    seen = set()
    cache_seen = set()
    cache_checksums = {}
    total = 0
    for row in receipt["entries"]:
        source, cache = Path(row["source"]), Path(row["cache"])
        if identity(source) != row["source_identity"] or identity(cache) != row["cache_identity"]:
            raise RuntimeError("base cache identity changed; inspect the receipt before cleanup")
        if cache.stat().st_mode & 0o222:
            raise RuntimeError("cache must remain read-only; inspect the receipt before cleanup")
        if not cache.is_relative_to(Path(plan.warm_root) / ".clawbox-base-cache"):
            raise ValueError("cache file is outside the owned cache directory")
        key = (row["source_identity"]["dev"], row["source_identity"]["ino"])
        if key in seen:
            raise ValueError("duplicate base cache identity")
        seen.add(key)
        cache_key = (row['cache_identity']['dev'], row['cache_identity']['ino'])
        if cache_key in cache_checksums and cache_checksums[cache_key] != row['sha256']:
            raise RuntimeError('shared base cache aliases have inconsistent content identity')
        cache_checksums[cache_key] = row['sha256']
        if cache_key not in cache_seen:
            cache_seen.add(cache_key)
            total += allocated(cache)
        if full and (digest(source, discard_source_cache=True) != row["sha256"] or digest(cache) != row["sha256"]):
            raise RuntimeError("base cache byte verification failed; inspect the receipt before cleanup")
    if total != receipt["allocated_bytes"] or total > plan.capacity_mib * MIB:
        raise RuntimeError("base cache allocation differs from its receipt")


def status(*, full: bool = False) -> dict:
    try:
        enabled = REGISTRY.exists()
    except PermissionError as exc:
        raise RuntimeError('base-cache host checks require root; run bash scripts/clawbox --sudo') from exc
    if not enabled:
        return {"enabled": False}
    receipt = json.loads(REGISTRY.read_text())
    _validate_registry(receipt, full=full)
    return {"enabled": True, **receipt, "registry_sha256": digest(REGISTRY)}


def cleanup(*, apply: bool = False, plan: BaseCachePlan | None = None) -> dict:
    if plan is not None:
        return _cleanup_preparations(plan, apply=apply)
    if not REGISTRY.exists():
        return {"enabled": False, "removed": False}
    receipt = json.loads(REGISTRY.read_text())
    # Cleanup must work after source changes, but may delete only owned cache files.
    root = Path(receipt["plan"]["warm_root"]) / ".clawbox-base-cache"
    unique_rows = {row['cache']: row for row in receipt['entries']}
    paths = [Path(name) for name in unique_rows]
    for path, row in zip(paths, unique_rows.values()):
        if (not path.is_relative_to(root) or ".." in path.parts
                or identity(path) != row["cache_identity"]):
            raise RuntimeError(f"refusing cleanup of changed/unowned cache: {path}")
    if apply:
        with _maintenance():
            if json.loads(REGISTRY.read_text()) != receipt:
                raise RuntimeError("base cache changed during cleanup; retry")
            REGISTRY.unlink()
            for path in paths:
                path.unlink()
            for directory in {path.parent for path in paths}:
                (directory / "receipt.json").unlink(missing_ok=True)
                (directory / "preparation.json").unlink(missing_ok=True)
                directory.rmdir()
    return {"removed": apply, "cache_files": [str(path) for path in paths],
            "allocated_bytes": receipt["allocated_bytes"], "source_files_preserved": True}


def _cleanup_preparations(plan: BaseCachePlan, *, apply: bool) -> dict:
    """Recover interrupted preparation without adopting unverified files."""
    root = Path(plan.warm_root) / ".clawbox-base-cache"
    candidates = []
    for marker in sorted(root.glob("prepared-*/preparation.json")):
        if marker.parent.is_symlink() or marker.is_symlink():
            raise RuntimeError("refusing symlink in cache preparation directory")
        owner = json.loads(marker.read_text())
        if owner != {"kind": "clawbox.base-cache.preparation", "plan": plan.model_dump(mode='json')}:
            continue
        paths = list(marker.parent.iterdir())
        for path in paths:
            if (not path.is_file() or path.is_symlink()
                    or not (path.name in {'preparation.json', 'receipt.json'}
                            or (len(path.name) == 10 and path.name[:6].isdigit() and path.suffix == '.mem'))):
                raise RuntimeError(f"unexpected file in owned preparation; preserve and inspect: {path}")
        candidates.append((marker.parent, paths))
    active = json.loads(REGISTRY.read_text()) if REGISTRY.exists() else None
    if apply:
        with _maintenance():
            if (json.loads(REGISTRY.read_text()) if REGISTRY.exists() else None) != active:
                raise RuntimeError("base cache changed during cleanup; retry")
            if active and active['plan'] == plan.model_dump(mode='json'):
                REGISTRY.unlink()
            elif active and any(Path(row['cache']).parent == directory
                                for directory, _ in candidates for row in active['entries']):
                raise RuntimeError("another active cache references this preparation")
            for directory, paths in candidates:
                for path in paths:
                    path.unlink()
                directory.rmdir()
    return {"removed": apply, "preparations": [str(path) for path, _ in candidates],
            "source_files_preserved": True}


def observe_local_ssd_backing(domain_root: str, template: str, pids) -> dict:
    """Corroborate selected native catalog and actual open local rootfs backing."""
    root = Path(domain_root).resolve()
    catalog = root / 'snapshots' / template / 'metadata/catalog.json'
    metadata = json.loads(catalog.read_text())
    if metadata.get('snapshot_id') != template:
        raise RuntimeError('selected template catalog identity does not match creation')
    opened = []
    for pid in pids:
        try:
            descriptors = list(Path(f'/proc/{pid}/fd').iterdir())
        except (FileNotFoundError, ProcessLookupError):
            continue
        for descriptor in descriptors:
            try:
                target = descriptor.resolve(strict=True)
                if target.is_relative_to(root / 'objects/volumes'):
                    value = descriptor.stat()
                    opened.append({'pid': pid, 'fd': descriptor.name, 'path': str(target),
                                   'dev': value.st_dev, 'ino': value.st_ino})
                    break
            except (FileNotFoundError, ProcessLookupError):
                continue
    return {'local_ssd_template_hit': bool(opened), 'catalog': str(catalog),
            'catalog_identity': identity(catalog), 'open_rootfs_descriptors': opened,
            'observation': 'selected native template catalog present and VM rootfs descriptor opened inside current domain; not a page-cache or physical-I/O hit count'}


def check_experiment(resources) -> dict:
    receipt = status()
    if receipt["enabled"]:
        raise RuntimeError("active base cache is unsupported; preview base-cache cleanup on an idle host")
    return receipt
