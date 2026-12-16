"""B's optional same-socket escape from a saturated home LLC domain."""
from pathlib import Path

from .topology import parse_cpu_list


class SameSocketSpillover:
    def __init__(self, pools, settings, group_builder, *, sysfs=Path('/sys/devices/system/cpu')):
        self.pools = dict(pools)
        self.settings = dict(settings)
        self.group_builder = group_builder
        self.cache = {}
        self.topology = {}
        if len(self.pools) < 2:
            raise ValueError('B spillover requires at least two compute CPU pools')
        seen = set()
        for node, cpus in self.pools.items():
            ids = parse_cpu_list(cpus)
            if not ids or ids & seen:
                raise ValueError('B spillover requires nonempty, disjoint compute CPU pools')
            seen.update(ids)
            sockets, llcs = set(), set()
            for cpu in ids:
                path = sysfs / f'cpu{cpu}'
                sockets.add(int((path/'topology/physical_package_id').read_text()))
                outer = [p for p in (path/'cache').glob('index*')
                         if (p/'level').read_text().strip() == '3']
                if len(outer) != 1:
                    raise ValueError('B spillover requires one reported L3 per CPU')
                llcs.add(int((outer[0]/'id').read_text()))
            if len(sockets) != 1 or len(llcs) != 1:
                raise ValueError('B spillover requires one socket and one L3 per compute pool')
            self.topology[node] = (sockets.pop(), llcs.pop())
        if not any(a[0] == b[0] and a[1] != b[1]
                   for a in self.topology.values() for b in self.topology.values()):
            raise ValueError('B spillover requires distinct LLC domains on the same socket')

    def groups(self, home, vcpus):
        key = home, vcpus
        if key not in self.cache:
            socket, llc = self.topology[home]
            self.cache[key] = {
                group: node for node, cpus in self.pools.items()
                if self.topology[node][0] == socket and self.topology[node][1] != llc
                for group in self.group_builder(cpus, vcpus)
            }
        return self.cache[key]

    def available(self, home, groups, loads, reservations, capacity):
        home_load = loads.get(self.pools[home])
        if home_load is None or home_load < self.settings['home_min_utilization']:
            return ()
        return tuple(group for group, node in groups.items()
                     if loads.get(self.pools[node]) is not None
                     and loads[self.pools[node]] < self.settings['peer_max_utilization']
                     and loads.get(group) is not None
                     and loads[group] < self.settings['group_max_utilization']
                     and reservations.get(group, 0) < capacity)
