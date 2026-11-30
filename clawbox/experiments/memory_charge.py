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
    def __init__(self, resolve):
        self.resolve = resolve

    def __call__(self):
        return read_charge_plan(self.resolve())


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
