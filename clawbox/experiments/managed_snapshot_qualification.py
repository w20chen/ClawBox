"""Real-VM qualification of the single managed snapshot backend."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shlex
import time
import uuid

from clawbox.cube.client import CubeSandboxClient, OwnedSandboxJournal, Ownership
from clawbox.cube.lifecycle import CubeSandboxLifecycle
from clawbox.cube.managed_snapshot import SnapshotStore
from .snapshot_pool import WarmSnapshotPool


def probe(spec, artifact_root, node=None):
    from .qualification import _native_probe_domain, _native_probe_options
    from .congestion import locate_cgroup
    artifact_root.mkdir(parents=True, exist_ok=False)
    probe_id = 'managed-snapshot-'+uuid.uuid4().hex[:12]
    client = CubeSandboxClient(journal=OwnedSandboxJournal(artifact_root/'owned-sandboxes.jsonl'))
    from .base_cache import qualification_warm_bytes
    pool = WarmSnapshotPool(spec.resources.warm_memory_capacity_mib*1024**2,
        external_warm_bytes=qualification_warm_bytes(spec.resources))
    events, proofs = [], []
    def emit(event):
        events.append(event)
        with (artifact_root/'store-events.jsonl').open('a') as stream:
            stream.write(json.dumps(event)+'\n')
    store = SnapshotStore.for_experiment(spec.resources, artifact_root, probe_id, pool=pool, emit=emit)
    domain = _native_probe_domain(spec, node)
    failure = None
    try:
        for template in {spec.sandbox.template, spec.runtime.template}:
            store.register_template(spec.resources.cubelet_storage_root, template)
        store.start()
        for role, sandbox in (('tool', spec.sandbox), ('runtime', spec.runtime)):
            vm = CubeSandboxLifecycle(client, template=sandbox.template, node_name=spec.resources.target_node,
                ownership=Ownership(probe_id, 'qualification', probe_id, spec.experiment_id, role, 'unified'),
                role=role, cold_snapshot_root=spec.resources.cold_snapshot_root,
                snapshot_pool=pool, managed_snapshot_store=store,
                snapshot_home_node=spec.resources.local_numa_node,
                snapshot_hot_prefetch_bytes=spec.resources.managed_snapshot.hot_prefetch_mib*1024**2,
                **_native_probe_options(domain, role))
            vm.start()
            cgroup = locate_cgroup(vm.sandbox_id, Path(spec.resources.local_memory_cgroup))
            mappings = []
            for pid in (cgroup/'cgroup.procs').read_text().split():
                maps = Path(f'/proc/{pid}/maps').read_text()
                if str(store.shared) in maps:
                    mappings.append(dict(pid=int(pid), executable=str(Path(f'/proc/{pid}/exe').resolve()),
                        executable_sha256=hashlib.sha256(Path(f'/proc/{pid}/exe').read_bytes()).hexdigest()))
            if not mappings:
                raise RuntimeError('VMM is not mapping the managed store; install the versioned Cubelet Shim, then qualify again')
            code = """import hashlib,os,signal,time,pathlib
data=bytearray(os.urandom(8*1024*1024))
p=pathlib.Path('/tmp/clawbox-managed-witness')
signal.signal(signal.SIGUSR1,lambda *_:p.write_text(hashlib.sha256(data).hexdigest()))
signal.signal(signal.SIGUSR2,lambda *_:(data.__setitem__(slice(0,4096),b'Z'*4096),p.write_text(hashlib.sha256(data).hexdigest())))
p.write_text(hashlib.sha256(data).hexdigest())
time.sleep(600)
"""
            result = vm.sandbox.commands.run('nohup python3 -c '+shlex.quote(code)+
                ' >/tmp/clawbox-managed-witness.log 2>&1 & echo $!', timeout=30)
            pid = result.stdout.strip()
            if result.exit_code or not pid.isdigit():
                raise RuntimeError('cannot start resident RAM witness: '+result.stderr)
            def digest(signal):
                result = vm.sandbox.commands.run('rm -f /tmp/clawbox-managed-witness; kill -'+signal+' '+pid+
                    '; for i in $(seq 1 600); do test -s /tmp/clawbox-managed-witness && cat /tmp/clawbox-managed-witness && exit 0; sleep 0.1; done; exit 1', timeout=70)
                value = result.stdout.strip()
                if result.exit_code or len(value) != 64:
                    raise RuntimeError('RAM witness did not acknowledge the signal: '+result.stderr)
                return value
            # Wait until the interpreter has installed signal handlers.
            ready = vm.sandbox.commands.run('for i in $(seq 1 300); do test -s /tmp/clawbox-managed-witness && exit 0; sleep 0.1; done; exit 1', timeout=35)
            if ready.exit_code:
                raise RuntimeError('RAM witness startup timed out')
            if role == 'tool':
                store.tracker.begin(vm, 'witness', cgroup)
            expected = digest('USR1')
            if role == 'tool':
                store.tracker.finish(vm, 'witness')
            for generation in (1, 2):
                vm.checkpoint_and_evict()
                objects = [store.records[key] for key in store.owners[(role, role)]]
                for record in objects:
                    if not store.transition(record, 'ssd'):
                        raise RuntimeError('stopped VM still retains an immutable snapshot lease')
                vm.restore()
                actual = digest('USR1')
                if actual != expected:
                    raise RuntimeError(f'{role} generation {generation} RAM digest mismatch')
                # Exercise eviction while the restored VM still maps the
                # inode, including private writes made after the first restore.
                before = len(events)
                for record in objects:
                    for attempt in range(100):
                        if store.transition(record, 'ssd'):
                            break
                        time.sleep(.02)
                    else:
                        raise RuntimeError('live snapshot reclamation did not make progress')
                reclaimed = sum(e['released_bytes'] for e in events[before:]
                    if e['event'] == 'snapshot_blocks_reclaimed')
                if not reclaimed or digest('USR1') != expected:
                    raise RuntimeError('live decoded-block reclamation failed the RAM witness')
                proofs.append(dict(role=role, generation=generation, digest=actual,
                    shared_bytes=store.used, live_reclaimed_bytes=reclaimed, mappings=mappings))
                if generation == 1:
                    expected = digest('USR2')
            vm.close()
        if not any(event['event'] == 'snapshot_blocks_loaded' for event in events):
            raise RuntimeError('no managed demand/preparation loads observed')
    except BaseException as exc:
        failure = exc
    finally:
        try:
            client.kill_owned_sandboxes(probe_id)
            store.close()
            if domain is not None:
                domain.close()
        except Exception as exc:
            failure = failure or exc
    result = dict(required=True, passed=failure is None, mechanism='incremental-cow', storage='tiered',
        managed_store_verified=failure is None, incremental_delta_verified=failure is None,
        cold_relocation_verified=failure is None, direct_cold_checkpoint_verified=failure is None,
        live_decoded_reclaim_verified=failure is None,
        proofs=proofs, failure=str(failure) if failure else None)
    (artifact_root/'result.json').write_text(json.dumps(result, indent=2))
    if failure is not None:
        raise RuntimeError(f'managed snapshot qualification failed; inspect {artifact_root}/result.json') from failure
    return result
