"""Mooncake Store as the cluster's shared KV pool. vLLM 0.31.0's MooncakeStoreConnector runs on every card,
over Mooncake v0.3.13.post1's master, both as their own code under the simulator's clock.

Switch `mooncake` (SWITCHES; set it to True, or to a dict with keys `master_argv` and `data_path`):
  * every card's CPU tier becomes its Mooncake segment, in embedded mode. Each vLLM worker contributes
    global_segment_size of its host memory, and here that is the tier's size.
  * an aggregated card runs MooncakeStoreConnector in place of the OffloadingConnector. A P or D card runs
    MultiConnector(NixlConnector, MooncakeStoreConnector).
  * every card has kv_role kv_both and vLLM's defaults otherwise: async loads, synchronous lookup, decode KV not
    saved.
  * the pool, the sum of the segments, is shared by every card.
  * hybrid card field pool_write_policy defaults to "write_through". "write_back" uses the local
    WriteBackMooncakeStoreConnector: only GPU cache evictions write, synchronously before the next forward.
    "write_ahead" also cleans the next free-queue candidates asynchronously; missing evictions still wait.
  * `master_argv` are the mooncake_master flags of the deployment. The default is none, which gives the binary's
    defaults.
  * `data_path` "tier" ignores a measured `transfer.mooncake` and moves data at the card's own CPU-tier rates (below):
    an analysis bound, the pool as fast as the node's pinned-host copies. The default is the stack's measurement.

Real code
  * Mooncake's master (shim/, shim.cpp says what is linked and how). This covers allocation of objects in the
    segments, replica and lease state, and eviction (its thread's loop, run every 10 ms of virtual time). The master
    is configured as the mooncake_master binary configures itself from its flags.
  * vLLM 0.31.0's MooncakeStoreConnector, both sides:
    - the scheduler side: lookup at admission, load specs, store jobs and block pinning.
    - the worker (MooncakeStoreWorker), built on each card with the card's KV cache registered as meta tensors (no
      memory; the store ignores addresses). It covers lookup, the send thread's store jobs with their dedup and
      pressure handling, the recv thread's loads, get_transfer_results, load errors and completed saves.
    - each step's calls in the V2 model runner's order (v1/worker/gpu/kv_connector.py pre_forward / post_forward).

Adapter
  * `mooncake.store` (MooncakeDistributedStore below) stands in for the Python binding. Each call makes the RPCs the
    Mooncake client makes on the master; shim.cpp cites client_service.cpp. Data moves on the cluster's links
    (links.xfer): a put on the card's egress, a get on its ingress.
  * the worker's transfer threads run their own run() loops as cooperative threads on the simulator's clock
    (Baton). Exactly one thread runs at a time, which makes a run deterministic. A thread gives the clock back
    while its queue is empty, and while a store call's data moves.
  * the scheduler's lookup calls the card's worker.lookup directly. The real path, LookupKeyClient -> ZMQ ->
    LookupKeyServer on rank 0, calls the same method. The IPC's time is not charged.
  * the CUDA event a store job waits on (wait_for_save) is the batch's GPU end.
  * RPCs take no time, so a load whose keys were all evicted after its lookup finishes at once, reported one
    poll earlier than the worker thread's RPC would let it.
  * KV events. The worker's BlockStored events carry medium 'cpu', and are dropped here. Dynamo d66ae1a drops a KV
    event whose medium it does not know (lib/kv-router/src/zmq_wire/convert.rs:55-64). StorageTier::from_kv_medium
    (protocols.rs:878-886) matches 'CPU', 'CPU_PINNED' and the other names case-sensitively, so the router does not
    see the pool. TO CHECK on the real stack: the frontend logs "Dropping KV event with unknown medium".

Constants (the data path)
  * A single-node run uses the stack's measured `transfer.mooncake` section when available (unless data_path
    is "tier"): put_rate, put_lat_s, get_rate and get_lat_s, in bytes/s and s. This retains the original timing.
  * Otherwise the GPU/DRAM copy uses the card's CPU-tier store/load rates and latencies. On multiple nodes,
    native-selected foreign replicas additionally use links.inter_node and shared node NIC directions;
    same-node sibling segments incur no network cost. See links.mooncake_xfer for the FIFO/bottleneck rule.
  * Multi-node timing is uncalibrated (kv_pool.calibrated=false), even if a single-node pool measurement exists.
    Topology validity records the inter-node profile as assumed. RPC time remains uncharged.

"""
from __future__ import annotations

import ctypes
import json
import os
import sys
import tempfile
import threading
import types
from collections import Counter
from pathlib import Path
from typing import Callable

from serving_sim.engine import links
from serving_sim.native import lib as _native

