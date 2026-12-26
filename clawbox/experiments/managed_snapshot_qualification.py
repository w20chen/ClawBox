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
from clawbox.cube.managed_snapshot import SnapshotStore, file_resident_bytes
from .snapshot_pool import WarmSnapshotPool
from .spec_types import SnapshotTier


def _peer_roundtrip(vm, domain, nodes, store, digest):
    """Restore a new generation in each direction with the source SSD hidden."""
    from clawbox.cube.peer_packs import pin_peer_packs
    from clawbox.cube.peer_replica import source_domain_unavailable
    home = vm.storage_domain
    remote, = [node for node in nodes if node.node_id != home]
    proofs = []
    local = next(node for node in nodes if node.node_id == home)
    manager = getattr(vm, 'managed_snapshot_store', None)
    predictive = getattr(manager, 'private_storage', None) == 'predictive'
    # Exercise both directions for each tier, including a COLD successor
    # retaining a WARM ancestor and a WARM successor of a COLD generation.
    steps = [(remote, False), (local, False)]
    if vm.uses_tool_warm:
        steps = [(remote, True), (local, False), (remote, False), (local, True)]
    for revision, (target, warm) in enumerate(steps, 2):
        source = vm.storage_domain
        expected = digest('USR2')
        if predictive:
            now = time.monotonic()
            vm.set_snapshot_next_use(now + 1000, revision=revision, expires_at=now + 60)
        if vm.uses_tool_warm:
            now = time.monotonic()
            deadline = now if warm else now + vm.managed_snapshot_store.tool_warm_seconds + 60
            vm.set_snapshot_next_use(deadline, revision=revision, expires_at=now + 60)
        vm.checkpoint_and_evict()
        if vm._snapshot_tier is not (SnapshotTier.WARM if warm else SnapshotTier.COLD):
            raise RuntimeError('peer checkpoint did not use the requested tier')
        original = Path(vm._replica_memory_path)
        lineage = json.loads(Path(str(original) + '.lineage.json').read_text())
        if lineage.get('full_base') is not False or not lineage.get('transferred_bytes'):
            raise RuntimeError('peer qualification requires a nonempty incremental checkpoint')
        pool = vm.snapshot_pool
        if predictive:
            owner = (vm.ownership.session_id, vm.role)
            records = manager.wait_lineage(owner)
            if not records or not all(manager.transition(r, 'ssd') for r in records):
                raise RuntimeError('peer qualification requires private SSD packs')
        with pool.consume_guard(vm._snapshot_key) as pinned, pin_peer_packs(vm):
            manifest = vm.export_paused_generation()
            packs = manifest.get('managed_packs', {})
            if predictive and (not packs or any(m['encoding'] != 'zstd' or m['tier'] != 'ssd'
                                                for m in packs.values())):
                raise RuntimeError('peer qualification did not export compressed SSD packs')
            ready = store.stage_replica(manifest, target.node_id)
            import_start = time.monotonic()
            imported = vm.bind_replica(ready)
            import_seconds = time.monotonic() - import_start
            root = Path(store.spec.local_roots[target.node_id]).resolve()
            if predictive and any(manager.records[k].home_node != target.numa_node
                                  or not Path(manager.records[k].container).resolve().is_relative_to(root)
                                  for k in packs):
                raise RuntimeError('peer import retained a remote pack')
            expected_root = Path(store.spec.warm_root).resolve() if warm else root
            path = Path(imported['memory_path']).resolve()
            if (vm.storage_domain != target.node_id or imported['snapshot_id'] != manifest['snapshot_id']
                    or not path.is_relative_to(expected_root)):
                raise RuntimeError('peer import did not bind the requested local generation')
            if warm and (pinned is None or Path(pinned.path).resolve() != path
                         or original.resolve() == path or not original.samefile(path)
                         or not ready.get('transfer', {}).get('shared_warm_hits')
                         or not pool.committed_bytes):
                raise RuntimeError('peer WARM handoff lost its shared inode or pool charge')
            vm.cold_snapshot_root = str(root / 'cold')
            vm.snapshot_home_node = target.numa_node
        # This probe owns a single paused VM. prepare() and verify() use
        # this placement when Cube recreates the native cgroup.
        domain.placements[0] = (target.cpus, target.numa_node)
        with source_domain_unavailable(vm.peer_control_socket, source) as isolation:
            vm.restore()
            if digest('USR1') != expected:
                raise RuntimeError(f'{vm.role} peer restore RAM digest mismatch')
        if not isolation['restored']:
            raise RuntimeError('peer source isolation was not released')
        if warm and (original.exists() or not path.exists() or not pinned.retained_by_vm):
            raise RuntimeError('peer WARM restore did not retire only the old alias')
        proofs.append(dict(role=vm.role, source=source, target=target.node_id,
                           managed_packs=packs,
                           tier=vm._snapshot_tier.value, pool_committed_bytes=pool.committed_bytes,
                           snapshot_id=manifest['snapshot_id'], digest=expected,
                           stage_seconds=ready.get('stage_seconds'), import_seconds=import_seconds,
                           isolation=isolation, transfer=ready.get('transfer')))
    return proofs


