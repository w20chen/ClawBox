"""Card links for KV transfers between engines.

Each card has two FIFO link directions, egress and ingress (`egress_free`, `ingress_free` of a cluster.Card: when
each is next free). A peer copy (NIXL READ from P to D) holds the source's egress and the destination's ingress; a CPU
tier store holds the card's egress, a tier load its ingress (src or dst None: the host side, not modelled as a
queue). Cross-node copies also hold shared source-node egress and destination-node ingress. A transfer starts
when all its directions are free and takes lat + bytes / rate. This link model is a
READING (not measured): copy granularity, HBM contention and overlap of several copies are not modelled.
"""
from __future__ import annotations


class NodeLink:
    """Shared node NIC directions, separate from each GPU's copy directions."""

    def __init__(self):
        self.egress_free = self.ingress_free = 0.


def reserve(sim, endpoints: list[tuple[object, str]], nbytes: float, rate: float,
            lat: float, cb, start: float | None = None) -> float:
    """Reserve FIFO directions atomically and publish one completion event."""
    begin = sim.t if start is None else start
    for endpoint, direction in endpoints:
        begin = max(begin, getattr(endpoint, direction))
    done = begin + lat + nbytes/rate
    for endpoint, direction in endpoints:
        setattr(endpoint, direction, done)
    sim.push(done, 'call', cb)
    return done


def node_directions(sim, src_node: int, dst_node: int) -> list[tuple[object, str]]:
    if not hasattr(sim, 'node_links'):
        sim.node_links = {}
    source = sim.node_links.setdefault(src_node, NodeLink())
    destination = sim.node_links.setdefault(dst_node, NodeLink())
    return [(source, 'egress_free'), (destination, 'ingress_free')]


def xfer(sim, src, dst, nbytes: float, rate: float, lat: float, cb, start: float | None = None) -> float:
    """GPU peer/host transfer; cross-node peers also contend on their node NICs."""
    endpoints = []
    if src is not None:
        endpoints.append((src, 'egress_free'))
    if dst is not None:
        endpoints.append((dst, 'ingress_free'))
    if src is not None and dst is not None and sim.cfg.get('links'):
        source, destination = src.engine.e.get('node',0), dst.engine.e.get('node',0)
        key = 'intra_node' if source == destination else 'inter_node'
        link = sim.cfg['links'][key]
        rate, lat = link['bandwidth_bytes_s'], link['latency_s']
        if source != destination:
            endpoints.extend(node_directions(sim,source,destination))
    return reserve(sim,endpoints,nbytes,rate,lat,cb,start)


def mooncake_xfer(sim, card, replica_node: int, nbytes: int, put: bool,
                  rate: float, lat: float, cb) -> float:
    """A GPU and the native-selected host replica; no invented storage device.

    Local access uses the GPU/DRAM path. Remote access holds that copy direction
    plus the source/destination node NICs at the bottleneck rate, adding network
    latency. This is a FIFO prediction model, not a hardware calibration claim.
    """
    node = card.engine.e.get('node',0)
    endpoints = [(card, 'egress_free' if put else 'ingress_free')]
    if replica_node != node:
        network = sim.cfg['links']['inter_node']
        rate = min(rate,network['bandwidth_bytes_s'])
        lat += network['latency_s']
        endpoints.extend(node_directions(sim,node if put else replica_node,replica_node if put else node))
    return reserve(sim,endpoints,nbytes,rate,lat,cb)
