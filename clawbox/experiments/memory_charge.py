"""Fresh VM charge reads that can run outside the policy process's GIL."""
from pathlib import Path


def read_memory_charge(path: Path, local_numa_node: int | None) -> tuple[int, int]:
    """Read one session's charge without failing if cleanup wins the race."""
    try:
        if local_numa_node is None:
            total = int((path / "memory.current").read_text())
            return total, total
        from .numa_borrow import read_numa_lru_observation
        nodes, unknown, total = read_numa_lru_observation(path)
        return total, nodes.get(local_numa_node, 0) + unknown
    except FileNotFoundError:
        # An emptied cgroup may disappear just before its claim is removed.
        # A missing controller file on a still-live cgroup remains an error.
        if not path.exists():
            return 0, 0
        raise


class MemoryChargeSample:
    """Resolve the current VM leaves in the owner; send only read plans out.

    The resolver can follow restore/migration bindings. Its closure and mutable
    policy state never cross the process boundary.
    """
    def __init__(self, resolve, *, runtime=None):
        self.resolve = resolve
        # Optional sibling for a selected local victim. Ordinary admission
        # and batched charge reads still resolve only their original leaves.
        self.runtime = runtime

    def __call__(self):
        return read_charge_plan(self.resolve())

    def reclaim_bytes(self, scope: str, shared_node: int | None) -> dict[str, int] | None:
        """Read only the counters needed to rank a single VM."""
        from .numa_borrow import read_numa_anon_bytes
        (path, node), = self.resolve()
        if node is None:
            return None
        pages = read_numa_anon_bytes(Path(path))
        if not pages and scope == 'local':
            return None
        # LOCAL decisions need one NUMA read. Only a global decision needs
        # the full charge, including memory outside the anonymous LRUs.
        total = (int((Path(path) / 'memory.current').read_text())
                 if scope == 'global' else sum(pages.values()))
        return {'local': pages.get(node, 0), 'global': total,
                'shared_anon': pages.get(shared_node, 0)}


def read_charge_plan(plan):
    total = local = 0
    for path, node in plan:
        charge, resident = read_memory_charge(Path(path), node)
        total += charge
        local += resident
    return total, local


def read_charge_plans(plans):
    """Keep each counter failure attached to its original claim identity."""
    results = []
    for plan in plans:
        try:
            results.append(read_charge_plan(plan))
        except Exception as exc:
            results.append(exc)
    return results