SWITCHES = {
    "mooncake": "Mooncake Store as the cluster's KV pool (mooncake_store/): True, or a dict with master_argv (the "
                "deployment's mooncake_master flags); every card's CPU tier becomes its segment; real cards on "
                "vLLM 0.31.0 only",
}

SHIM = Path(__file__).resolve().parent / "mooncake_shim" / "lib" / "libmooncake_sim.so"
KEYLEN = 160                                   # the master's keys: vLLM's key strings, space-padded
EVICTION_PERIOD_S = 0.010                      # kEvictionThreadSleepMs (master_service.h:2129)
SERIES_PERIOD_S = 300.0                        # pool_series.npz: one row at the first eviction tick of each period
NODE_HOST_ID = "sim-node-0"                    # legacy single-node identity


def connector_part() -> dict:
    """The card's MooncakeStoreConnector (kv_transfer_config, or a MultiConnector part): vLLM's defaults."""
    return dict(kv_connector="MooncakeStoreConnector", kv_role="kv_both")


def check(cfg: dict) -> None:
    """Refuse a run the integration does not cover."""
    layout = cfg.get("layout") or []
    if not layout or any(e.get("engine_version", cfg.get("engine_version")) != "0.31.0" for e in layout):
        raise ValueError("mooncake runs on a layout of real vLLM 0.31.0 cards")
    if any(not (e["tier_blocks"] or e.get("cpu_tier_bytes")) for e in layout):
        raise ValueError("mooncake: every card's CPU tier is its segment, so every card needs a CPU tier")
    m = cfg.get("mooncake", True)
    if not (m is True or (isinstance(m, dict) and set(m) <= {"master_argv", "data_path"}
                          and m.get("data_path", "tier") == "tier")):
        raise ValueError(f"mooncake must be True or a dict with master_argv and data_path 'tier', got {m!r}")
    # HA, snapshots and the oplog run their own threads, which shim.cpp does not stop or drive
    bad = [a for a in (m.get("master_argv", []) if isinstance(m, dict) else [])
           if any(w in a for w in ("enable_ha", "snapshot", "oplog"))]
    if bad:
        raise ValueError(f"mooncake master_argv {bad}: HA, snapshot and oplog are not simulated")


# -- the master ---------------------------------------------------------------------------------------------------
_lib = None


def _shim():
    global _lib
    if _lib is None:
        if not SHIM.exists():
            raise FileNotFoundError(f"{SHIM}: build it with bash serving_sim/engine/kv_pool/mooncake_shim/build.sh")
        lib = ctypes.CDLL(str(SHIM))
        P, I, U64, CP = ctypes.c_void_p, ctypes.c_int, ctypes.c_uint64, ctypes.c_char_p
        lib.mc_create.restype = P
        lib.mc_create.argtypes = [I, ctypes.POINTER(CP), ctypes.c_uint32]
        lib.mc_destroy.argtypes = [P]
        lib.mc_set_time.argtypes = [ctypes.c_int64]
        lib.mc_mount.argtypes = [P, CP, CP, U64, CP]
        lib.mc_mount.restype = I
        lib.mc_tick.argtypes = [P]
        lib.mc_exist.argtypes = [P, CP, I, I, P]
        lib.mc_put_start.argtypes = [P, I, CP, I, I, U64, CP, P, P]
        lib.mc_put_end.argtypes = [P, I, CP, I, I, I, P]
        lib.mc_get.argtypes = [P, CP, I, I, P]
        lib.mc_usage.argtypes = [P, ctypes.POINTER(ctypes.c_double), ctypes.POINTER(ctypes.c_uint64)]
        lib.mc_counters.argtypes = [P, ctypes.POINTER(U64)]
        lib.mc_error_code.argtypes = [CP]
        lib.mc_error_code.restype = I
        _lib = lib
    return _lib


def _keys(keys: list[str]) -> bytes:
    return _native.mooncake_keys(keys, KEYLEN)