def probe(spec, artifact_root, node=None, *, peer_nodes=()):
    from .qualification import _native_probe_domain, _native_probe_options, _peer_probe_options
    from .pressure import locate_cgroup
    artifact_root.mkdir(parents=True, exist_ok=False)
    probe_id = 'managed-snapshot-'+uuid.uuid4().hex[:12]
    client = CubeSandboxClient(journal=OwnedSandboxJournal(artifact_root/'owned-sandboxes.jsonl'))
    pool = WarmSnapshotPool(spec.resources.warm_memory_capacity_mib*1024**2)
    events, proofs, cold_io_proofs, raw_io_proofs = [], [], [], []
    def emit(event):
        events.append(event)
        with (artifact_root/'store-events.jsonl').open('a') as stream:
            stream.write(json.dumps(event)+'\n')
    buffered = spec.resources.managed_snapshot.raw_restore_io == 'buffered'
    peer_options = _peer_probe_options(spec, node)
    peer_proofs = []
    verify_warm = bool(peer_options) and spec.resources.managed_snapshot.private_storage == 'tool_warm'
    if peer_options:
        from .peer_transport import PeerReplicaStore
        peer_store = PeerReplicaStore(spec.resources.snapshot_scheduling_storage,
                                      emit=emit, run_id=probe_id)
    store = SnapshotStore.for_experiment(spec.resources, artifact_root, probe_id, pool=pool, emit=emit,
                                         peer_nodes=peer_nodes)
    # The isolated digest probe deliberately forces each tier, including
    # WARM with a zero placement target. It has no production victim sampler.
    if store.tool_warm_target_bytes is not None:
        emit(dict(event='qualification_force_warm_path', configured_target_bytes=store.tool_warm_target_bytes))
        store.tool_warm_target_bytes = None
    domain = _native_probe_domain(spec, node)
    failure = None
    try:
        store.start()
        for role, sandbox in (('tool', spec.sandbox), ('runtime', spec.runtime)):
            store.private_storage = spec.resources.managed_snapshot.private_storage
            vm = CubeSandboxLifecycle(client, template=sandbox.template, node_name=spec.resources.target_node,
                ownership=Ownership(probe_id, 'qualification', probe_id, spec.experiment_id, role, 'unified'),
                role=role, cold_snapshot_root=spec.resources.cold_snapshot_root,
                warm_snapshot_root=spec.resources.warm_snapshot_root,
                snapshot_reservation_bytes=(sandbox.memory_mib + 256)*1024**2,
                snapshot_pool=pool, managed_snapshot_store=store,
                snapshot_home_node=spec.resources.local_numa_node,
                snapshot_hot_prefetch_bytes=spec.resources.managed_snapshot.hot_prefetch_mib*1024**2,
                **peer_options, **_native_probe_options(domain, role))
            vm.start()
            cgroup = locate_cgroup(vm.sandbox_id, Path(spec.resources.local_memory_cgroup))
            # Original template creation must not enter the managed restore path.
            if any((store.registry/f'vm-{pid}.json').exists()
                   for pid in (cgroup/'cgroup.procs').read_text().split()):
                raise RuntimeError('initial template unexpectedly used managed private restore')
            code = """import hashlib,os,signal,time,pathlib
data=bytearray(os.urandom(8*1024*1024))
p=pathlib.Path('/tmp/clawbox-managed-witness')
signal.signal(signal.SIGUSR1,lambda *_:p.write_text(hashlib.sha256(data).hexdigest()))
signal.signal(signal.SIGUSR2,lambda *_:(data.__setitem__(slice(0,4096),os.urandom(4096)),p.write_text(hashlib.sha256(data).hexdigest())))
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
            expected = digest('USR1')
            # Force the production skip path once. The unencoded private
            # increment must still use the direct-I/O userfaultfd pager;
            # original template pages retain their shared file mapping.
            vm.set_snapshot_next_use(None, revision=1, expires_at=None)
            event_start = len(events)
            vm.checkpoint_and_evict()
            owner = (role, role)
            skipped = [event for event in events[event_start:]
                       if event.get('event') == 'snapshot_lineage_encode_skipped'
                       and event.get('owner') == repr(owner)]
            if not skipped or skipped[-1].get('reason') != 'next_use_unknown':
                raise RuntimeError('qualification did not force raw lineage retention')
            snapshot = Path(vm._replica_memory_path)
            lineage = json.loads(Path(str(snapshot)+'.lineage.json').read_text())
            raw_sources = []
            for layer in lineage['layers']:
                if layer.get('external_path') and not layer.get('managed'):
                    continue
                source = (Path(layer['external_path']) if layer.get('external_path')
                          else Path(str(snapshot)+'.layers')/layer['name'])
                if 'user.clawbox.object' not in os.listxattr(source):
                    raw_sources.append(source)
            if not raw_sources:
                raise RuntimeError('forced skip did not retain an unencoded private increment')
            raw_cached_before = sum(file_resident_bytes(source) for source in raw_sources)
            if raw_cached_before:
                raise RuntimeError(
                    f'raw COLD checkpoint retained {raw_cached_before} page-cache bytes')
            vm.restore()
            cgroup = locate_cgroup(vm.sandbox_id, Path(spec.resources.local_memory_cgroup))
            observe = role == 'tool' and hasattr(store, 'tracker')
            if observe:
                store.tracker.begin(vm, 'witness', cgroup)
            try:
                actual = digest('USR1')
            finally:
                if observe:
                    store.tracker.finish(vm, 'witness')
            if actual != expected:
                raise RuntimeError(f'{role} raw direct-I/O RAM digest mismatch')
            mappings = [store.registry/f'vm-{process}.json'
                for process in (cgroup/'cgroup.procs').read_text().split()
                if (store.registry/f'vm-{process}.json').exists()]
            mapped_sources = {
                Path(item['source'])
                for mapping in mappings for item in json.loads(mapping.read_text())
            }
            if not set(raw_sources) <= mapped_sources:
                raise RuntimeError('raw private increments did not enter the native pager')
            raw_cached_after = sum(file_resident_bytes(source) for source in raw_sources)
            if buffered and not raw_cached_after:
                raise RuntimeError('buffered raw restore did not populate page cache; check snapshot library')
            if not buffered and raw_cached_after:
                raise RuntimeError(
                    f'raw COLD restore populated {raw_cached_after} page-cache bytes')
            raw_io_proofs.append(dict(
                role=role, generation=1, object_count=len(raw_sources),
                cached_bytes_before_restore=raw_cached_before,
                cached_bytes_after_restore=raw_cached_after,
                native_mapping_count=len(mapped_sources),
            ))
            proofs.append(dict(role=role, generation=1, digest=actual,
                shared_bytes=store.used, tier='ssd_raw', private_restore_verified=True))
            if peer_options:
                peer_proofs.extend(_peer_roundtrip(vm, domain, peer_nodes, peer_store, digest))
                vm.close()
                usage = pool.usage_snapshot()
                if usage['reserved_bytes'] or usage['committed_bytes'] != usage['managed_warm_bytes']:
                    raise RuntimeError('closed peer VM retained a private WARM reservation or charge')
                continue
            expected = digest('USR2')

            # Independently exercise all relocation primitives even in a raw-only arm.
            store.private_storage = 'predictive'
            for generation, tier in enumerate(
                    ('shared_raw', 'shared_compressed', 'local_compressed', 'ssd'), 2):
                # Qualification deliberately exercises managed encoding and all
                # tiers. Production may retain raw staging when no profitable
                # idle window is forecast, so publish a fresh distant deadline.
                now = time.monotonic()
                vm.set_snapshot_next_use(
                    now + 1000, revision=generation, expires_at=now + 30,
                )
                vm.checkpoint_and_evict()
                owner = (role, role)
                # Production checkpoint returns after the durable native
                # increment is available and compacts it in the background.
                # This qualification inspects and relocates the compacted
                # objects directly, so fence that background work here.
                store.wait_lineage(owner)
                objects = [store.records[key] for key in store.owners[owner]]
                if not objects:
                    raise RuntimeError('checkpoint did not publish private increments')
                for record in objects:
                    if not store.transition(record, tier):
                        raise RuntimeError(f'idle snapshot cannot enter qualification tier {tier}')
                cached_before = None
                if tier == 'ssd':
                    cached_before = sum(file_resident_bytes(record.container)
                                        for record in objects)
                    if cached_before:
                        raise RuntimeError(
                            f'COLD snapshot write populated {cached_before} page-cache bytes; '
                            'install the matching direct-I/O snapshot library')
                vm.restore()
                actual = digest('USR1')
                if actual != expected:
                    raise RuntimeError(f'{role} generation {generation} RAM digest mismatch')
                cached_after = None
                if tier == 'ssd':
                    cached_after = sum(file_resident_bytes(record.container)
                                       for record in objects)
                    if cached_after:
                        raise RuntimeError(
                            f'COLD snapshot restore populated {cached_after} page-cache bytes; '
                            'install the matching direct-I/O snapshot library')
                    cold_io_proofs.append(dict(
                        role=role, generation=generation,
                        object_count=len(objects),
                        cached_bytes_before_restore=cached_before,
                        cached_bytes_after_restore=cached_after,
                    ))
                cgroup = locate_cgroup(vm.sandbox_id, Path(spec.resources.local_memory_cgroup))
                mappings = [store.registry/f'vm-{pid}.json'
                    for pid in (cgroup/'cgroup.procs').read_text().split()
                    if (store.registry/f'vm-{pid}.json').exists()]
                if not mappings:
                    raise RuntimeError('native private restore mappings absent; install the matching versioned Shim')
                before = store.used
                # A running VM owns its decoded pages. Snapshot storage cannot
                # be reclaimed out from under its remaining cold reads.
                for record in objects:
                    target = 'ssd' if tier != 'ssd' else 'shared_compressed'
                    if store.transition(record, target):
                        raise RuntimeError('running VM source lease was not retained')
                if store.used != before or digest('USR1') != expected:
                    raise RuntimeError('running-memory isolation failed')
                proofs.append(dict(role=role, generation=generation, digest=actual,
                    shared_bytes=store.used, tier=tier, private_restore_verified=True))
                expected = digest('USR2')
            if spec.resources.managed_snapshot.private_storage == 'tool_warm':
                store.private_storage = 'tool_warm'
                now = time.monotonic()
                vm.set_snapshot_next_use(now, revision=6, expires_at=now + 30)
                vm.checkpoint_and_evict()
                target = 'warm' if role == 'tool' else 'cold'
                if vm._snapshot_tier.value != target:
                    raise RuntimeError(f'{role} expected raw {target} placement')
                vm.restore()
                if digest('USR1') != expected:
                    raise RuntimeError(f'{role} raw {target} restore RAM digest mismatch')
                proofs.append(dict(role=role, generation=6, digest=expected,
                    shared_bytes=pool.committed_bytes, tier=target+'_raw', private_restore_verified=True))
            vm.close()
    except BaseException as exc:
        failure = exc
    finally:
        try:
            # Preserve native staging files until any encoding submitted just
            # before a probe failure has finished (or reported its error).
            for owner in (('tool', 'tool'), ('runtime', 'runtime')):
                try:
                    store.wait_lineage(owner)
                except BaseException as exc:
                    failure = failure or exc
            client.kill_owned_sandboxes(probe_id)
            store.close()
            if domain is not None:
                domain.close()
        except Exception as exc:
            failure = failure or exc
    if failure is None and len(raw_io_proofs) != 2:
        failure = RuntimeError(
            f'expected Tool and Runtime raw direct-I/O proofs; got {len(raw_io_proofs)}')
    if failure is None and peer_options and len(peer_proofs) != (6 if verify_warm else 4):
        failure = RuntimeError('missing bidirectional Runtime or Tool peer restore evidence')
    if failure is None and not peer_options and len(cold_io_proofs) != 2:
        failure = RuntimeError(
            f'expected Tool and Runtime COLD direct-I/O proofs; got {len(cold_io_proofs)}')
    direct_io_verified = failure is None
    result = dict(required=True, passed=failure is None, mechanism='incremental-cow', storage='tiered',
        managed_store_verified=failure is None, incremental_delta_verified=failure is None,
        cold_relocation_verified=failure is None and not peer_options,
        direct_cold_checkpoint_verified=direct_io_verified,
        cold_direct_io_verified=direct_io_verified and not peer_options,
        raw_cold_direct_io_verified=failure is None and not buffered,
        raw_buffered_restore_verified=failure is None and buffered,
        private_restore_verified=failure is None, original_template_path_verified=failure is None,
        raw_io_proofs=raw_io_proofs, cold_io_proofs=cold_io_proofs, proofs=proofs,
        failure=str(failure) if failure else None)
    if peer_options:
        result.update(peer_bidirectional_restore_verified=failure is None,
                      peer_tool_warm_verified=verify_warm and failure is None,
                      peer_predictive_verified=store.private_storage == 'predictive' and failure is None,
                      peer_proofs=peer_proofs, peer_run_id=probe_id)
    (artifact_root/'result.json').write_text(json.dumps(result, indent=2))
    if failure is not None:
        raise RuntimeError(f'managed snapshot qualification failed; inspect {artifact_root}/result.json') from failure
    return result
