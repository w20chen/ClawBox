"""Bounded real-kernel and Cube placement probes; no performance claims."""
from __future__ import annotations

import json
from pathlib import Path
import uuid

from .priority import PriorityDomain
from clawbox.cube.guest_memory import verify_free_page_reporting

MIB = 1024**2


def _verify_guest_free_page_reporting(lifecycle) -> dict:
    return verify_free_page_reporting(lifecycle.sandbox)


def _qualification_compute_placement(resources) -> tuple[int, str]:
    if resources.compute_nodes:
        node = resources.compute_nodes[0]
        return node.numa_node, node.cpus
    if resources.local_numa_node is None:
        raise RuntimeError('runtime placement qualification requires compute_nodes or local_numa_node')
    local_node = resources.local_numa_node
    cpus = Path(f'/sys/devices/system/node/node{local_node}/cpulist').read_text().strip()
    return local_node, cpus


def runtime_roundtrip_test(spec, *, artifact_root: Path) -> dict:
    """Verify both VM roles, priorities and configured snapshot restores."""
    if spec.schema_version == 4:
        from .qualification import design_probes
        return design_probes(spec, runtime_roundtrip_test, artifact_root=artifact_root)
    from clawbox.cube import CubeSandboxClient, CubeSandboxLifecycle, OwnedSandboxJournal, Ownership
    from .snapshot_pool import WarmSnapshotPool
    from .spec_types import ReclamationPolicy

    if not spec.resources.local_memory_cgroup:
        return {'required': False, 'passed': True}
    artifact_root.mkdir(parents=True, exist_ok=False)
    probe_id = 'qualification-priority-' + uuid.uuid4().hex[:12]
    client = CubeSandboxClient(journal=OwnedSandboxJournal(artifact_root/'owned-sandboxes.jsonl'))
    parent = Path(spec.resources.local_memory_cgroup)
    local_node, cpus = _qualification_compute_placement(spec.resources)
    from .qualification import _peer_probe_options
    peer_options = _peer_probe_options(spec)
    cold_root = (str(Path(peer_options['storage_domain_root']) / 'cold')
                 if peer_options else spec.resources.cold_snapshot_root)
    domain = PriorityDomain(
        parent, concurrency=2, repetition=0, legacy=False,
        placements={0: (cpus, local_node), 1: (cpus, local_node)},
    )
    lifecycles = []
    placements = []
    observations = []
    primary = None
    cleanup = []
    snapshots = any(p.reclamation is ReclamationPolicy.SNAPSHOT_PAUSE for p in spec.policies)
    pool = WarmSnapshotPool(spec.resources.warm_memory_capacity_mib*MIB,
        transfer_concurrency=spec.resources.pool_transfer_concurrency,
        snapshot_transfer_concurrency=spec.resources.snapshot_transfer_concurrency,
        transfer_timeout_seconds=spec.resources.pool_transfer_timeout_seconds) if spec.resources.warm_memory_capacity_mib else None
    from clawbox.cube.managed_snapshot import SnapshotStore
    store = SnapshotStore.for_experiment(spec.resources, artifact_root, probe_id,
                                        pool=pool, emit=observations.append, snapshots_enabled=snapshots)
    try:
        store.start()
        domain.start()
        for index in (0,1):
            for role in ('runtime','tool'):
                vm = spec.runtime if role=='runtime' else spec.sandbox
                def verify(sandbox_id, index=index, role=role):
                    evidence = domain.verify(index,role,sandbox_id)
                    placements.append(evidence)
                    return evidence
                lifecycle = CubeSandboxLifecycle(client, template=vm.template,
                    node_name=spec.resources.target_node,
                    ownership=Ownership(probe_id,'runtime-roundtrip',probe_id,spec.experiment_id,
                                        f'{index}-{role}','qualification-priority'),
                    role=role, allow_internet_access=vm.allow_internet_access,
                    guest_free_page_reporting=spec.resources.guest_free_page_reporting,
                    cgroup_token=domain.token(index,role), verify_cgroup=verify,
                    prepare_cgroup=lambda index=index,role=role: domain.prepare(index,role),
                    warm_snapshot_root=spec.resources.warm_snapshot_root,
                    cold_snapshot_root=cold_root,
                    managed_snapshot_store=store, snapshot_home_node=local_node,
                    snapshot_hot_prefetch_bytes=spec.resources.managed_snapshot.hot_prefetch_mib*MIB,
                    snapshot_storage=spec.resources.snapshot_storage, snapshot_pool=pool,
                    default_snapshot_tier=spec.resources.default_snapshot_tier,
                    snapshot_reservation_bytes=(vm.memory_mib+256)*MIB,
                    **peer_options)
                lifecycles.append(lifecycle)
                lifecycle.start()
                if spec.resources.guest_free_page_reporting:
                    observations.append(dict(phase='guest_free_page_reporting', role=role,
                        sandbox_id=lifecycle.sandbox_id,
                        **_verify_guest_free_page_reporting(lifecycle)))
                leaf=domain.leaves[index,role]
                observations.append({'phase':'created', 'role':role,'priority':domain.priorities[index],
                    'current_bytes':int((leaf/'memory.current').read_text()),
                    'memory_stat':(leaf/'memory.stat').read_text()})
                if snapshots:
                    lifecycle.sandbox.files.write('/tmp/clawbox-priority-marker',probe_id)
                    lifecycle.checkpoint_and_evict()
                    lifecycle.restore()
                    observations.append({'phase': 'restored', 'role': role})
                    if lifecycle.sandbox.files.read('/tmp/clawbox-priority-marker')!=probe_id:
                        raise RuntimeError('priority probe lost guest state across restore')
    except BaseException as exc:
        primary=exc
    finally:
        for lifecycle in reversed(lifecycles):
            try:
                lifecycle.close()
            except Exception as exc:
                cleanup.append(str(exc))
        try:
            client.kill_owned_sandboxes(probe_id)
            if client.list_owned_sandboxes(probe_id):
                raise RuntimeError('priority probe left owned VMs')
            store.close()
        except Exception as exc:
            cleanup.append(str(exc))
        try:
            domain.close()
        except Exception as exc:
            cleanup.append(str(exc))
    result={'required':True,'passed':primary is None and not cleanup,
            'neutral_placement_verified': primary is None and len(placements) >= 4,
            'placements':placements,'host_memory_observations':observations,
            'restore_verified':snapshots and primary is None,
            'snapshot_mechanism':spec.resources.snapshot_mechanism,
            'guest_free_releases_host_memory':'not_established_by_this_probe',
            'failure':str(primary) if primary else None,'cleanup_errors':cleanup}
    (artifact_root/'result.json').write_text(json.dumps(result,indent=2))
    if primary:
        if cleanup: primary.add_note('; '.join(cleanup))
        raise primary
    if cleanup:
        raise RuntimeError('priority probe cleanup failed: '+'; '.join(cleanup))
    return result