class Master:
    """The shim's master on the simulator's clock: every call first sets the virtual time to sim.t."""

    def __init__(self, sim, argv: list[str], seed: int):
        self.sim, self.lib = sim, _shim()
        arr = (ctypes.c_char_p * len(argv))(*[a.encode() for a in argv])
        self.h = self.lib.mc_create(len(argv), arr, seed)
        self.not_found = self.lib.mc_error_code(b"OBJECT_NOT_FOUND")

    def _now(self) -> None:
        self.lib.mc_set_time(int(round(self.sim.t * 1e9)))

    def mount(self, endpoint: str, size: int, protocol: str, host_id: str = NODE_HOST_ID) -> int:
        self._now()
        card = self.lib.mc_mount(self.h, endpoint.encode(), host_id.encode(), size, protocol.encode())
        if card < 0:
            raise RuntimeError(f"MountSegment {endpoint}: Mooncake error {card}")
        return card

    def tick(self) -> None:
        self._now()
        self.lib.mc_tick(self.h)

    def _call(self, fn: Callable[..., object], *args: object, n: int, outs: int = 1) -> list[list[int]]:
        bufs = _native.Int32Buffers(n, outs)
        self._now()
        fn(self.h, *args, *bufs.addresses)
        return bufs.rows()

    def exist(self, keys: list[str]) -> list[int]:
        return self._call(self.lib.mc_exist, _keys(keys), len(keys), KEYLEN, n=len(keys))[0]

    def exist_packed(self, keys) -> object:
        """BatchExistKey of the worker lookup's packed keys (lookup_loops); the statuses stay in native buffers."""
        bufs = _native.Int32Buffers(len(keys), 1)
        self._now()
        self.lib.mc_exist(self.h, keys.packed, len(keys), KEYLEN, *bufs.addresses)
        return bufs

    def put_start(self, card: int, keys: list[str], size: int,
                  groups: list[str] | None = None) -> tuple[list[int], list[int]]:
        code, dest = self._call(self.lib.mc_put_start, card, _keys(keys), len(keys), KEYLEN, size,
                                None if groups is None else _keys(groups), n=len(keys), outs=2)
        return code, dest

    def put_end(self, card: int, keys: list[str], revoke: bool = False) -> list[int]:
        return self._call(self.lib.mc_put_end, card, _keys(keys), len(keys), KEYLEN, int(revoke), n=len(keys))[0]

    def get(self, keys: list[str]) -> list[int]:
        return self._call(self.lib.mc_get, _keys(keys), len(keys), KEYLEN, n=len(keys))[0]

    def usage(self) -> tuple[float, int]:
        r, n = ctypes.c_double(), ctypes.c_uint64()
        self._now()
        self.lib.mc_usage(self.h, ctypes.byref(r), ctypes.byref(n))
        return r.value, n.value

    def counters(self) -> dict[str, int]:
        """The master's memory use, object count and memory evictions since it was made (shim.cpp mc_counters)."""
        out = (ctypes.c_uint64 * 5)()
        self._now()
        self.lib.mc_counters(self.h, out)
        return dict(zip(("used_bytes", "capacity_bytes", "objects", "evicted_objects", "evicted_bytes"), out))


# -- cooperative threads ------------------------------------------------------------------------------------------
class Baton:
    """The simulator thread and the worker's transfer threads take turns: `run(th)` (simulator) lets `th` run until
    it gives the baton back by `park()` (the thread: its queue is empty, or a store call waits for its data)."""

    def __init__(self, pool):
        self.pool = pool
        self.cv = threading.Condition()
        self.owner = None                         # None: the simulator thread

    def run(self, th) -> None:
        with self.cv:
            self.owner = th
            self.cv.notify_all()
            self.cv.wait_for(lambda: self.owner is None)
        if self.pool.errors:
            raise RuntimeError("mooncake_store adapter error in a worker thread") from self.pool.errors[0]

    def park(self) -> None:
        th = threading.current_thread()
        with self.cv:
            self.owner = None
            self.cv.notify_all()
            self.cv.wait_for(lambda: self.owner is th)


class SimQueue:
    """A transfer thread's request queue (queue.Queue's methods the worker uses): `get` parks the thread while it
    is empty; `put` (the simulator thread) wakes the first parked thread, which runs at once."""

    def __init__(self, baton: Baton):
        import queue
        self.baton = baton
        self.q = queue.Queue()
        self.parked: list = []

    def put(self, item) -> None:
        self.q.put(item)
        if self.parked and threading.current_thread() is not self.parked[0]:
            self.baton.run(self.parked[0])

    def get(self, block: bool = True, timeout=None):
        import queue
        while True:
            try:
                return self.q.get_nowait()
            except queue.Empty:
                th = threading.current_thread()
                self.parked.append(th)
                self.baton.park()
                self.parked.remove(th)

    def task_done(self) -> None:
        self.q.task_done()

    def join(self) -> None:
        self.q.join()

    def empty(self) -> bool:
        return self.q.empty()


class SimEvent:
    """wait_for_save's torch.cuda.Event: recorded at the batch's launch, done at its GPU end."""
    gpu_end = 0.0                                 # the stand-in sets it before it calls wait_for_save

    def __init__(self, *a, **k):
        self.t = None

    def record(self, *a) -> None:
        self.t = SimEvent.gpu_end

    def synchronize(self) -> None:
        pool = Pool.current
        if self.t is not None and pool.sim.t < self.t:
            pool.wait_until(self.t)


