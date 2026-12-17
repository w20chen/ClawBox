"""Choose and commit a destination for an already paused Runtime/Tool pair."""
from __future__ import annotations

import shutil
import time
from contextlib import ExitStack

from .session_binding import SessionBinding, choose_resume
from .tool_completion import ToolReservations


def bind_peer_resume(*, binding: SessionBinding, session_placement, peer_store, peer_cpu,
                     priority_domain, reservations: ToolReservations, events,
                     current_memory_samples, activate_destination):
    """Install only for peer storage. The caller serializes restore with wait_lock."""
    session_id, index = binding.session_id, binding.index
    lifecycle = binding.lifecycles['tool']
    runtime_lifecycle = binding.lifecycles['runtime']
    reservation_lock = reservations.lock
    pending_admissions = reservations.pending
    active_reservations = reservations.active

    def resume_peer_pair(role, *, speculative, admission_info):
        """Called under wait_lock before the ordinary restore reservation."""
        if binding.transition != 'stable':
            raise RuntimeError(f'cannot resume session in {binding.transition} state')
        source_domain = binding.domain
        arm = source_domain.arm
        # Tool remains paired with the destination already committed by
        # Runtime. A partially swapped pair never chooses another node.
        both_swapped = all(getattr(vm._state, 'value', vm._state) == 'swapped'
                           for vm in binding.lifecycles.values())
        if not both_swapped or role != 'runtime':
            session_placement.resume_cpu(session_id, binding.current,
                timeout=arm.execution.arm_timeout_seconds)
            return None
        session_placement.suspend_pair(session_id, tool=lifecycle, runtime=runtime_lifecycle)
        policy = arm.execution.resume_policy
        candidates = session_placement.resume_candidates(session_id, speculative=speculative,
            memory_mib=arm.resources.lifecycle_reservation_mib(arm.runtime.memory_mib, restoring=runtime_lifecycle))
        if policy == 'home':
            selected, decision = choose_resume(binding.current, candidates,
                policy=policy, threshold_seconds=arm.execution.migration_threshold_seconds)
            events.write(binding.event('resume_placement_decision', **decision))
            session_placement.resume_cpu(session_id, binding.current,
                timeout=arm.execution.arm_timeout_seconds)
            return None
        # Pending callback queues are separate from the coordinator's
        # admitted claims. A request that arrives later waits on wait_lock
        # and resolves the updated binding after this transaction.
        with reservation_lock:
            if pending_admissions or active_reservations:
                events.write(binding.event('resume_migration_rejected', reason='pending_tool_admission'))
                session_placement.resume_cpu(session_id, binding.current,
                    timeout=arm.execution.arm_timeout_seconds)
                return None
        numa_borrower = source_domain.borrower
        if numa_borrower is not None and any(
                vm.sandbox_id in numa_borrower.borrowed() for vm in binding.lifecycles.values()):
            events.write(binding.event('resume_migration_rejected', reason='shared_residency_retained'))
            session_placement.resume_cpu(session_id, binding.current,
                timeout=arm.execution.arm_timeout_seconds)
            return None
        # Claim before any export/transfer, but keep the source authoritative.
        epoch, transaction = binding.begin(binding.current)
        cpu_reserved = False
        native_attempted = False
        bound_target = False
        try:
            with ExitStack() as pins:
                for vm in binding.lifecycles.values():
                    if vm.snapshot_pool is not None and vm._snapshot_key is not None:
                        pins.enter_context(vm.snapshot_pool.consume_guard(vm._snapshot_key))
                manifests = {}
                for name, vm in binding.lifecycles.items():
                    exported_at = time.monotonic()
                    manifest = vm.export_paused_generation()
                    manifests[name] = manifest
                    events.write(binding.event('peer_replica_exported', role=name,
                        snapshot_id=manifest.get('snapshot_id'), generation=vm._generation,
                        export_seconds=time.monotonic()-exported_at))
                costs = arm.resources.snapshot_scheduling_storage.restore_costs
                pair_objects = {obj['object_id']: obj for manifest in manifests.values()
                                for obj in manifest['objects']}
                for node, evidence in candidates.items():
                    inventories = [peer_store.estimate_missing(manifest, node)
                                   for manifest in manifests.values()]
                    unique_inventory = peer_store.estimate_missing(
                        {'objects': list(pair_objects.values())}, node)
                    missing_bytes = unique_inventory['payload_bytes']
                    evidence.update(missing_payload_bytes=missing_bytes,
                                    dependency_inventory=inventories,
                                    unique_dependency_inventory=unique_inventory)
                    if node != binding.current:
                        disk = shutil.disk_usage(arm.resources.snapshot_scheduling_storage.local_roots[node])
                        evidence.update(ssd_used_bytes=disk.used, ssd_capacity_bytes=disk.total,
                                        ssd_missing_payload_bytes=missing_bytes)
                        if disk.used + missing_bytes >= .85 * disk.total:
                            evidence['eligible'] = False
                            evidence['storage_rejection'] = 'projected_ssd_above_85_percent'
                    if node == binding.current:
                        evidence['artifact_seconds'] = 0.
                    elif costs is not None:
                        active = peer_store.active_transfers(binding.current, node)
                        evidence.update(active_peer_transfers=active,
                            artifact_seconds=(missing_bytes * (active + 1)
                                / (costs.effective_transfer_mib_per_second * 1024**2)
                                + len(manifests) * costs.import_seconds))
                    else:
                        evidence['artifact_seconds'] = None
                    evidence['native_restore_seconds'] = costs.native_restore_seconds if costs else None
                    if evidence['blocked'] and evidence['resource_wait_seconds'] is None and costs:
                        evidence['resource_wait_seconds'] = costs.resource_wait_seconds
                        evidence['resource_wait_source'] = 'frozen_calibration:' + costs.provenance
                    evidence['cost_provenance'] = costs.provenance if costs else None
                selected, decision = choose_resume(binding.current, candidates,
                    policy=policy, threshold_seconds=arm.execution.migration_threshold_seconds)
                events.write(binding.event('resume_placement_decision', **decision))
                if selected == binding.current:
                    binding.fail(epoch, transaction, known_paused=True)
                    session_placement.resume_cpu(session_id, binding.current,
                        timeout=arm.execution.arm_timeout_seconds)
                    return None
                binding.pending = selected
                events.write(binding.event('session_migration_staging'))
                replicas = {}
                for name, manifest in manifests.items():
                    ready = peer_store.stage_replica(manifest, selected)
                    replicas[name] = ready
                    events.write(binding.event('peer_replica_ready', role=name,
                        snapshot_id=manifest.get('snapshot_id'),
                        local_replica_hit=bool(ready.get('cache_hit')),
                        shared_warm_hits=ready.get('transfer', {}).get('shared_warm_hits')))
                # Each bind imports into the destination native catalog;
                # neither VM can execute before both imports have succeeded.
                for name, vm in binding.lifecycles.items():
                    imported_at = time.monotonic()
                    events.write(binding.event('peer_native_import_started', role=name,
                        snapshot_id=manifests[name].get('snapshot_id')))
                    imported = vm.bind_replica(replicas[name])
                    bound_target = True
                    events.write(binding.event('peer_native_import_completed', role=name,
                        snapshot_id=manifests[name].get('snapshot_id'),
                        import_seconds=time.monotonic()-imported_at,
                        import_elapsed_seconds=imported.get('import_elapsed_seconds'),
                        import_phase_seconds=imported.get('import_phase_seconds')))
            destination = binding.restore_domain
            session_placement.resume_cpu(session_id, selected,
                timeout=arm.execution.arm_timeout_seconds)
            cpu_reserved = True
            if priority_domain is not None:
                priority_domain.handoff_swapped_placement(index, destination.cpus,
                    destination.arm.resources.local_numa_node,
                    tool=lifecycle, runtime=runtime_lifecycle)
            if source_domain.controller is not None:
                source_domain.controller.unregister(session_id)
            for vm in binding.lifecycles.values():
                vm.cold_snapshot_root = destination.arm.resources.cold_snapshot_root
                vm.snapshot_home_node = destination.arm.resources.local_numa_node
                vm.numa_borrower = destination.borrower
            binding.mark_restoring(epoch, transaction)
            if peer_cpu is not None:
                peer_cpu.handoff(session_id, selected)
            events.write(binding.event('session_migration_restore_started'))
            reservation = arm.resources.lifecycle_reservation_mib(arm.runtime.memory_mib, restoring=runtime_lifecycle)
            native_attempted = True
            elapsed, waited = destination.coordinator.restore(session_id, reservation,
                runtime_lifecycle.restore, arm.execution.arm_timeout_seconds,
                speculative=speculative, admission_info=admission_info)
            binding.commit(epoch, transaction, memory_samples=current_memory_samples())
            activate_destination(destination)
            events.write(binding.event('session_migration_committed',
                previous_domain=source_domain.coordinator.demand_scope,
                source_domain=source_domain.coordinator.demand_scope,
                target_domain=selected, transaction_id=transaction,
                runtime_sandbox_id=runtime_lifecycle.sandbox_id,
                tool_sandbox_id=lifecycle.sandbox_id))
            return {'elapsed': elapsed, 'reservation_wait': waited, 'reservation_mib': reservation}
        except BaseException as exc:
            # Source fallback is legal only before binding changed native
            # state. An attempted restore is conservatively fenced, even
            # when the transport returned an exception after remote work.
            known_paused = not native_attempted and not bound_target
            events.write(binding.event('session_migration_failed', error=str(exc),
                error_type=type(exc).__name__, native_attempted=native_attempted,
                source_authoritative=known_paused))
            if binding.transaction_id == transaction:
                binding.fail(epoch, transaction, known_paused=known_paused)
            if cpu_reserved and known_paused:
                session_placement.suspend_pair(session_id, tool=lifecycle, runtime=runtime_lifecycle)
            raise

    return resume_peer_pair