# -- the pool -------------------------------------------------------------------------------------------------------
class Pool:
    """The run's Mooncake: its master, the cooperative clock of the cards' worker threads, the data-path constants,
    the counters (stats)."""
    current: "Pool | None" = None                 # the run being built (MooncakeDistributedStore binds to it)

    def __init__(self, sim, cfg: dict):
        from serving_sim.engine.config import run_stack
        m = cfg.get("mooncake", True)
        argv = list(m.get("master_argv", [])) if isinstance(m, dict) else []
        self.sim = sim
        self.master = Master(sim, argv, 0 if cfg.get("noise_seed") is None else int(cfg["noise_seed"]))
        self.baton = Baton(self)
        self.errors: list = []
        self.st: Counter = Counter()
        tier = isinstance(m, dict) and m.get("data_path") == "tier"
        measured = None if tier else run_stack(cfg).transfer.get("mooncake")
        self.multinode = len({entry.get("node", 0) for entry in cfg["layout"]}) > 1
        self.calibrated = measured is not None and not self.multinode
        self.consts = measured                     # None: the CPU tier's, per card (MooncakeStore below)
        self.card_ix: dict = {}                    # engine id -> card index in the master
        self.segment_bytes: dict[int, int] = {}
        self.cards: dict = {}                      # card index -> cluster.Card
        self.cleaners: dict = {}                   # write-ahead per-card counters, if selected
        self.building = None                       # the card whose worker is being built
        self.series: list[tuple] = []              # pool_series rows (_sample)
        self.next_sample = 0.0
        Pool.current = self
        sim.push(0.0, "timer", self._tick)

    def _tick(self) -> None:
        self.master.tick()
        if self.sim.t >= self.next_sample:
            self.series.append(self._sample())
            self.next_sample += SERIES_PERIOD_S
        self.sim.push(self.sim.t + EVICTION_PERIOD_S, "timer", self._tick)

    def _sample(self) -> tuple:
        """One pool_series row: reads the master's counters and this adapter's byte counters, changes nothing."""
        c = self.master.counters()
        ratio = c["used_bytes"] / c["capacity_bytes"] if c["capacity_bytes"] else 0.0
        return (self.sim.t, c["used_bytes"], ratio, c["objects"], c["evicted_objects"], c["evicted_bytes"],
                self.st["put_bytes"], self.st["get_bytes"])

    def frames(self) -> dict:
        """pool_series: every SERIES_PERIOD_S of virtual time and at the end of the run, the pool's used bytes and
        ratio, its object count, and cumulative memory evictions (objects, bytes) and completed put / get bytes."""
        from serving_sim.core.tables import from_rows
        rows = self.series + [self._sample()]
        return dict(pool_series=from_rows(rows, ["t_s", "used_bytes", "used_ratio", "objects", "evicted_objects",
                                                 "evicted_bytes", "put_bytes", "get_bytes"]))

    def wait_until(self, t: float) -> None:
        """A transfer thread waits until sim time t (its data moves): the simulator resumes it then."""
        th = threading.current_thread()
        self.sim.push(t, "call", lambda: self.baton.run(th))
        self.baton.park()

    def transfer(self, card, nbytes: int, put: bool, consts: dict,
                 locations: list[tuple[int, int]] | None = None) -> None:
        """Copy all native-selected replicas, then resume the worker and poll once."""
        if not nbytes:
            return
        done = []
        rate, lat = (consts['put_rate'],consts['put_lat_s']) if put else (consts['get_rate'],consts['get_lat_s'])
        th = threading.current_thread()
        groups: dict[int, int] = {}
        if self.multinode:
            for segment, size in locations or []:
                node = self.cards[segment].engine.e.get('node',0)
                groups[node] = groups.get(node,0)+size
            if sum(groups.values()) != nbytes:
                raise ValueError('replica locations must account for every transferred byte')
        pending = len(groups) if self.multinode else 1
        def cb():
            nonlocal pending
            pending -= 1
            if pending:
                return
            done.append(True)
            self.baton.run(th)  # Worker records its completion before handing the baton back.
            card.engine.completed()
        if not self.multinode:
            links.xfer(self.sim,card if put else None,None if put else card,nbytes,rate,lat,cb)
        else:
            for node,size in groups.items():
                remote = node != card.engine.e.get('node',0)
                self.st[('put_' if put else 'get_')+('remote_bytes' if remote else 'local_bytes')] += size
                links.mooncake_xfer(self.sim,card,node,size,put,rate,lat,cb)
        self.baton.park()
        assert done

    def stats(self) -> dict:
        used, objects = self.master.usage()
        c = self.master.counters()
        result = dict(calibrated=self.calibrated, used_ratio_end=used, objects_end=objects,
                      evicted_objects=c["evicted_objects"], evicted_bytes=c["evicted_bytes"], **self.st)
        if self.multinode:
            nodes = {}
            for segment, owner in self.cards.items():
                node = str(owner.engine.e.get('node',0))
                row = nodes.setdefault(node, dict(capacity_bytes=0, instances=[]))
                row['capacity_bytes'] += self.segment_bytes[segment]
                row['instances'].append(owner.engine_id)
            result['nodes'] = nodes
        if self.cleaners:
            result['write_ahead'] = {str(i): c.stats() for i, c in sorted(self.cleaners.items())}
        return result


# -- mooncake.store: the Python binding the worker imports ----------------------------------------------------------
class ReplicateConfig:
    """mooncake.store.ReplicateConfig as the worker builds it; the worker sets group_ids only with the connector's
    enable_group_semantics (vLLM's default False)."""

    def __init__(self):
        self.replica_num = 1
        self.preferred_segment = ""
        self.group_ids = None


class MooncakeDistributedStore:
    """One card's store client (the binding's MooncakeDistributedStore, mooncake-integration/store/store_py.cpp):
    the calls MooncakeStoreWorker makes, each as the RealClient makes it (shim.cpp for the RPCs)."""

    def __init__(self):
        self.pool = Pool.current
        self.card = self.pool.building
        self.ix = None

    def _guard(fn):
        def wrapped(self, *a, **k):
            try:
                return fn(self, *a, **k)
            except BaseException as e:            # the worker's thread loop logs and swallows Exception
                self.pool.errors.append(e)
                raise
        return wrapped

    @_guard
    def setup(self, local_hostname, metadata_server, global_segment_size, local_buffer_size, protocol, device_name,
              master_server_address, **kw) -> int:
        # RealClient::setup_internal -> Client::MountSegment of global_segment_size (embedded mode). Each card's
        # transfer engine has its own port: the segment is named by host and card.
        self.ix = self.pool.master.mount(f"{local_hostname}:{self.card.engine_id}", int(global_segment_size),
                                         protocol, f"sim-node-{self.card.engine.e.get('node',0)}")
        self.pool.segment_bytes[self.ix] = int(global_segment_size)
        self.pool.card_ix[self.card.engine_id] = self.ix
        self.pool.cards[self.ix] = self.card
        return 0

    def register_buffer(self, ptr, size) -> int:
        return 0

    def close(self) -> int:
        return 0

    @_guard
    def batch_is_exist(self, keys: list[str]) -> list[int]:
        self.pool.st["exist_rpcs"] += 1
        self.pool.st["exist_keys"] += len(keys)
        if isinstance(keys, _native.LookupKeys):
            return self.pool.master.exist_packed(keys)
        return self.pool.master.exist(keys)

    @_guard
    def batch_put_from_multi_buffers(self, keys, addrs, sizes, config=None) -> list[int]:
        """Client::BatchPut (client_service.cpp:3239-3276): BatchPutStart, the transfers to the allocated replicas,
        BatchPutEnd. A key that exists already is a success with nothing to write (:3078-3081)."""
        pool = self.pool
        size = {sum(s) for s in sizes}
        if len(size) != 1:
            raise ValueError(f"objects of unequal sizes {sorted(size)}")
        size = size.pop()
        code, dest = pool.master.put_start(self.ix, keys, size, config.group_ids if config else None)
        alloc = [k for k, c in zip(keys, code) if c == 0]
        pool.st["put_keys"] += len(keys)
        for k in alloc:                                  # vLLM's key ends in @group:<kv cache group>@<chunk hash>
            pool.st["put_allocated_group" + k.rsplit("@group:", 1)[1].split("@", 1)[0]] += 1
        pool.st["put_allocated"] += len(alloc)
        pool.st["put_existing"] += sum(1 for c in code if c == 1)
        pool.st["put_failed"] += sum(1 for c in code if c < 0)
        pool.transfer(self.card, len(alloc) * size, True, self.card.mooncake_consts,
                      [(where,size) for where,status in zip(dest,code) if status == 0])
        end = dict(zip(alloc, pool.master.put_end(self.ix, alloc))) if alloc else {}
        pool.st["put_bytes"] += len(alloc) * size
        receipt = getattr(threading.current_thread(), '_mooncake_copied_keys', None)
        if receipt is not None:
            receipt.update(alloc)                  # actual allocations, excluding late dedup successes
        return [c if c < 0 else (0 if c == 1 else end[k]) for k, c in zip(keys, code)]

    @_guard
    def batch_get_into_multi_buffers(self, keys, addrs, sizes) -> list[int]:
        """Client::BatchGet (client_service.cpp:1606-1700): BatchQuery (BatchGetReplicaList: the replicas, a read
        lease), then the transfers of the keys found; per key the bytes read or the error."""
        pool = self.pool
        where = pool.master.get(keys)
        nbytes = [sum(s) for s in sizes]
        found = sum(b for b, w in zip(nbytes, where) if w >= 0)
        pool.st["get_keys"] += len(keys)
        pool.st["get_missing"] += sum(1 for w in where if w < 0)
        pool.transfer(self.card, found, False, self.card.mooncake_consts,
                      [(segment, size) for segment, size in zip(where, nbytes) if segment >= 0])
        pool.st["get_bytes"] += found
        return [b if w >= 0 else w for b, w in zip(nbytes, where)]

    def batch_get_replica_desc(self, keys):
        raise NotImplementedError("VLLM_MOONCAKE_STORE_TIER_LOG (load tier logging) is not supported")

    def remove_all(self, force: bool = False):
        raise NotImplementedError("prefix-cache reset")


def _install_binding() -> None:
    """mooncake.store for the worker's import (worker.py MooncakeStoreWorker.__init__)."""
    if "mooncake.store" in sys.modules and sys.modules["mooncake.store"].__dict__.get("_sim"):
        return
    pkg, mod = types.ModuleType("mooncake"), types.ModuleType("mooncake.store")
    mod.MooncakeDistributedStore, mod.ReplicateConfig, mod._sim = MooncakeDistributedStore, ReplicateConfig, True
    pkg.store = mod
    sys.modules["mooncake"], sys.modules["mooncake.store"] = pkg, mod


_parallel_ready = False


def _parallel_state(vc) -> None:
    """The worker reads its TP / PP / PCP / DCP ranks: one single-process group in this process (TP 1, rank 0)."""
    global _parallel_ready
    if _parallel_ready:
        return
    from vllm.config import set_current_vllm_config
    from vllm.distributed import parallel_state as ps
    # A file rendezvous needs no TCP port: a probed free port could be taken by another simulator process
    # starting at the same time. torch's FileStore removes the (empty) file when the process ends.
    fd, path = tempfile.mkstemp(prefix="serving-sim-rendezvous-")
    os.close(fd)
    with set_current_vllm_config(vc):
        ps.init_distributed_environment(world_size=1, rank=0, distributed_init_method=f"file://{path}",
                                        local_rank=0, backend="gloo")
        ps.initialize_model_parallel(1, 1)
    _parallel_ready = True


class _Lookup:
    """The scheduler side's LookupKeyClient: the card's worker.lookup, which LookupKeyServer runs for it."""

    def __init__(self, worker):
        self.worker = worker

    def lookup(self, req_id, num_tokens, block_hashes, non_block=False):
        return self.worker.lookup(num_tokens, block_hashes)

    def discard(self, req_id) -> None:
        pass

    def reset(self) -> bool:
        raise NotImplementedError("prefix-cache reset")


# -- the card's worker side (a connector part, connectors.py) -----------------------------------------------------
class MooncakeStore:
    """vLLM 0.31.0's MooncakeStoreWorker on the card, called as the V2 model runner calls it at each launch
    (v1/worker/gpu/kv_connector.py): start_load_kv after the forward is launched (async loads), wait_for_save
    (its store jobs wait for the batch's GPU end), then the poll (`report`)."""

    def __init__(self, card, sm: dict, v):
        import torch
        from vllm.config import set_current_vllm_config
        from vllm.distributed.kv_transfer.kv_connector.v1.base import KVConnectorRole
        from vllm.distributed.kv_transfer.kv_connector.v1.mooncake.store import worker as W
        from vllm.distributed.kv_transfer.kv_connector.v1.mooncake.store.connector import MooncakeStoreConnector
        from vllm.v1.kv_cache_interface import compute_layer_kv_cache_shape_bytes
        from serving_sim.engine.kv_pool.lookup_loops import install_lookup
        install_lookup()
        pool = Pool.current
        self.card, self.pool, self.e = card, pool, card.engine
        card.mooncake_consts = (pool.consts if not pool.multinode else None) or dict(put_rate=sm["tier_store_rate"], put_lat_s=sm["tier_store_lat_s"],
                                                   get_rate=sm["tier_load_rate"], get_lat_s=sm["tier_load_lat_s"])
        _install_binding()
        sched = v.sched
        vc = sched.vllm_config
        kcc = sched.kv_cache_manager.kv_cache_config
        _parallel_state(vc)
        W.LookupKeyServer = lambda *a, **k: None   # the IPC channel: the scheduler side calls lookup directly
        W.KVTransferThread.start = _start_cooperative
        W.torch.cuda.Event = SimEvent
        ecfg = self.e.e
        connector_cls = MooncakeStoreConnector
        self.write_back = ecfg.get("pool_write_policy", "write_through") in ("write_back", "write_ahead")
        self.cleaner = None
        if self.write_back:
            from serving_sim.engine.kv_pool.writeback import WriteBackMooncakeStoreConnector
            connector_cls = WriteBackMooncakeStoreConnector
        hybrid = ecfg.get("cache_layout") == "hybrid"
        seg = ecfg["cpu_tier_bytes"] if hybrid else ecfg["tier_blocks"] * ecfg["block"] * ecfg["kv_bytes_per_token"]
        # The per-owner return cache is a partition of this same host budget.
        reserve = self.e.sim.cfg.get("collaboration", {}).get("return_cache")
        if reserve:
            seg -= reserve["budget_mib"] << 20
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            # the deployment's MOONCAKE_CONFIG_PATH file (vLLM distributed/mooncake_store.py), embedded mode
            json.dump(dict(metadata_server="P2PHANDSHAKE", master_server_address="sim-master:50051", protocol="rdma",
                           device_name="", global_segment_size=seg), f)
        os.environ["MOONCAKE_CONFIG_PATH"] = f.name
        pool.building = card
        try:
            with set_current_vllm_config(vc):
                self.conn = connector_cls(vc, KVConnectorRole.WORKER, kcc)
                self.w = self.conn.connector_worker
                self.w.recv_request_queue = SimQueue(pool.baton)
                if hybrid:                          # the V2 runner's own views of every group, on no memory
                    self.conn.register_kv_caches(_hybrid_meta_caches(vc, kcc))
                else:
                    spec = kcc.kv_cache_groups[0].kv_cache_spec
                    nb = vc.cache_config.num_gpu_blocks
                    layers = kcc.kv_cache_groups[0].layer_names
                    per = nb * spec.page_size_bytes
                    base = torch.empty(per * len(layers), dtype=torch.uint8, device="meta")
                    shape = compute_layer_kv_cache_shape_bytes(spec, nb)
                    self.conn.register_kv_caches({n: base[i * per:(i + 1) * per].view(shape)
                                                  for i, n in enumerate(layers)})
        finally:
            pool.building = None
            os.unlink(f.name)
        c = sched.connector
        part = next(p for p in getattr(c, "_connectors", [c]) if isinstance(p, MooncakeStoreConnector))
        part.connector_scheduler.client = _Lookup(self.w)
        if self.write_back:
            self.eviction_queue = SimQueue(pool.baton)

            def run_evictions():
                while True:
                    meta, done, kind = self.eviction_queue.get()
                    try:
                        # This card's previous forward has finished. SimEvent's
                        # shared timestamp may otherwise refer to a different card.
                        SimEvent.gpu_end = pool.sim.t
                        copied = set()
                        threading.current_thread()._mooncake_copied_keys = copied
                        # The worker returns the known storage failures; the
                        # public vLLM preemption hook retains its None contract.
                        failed = self.w.handle_evictions(meta)
                        copied.difference_update(failed)
                        if self.cleaner is not None:
                            self.cleaner.record_failures(kind, failed)
                        del threading.current_thread()._mooncake_copied_keys
                    except BaseException as error:
                        pool.errors.append(error)
                        pool.baton.park()
                        return
                    # Resume the engine on the simulator thread, after giving back the baton.
                    pool.sim.push(pool.sim.t, "call",
                                  lambda done=done, copied=copied, failed=failed: done(copied, failed))

            th = threading.Thread(target=run_evictions, daemon=True)
            threading.Thread.start(th)
            pool.baton.run(th)
        if ecfg.get('pool_write_policy') == 'write_ahead':
            from serving_sim.engine.kv_pool.writeahead import WriteAhead
            from vllm.v1.kv_cache_interface import MambaSpec
            managers = sched.kv_cache_manager.coordinator.single_type_managers
            gdn = [m for m in managers if isinstance(m.kv_cache_spec, MambaSpec)]
            self.cleaner = WriteAhead(self, part.connector_scheduler, part.connector_scheduler._block_size, gdn)
            pool.cleaners[self.e.idx] = self.cleaner

    def handle_preemptions(self, meta, t: float) -> set:
        if self.cleaner is not None:
            wait = set()
            job = object()
            missing = self.cleaner.fallback(meta.evictions, max(t, self.e.gpu_free),
                                            lambda copied: self.e.copy_done(job))
            if missing:
                wait.add(job)
            self.cleaner.after_schedule(meta.scheduled_tokens)
            return wait
        if self.write_back and meta.evictions:
            job = object()
            # The previous forward must finish producing the evicted bytes first.
            self.pool.sim.push(max(t, self.e.gpu_free), "call",
                               lambda: self.eviction_queue.put((meta, lambda copied, failed: self.e.copy_done(job), 'fallback')))
            return {job}
        return set()

    def flush_cached(self, evictions: list, done: Callable[[], None]) -> None:
        """Copy cached objects without stalling this card's forwards; pins prevent reuse."""
        scheduler = next(c for c in getattr(self.e.v.sched.connector, '_connectors', [self.e.v.sched.connector])
                         if isinstance(c, type(self.conn))).connector_scheduler
        gpu = scheduler._gpu_block_pool
        blocks = [gpu.blocks[b] for b in sorted({entry.block_id for entry in evictions})]
        (self.cleaner.pin if self.cleaner is not None else gpu.touch)(blocks)

        def finished(copied, failed):
            gpu.free_blocks(reversed(blocks))
            self.e.completed()
            done()

        self.enqueue_write(evictions, finished, max(self.pool.sim.t, self.e.gpu_free))

    def enqueue_write(self, evictions: list, done: Callable[[set[str], dict[str, int]], None], ready: float,
                      kind: str = 'flush') -> None:
        """Callback receives actual DMA keys and known failed key/byte results."""
        from serving_sim.engine.kv_pool.writeback import WriteBackMetadata
        from vllm.distributed.kv_transfer.kv_connector.v1.mooncake.store.data import MooncakeStoreConnectorMetadata
        if kind not in ('cleaning', 'fallback', 'flush'):
            raise ValueError(f'unknown pool-write kind {kind!r}')
        meta = WriteBackMetadata(MooncakeStoreConnectorMetadata(set(), set()), evictions)
        self.pool.sim.push(ready, 'call', lambda: self.eviction_queue.put((meta, done, kind)))

    def start_load_kv(self, meta, t: float) -> float:
        resident = getattr(self.pool, 'resident', None)
        if resident is not None:
            resident.observe_loads(self, meta)
        self.conn.bind_connector_metadata(meta)
        self.conn.start_load_kv(None)
        return t

    def forward_end(self, meta, t: float, noise: float) -> float:
        return 0.0

    def after_forward(self, meta, t_end: float) -> None:
        SimEvent.gpu_end = t_end
        self.conn.bind_connector_metadata(meta)
        self.conn.wait_for_save()
        self.conn.clear_connector_metadata()        # the step's end (post_forward's last call)

    def report(self, out, meta) -> dict:
        """post_forward's poll (kv_connector.py:111-128), at the launch."""
        self.conn.bind_connector_metadata(meta)
        r = self.conn.get_transfer_results(set(out.finished_req_ids))
        self.conn.get_kv_connector_kv_cache_events()   # dropped: the router does not see them (module docstring)
        self.conn.get_kv_connector_stats()             # drained each step as the runner does (wall-clock timings)
        res = dict(finished_recving=r.finished_recving, finished_sending=r.finished_sending,
                   failed_recving=r.failed_recving, invalid_block_ids=self.conn.get_block_ids_with_load_errors(),
                   worker_meta=self.conn.build_connector_worker_meta())
        self.pool.st["loads_finished"] += len(r.finished_recving or ())
        self.pool.st["loads_failed"] += len(r.failed_recving or ())
        return res


def _hybrid_meta_caches(vc, kcc) -> dict:
    """allocate_kv_cache as the V2 model runner calls it (worker/gpu/attn_utils.init_kv_cache), on the meta device:
    the shared backing allocation and every group's per-layer views, with the kernel block sizes the runner's
    backends select (FlashInfer for full attention, the Mamba page for GDN)."""
    import torch
    from vllm.v1.attention.backends.flashinfer import FlashInferBackend
    from vllm.v1.kv_cache_interface import MambaSpec
    from vllm.v1.worker.utils import allocate_kv_cache, select_common_block_size
    kernel = [g.kv_cache_spec.block_size if isinstance(g.kv_cache_spec, MambaSpec)
              else select_common_block_size(g.kv_cache_spec.block_size, [FlashInferBackend])
              for g in kcc.kv_cache_groups]
    return allocate_kv_cache(kcc, torch.device("meta"), vc.cache_config.get_resolved_kv_cache_layout(), kernel)


def _start_cooperative(self) -> None:
    """threading.Thread.start for the worker's transfer threads: the thread starts under the baton and runs until
    its run() loop parks on its empty queue."""
    pool = Pool.current
    if not isinstance(self.request_queue, SimQueue):
        self.request_queue = SimQueue(pool.baton)
    threading.Thread.start(self)
    pool.baton.run(self)


def install(sim, cfg: dict) -> Pool:
    """The run's pool, before its cards are built; registers the worker part (connectors.STANDINS)."""
    from serving_sim.engine.connectors import STANDINS
    check(cfg)
    STANDINS["MooncakeStoreConnector"] = MooncakeStore
    STANDINS["WriteBackMooncakeStoreConnector"] = MooncakeStore
    sim.kv_pool = Pool(sim, cfg)
    return sim.kv_pool
