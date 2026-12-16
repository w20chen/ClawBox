"""Bounded real-kernel and Cube placement probes; no performance claims."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import time
import uuid
import shlex

from .congestion import MIB, RuntimeMemoryControl
from .priority import PriorityDomain


def kernel_control_probe(parent: Path, *, source: Path | None = None,
                         control_options: dict | None = None) -> dict:
    """Exercise upstream activation and LOW throttling in an isolated 384 MiB domain.

    These are host allocation processes, not guest allocations. This proves
    kernel control operation, not that freeing guest pages reduces host RSS.
    """
    parent=parent.resolve()
    if not parent.is_relative_to(Path('/sys/fs/cgroup/cube_sandbox/sandbox')):
        raise ValueError('kernel probe requires the Cube VM cgroup subtree')
    root = parent / ('clawbox-probe-' + uuid.uuid4().hex)
    PriorityDomain._enable(parent)
    root.mkdir()
    domain = PriorityDomain(root, concurrency=2, repetition=0)
    control = None
    processes = []
    events = []
    result = None
    try:
        (root/'memory.max').write_text(str(384*MIB))
        (root/'memory.swap.max').write_text('0')
        domain.start()
        options = dict(control_options or {})
        options.setdefault('interval', .02)
        control = RuntimeMemoryControl(root, source, high=domain.high, low=domain.low,
                                       emit=events.append, **options)
        control.start()
        # Upstream signal 1: charge HIGH above its soft limit. Hard limits stay
        # unchanged, and total requested allocation remains below the probe cap.
        (domain.high/'memory.high').write_text(str(32*MIB))
        program = """
import mmap, pathlib, sys, time
pathlib.Path(sys.argv[1], 'cgroup.procs').write_text(str(__import__('os').getpid()))
n=int(sys.argv[2])*1024*1024
buf=mmap.mmap(-1,n)
for i in range(0,n,4096): buf[i]=1
deadline=time.monotonic()+10
while time.monotonic()<deadline:
    extra=mmap.mmap(-1,1024*1024)
    for i in range(0,len(extra),4096): extra[i]=1
    extra.close()
    time.sleep(.01)
"""
        for index, mib in ((1,240),(0,48)):
            processes.append(subprocess.Popen([sys.executable, '-c', program,
                str(domain.leaves[index,'tool']), str(mib)], stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE))
        deadline = time.monotonic()+8
        activated = throttled = False
        while time.monotonic()<deadline:
            control.check()
            activated = any(e.get('activations',0)>0 for e in events)
            low_events = control.module._read_memory_events(str(domain.low))
            throttled = low_events.get('high',0)>0
            if activated and throttled:
                break
            for proc in processes:
                if proc.poll() is not None and proc.returncode:
                    raise RuntimeError('kernel allocation probe failed: '+proc.stderr.read().decode())
            time.sleep(.02)
        (domain.high/'memory.high').write_text('max')
        for proc in processes:
            proc.terminate()
            proc.wait(timeout=5)
        oom = control.module._read_memory_events(str(root)).get('oom_kill',0)
        if not activated or not throttled or oom:
            raise RuntimeError(f'kernel control qualification failed: activation={activated}, LOW throttle={throttled}, oom_kill={oom}')
        result = {'passed': True, 'scope': 'host_allocators_in_isolated_cgroup',
                  'activation_verified': activated, 'low_throttling_verified': throttled,
                  'oom_kill': oom, 'events': events}
    finally:
        for proc in processes:
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=5)
            if proc.stderr:
                proc.stderr.close()
        try:
            if control is not None:
                control.close()
        finally:
            domain.close()
            root.rmdir()
    return result


def guest_pressure_probe(domain, lifecycles, *, source=None, control_options=None):
    """Exercise default upstream signals using real guest allocation growth.

    Only this probe's private parent budget is changed. No artificial HIGH
    memory.high event is injected and no host-wide limit is modified.
    """
    from clawbox.cube import CubeSandboxClient

    client = CubeSandboxClient()
    parent = domain.parent
    before = int((parent/'memory.current').read_text())
    high_before = int((domain.high/'memory.current').read_text())
    low_before = int((domain.low/'memory.current').read_text())
    # Full-copy restore may already charge several GiB to each VM. LOW must
    # exceed half of the measured parent budget for its soft limit to bind.
    # Size the asymmetric test load using those observations, not VM RAM size.
    amounts = (64*MIB, max(512*MIB, int(1.35*(high_before+64*MIB)-low_before)+128*MIB))
    outer_limit = (parent.parent/'memory.max').read_text().strip()
    events = []
    control = None
    processes = []
    closed = False
    try:
        for index in (1, 0):
            vm = lifecycles[index*2 + 1].sandbox
            available = client.run_command(vm, "awk '/MemAvailable:/ {print $2}' /proc/meminfo", timeout_s=10)
            if available.exit_code or int(available.stdout.strip())*1024 < amounts[index]*2:
                raise RuntimeError('insufficient guest headroom for the VM pressure probe')
            marker = '/tmp/clawbox-pressure-' + uuid.uuid4().hex
            program = ('import mmap,time; '
                       f'b=mmap.mmap(-1,{amounts[index]}); '
                       'exec("for i in range(0,len(b),4096): b[i]=1"); '
                       f'open({marker!r},"w").write(str(len(b))); '
                       'exec("end=time.monotonic()+120\\nwhile time.monotonic()<end:\\n '
                       'extra=mmap.mmap(-1,4*1024*1024)\\n '
                       'for i in range(0,len(extra),4096): extra[i]=1\\n '
                       'extra.close()\\n time.sleep(.05)")')
            result = client.run_command(vm, 'nohup python3 -c '+shlex.quote(program)+
                ' >/tmp/clawbox-pressure-probe.log 2>&1 & echo $!', timeout_s=10)
            if result.exit_code or not result.stdout.strip().isdigit():
                raise RuntimeError('cannot start guest pressure probe')
            processes.append((vm, int(result.stdout.strip()), amounts[index], marker))
        # A guest allocation is not a host-charge estimate: COW faults, guest
        # page tables and VMM work also consume memory. Finish the allocations
        # under the original host budget, then size this private pressure domain
        # from measured residency. The small continuing faults exercise LOW.
        for vm, pid, amount, marker in processes:
            proof = client.run_command(vm,
                f'for i in $(seq 1 200); do kill -0 {pid} || exit 1; '
                f'if test -f {shlex.quote(marker)}; then cat {shlex.quote(marker)}; exit; fi; '
                'sleep .1; done; exit 1', timeout_s=30)
            if proof.exit_code or proof.stdout.strip() != str(amount):
                raise RuntimeError('guest pressure allocation did not complete before applying the probe budget')
        samples = []
        for _ in range(10):
            samples.append(int((parent/'memory.current').read_text()))
            time.sleep(.1)
        charged = max(samples)
        budget_observations = []
        for attempt in range(2):
            cap = max(int(charged/.90), charged + 64*MIB)
            if outer_limit != 'max' and cap > int(outer_limit):
                raise RuntimeError('VM control probe does not fit within the configured parent budget')
            (parent/'memory.max').write_text(str(cap))
            cap = int((parent/'memory.max').read_text())
            control = RuntimeMemoryControl(
                parent, source, high=domain.high, low=domain.low,
                emit=events.append, **dict(control_options or {}),
            )
            closed = False
            control.start()
            deadline = time.monotonic()+15
            while time.monotonic() < deadline:
                control.check()
                high = control.module._read_memory_events(str(domain.low)).get('high', 0)
                if control.stats.get('upstream', {}).get('activations', 0) and high:
                    break
                time.sleep(.1)
            stats = control.backend.get_stats()
            throttled = control.module._read_memory_events(str(domain.low)).get('high', 0) > 0
            oom = control.module._read_memory_events(str(parent)).get('oom_kill', 0)
            current = int((parent/'memory.current').read_text())
            budget_observations.append({'charged_bytes': charged, 'capacity_bytes': cap,
                                        'current_bytes': current, 'activation_verified': stats['activations'] > 0,
                                        'low_throttling_verified': throttled, 'oom_kill': oom})
            if throttled or oom or attempt or not stats['activations'] or current >= charged * .8:
                break
            # Startup/reclaimable charges can disappear after activation, so a
            # budget derived from them no longer exercises LOW. Re-measure once
            # with the same guest allocations alive. Only this private probe's
            # budget changes; activation, real throttling and no OOM stay required.
            control.close()
            closed = True
            (parent/'memory.max').write_text(outer_limit)
            samples = []
            for _ in range(10):
                samples.append(int((parent/'memory.current').read_text()))
                time.sleep(.1)
            charged = max(samples)
        peak = max([before] + [row['charged_bytes'] for row in budget_observations]
                   + [e['parent_current_bytes'] for e in events
                               if 'parent_current_bytes' in e])
        current = int((parent/'memory.current').read_text())
        # LOW includes the VM's envd as well as its workload. Do not require an
        # RPC to complete while deliberately throttling that whole VM. Capture
        # host evidence first, restore the limits, then verify forward progress.
        control.close()
        closed = True
        (parent/'memory.max').write_text(outer_limit)
        guest_evidence = []
        for vm, pid, amount, marker in processes:
            proof = client.run_command(vm,
                f'for i in $(seq 1 100); do kill -0 {pid} || exit 1; '
                f'if test -f {shlex.quote(marker)}; then cat {shlex.quote(marker)}; exit; fi; '
                'sleep .1; done; exit 1', timeout_s=20)
            guest_evidence.append({'requested_bytes': amount,
                'allocation_completed': proof.exit_code == 0 and proof.stdout.strip() == str(amount)})
        result = {'scope': 'guest_allocations', 'activation_verified': stats['activations'] > 0,
                  'low_throttling_verified': throttled, 'oom_kill': oom,
                  'parent_capacity_bytes': cap, 'baseline_bytes': before,
                  'charged_bytes_before_control': charged,
                  'budget_basis': 'measured_host_charge_after_guest_allocation',
                  'budget_observations': budget_observations,
                  'observed_peak_bytes': peak, 'guest_allocations': guest_evidence,
                  'current_bytes': current, 'events': events,
                  'completion_checked_after_control_release': True}
        result['passed'] = (result['activation_verified'] and throttled and not oom
                            and peak > before and len(guest_evidence) == 2
                            and all(p['allocation_completed'] for p in guest_evidence))
        return result
    finally:
        try:
            if control is not None and not closed:
                control.close()
        finally:
            (parent/'memory.max').write_text(outer_limit)
            for vm, pid, _, marker in processes:
                client.run_command(vm, f'kill {pid}; rm -f {shlex.quote(marker)}', timeout_s=10)


def _qualification_compute_placement(resources) -> tuple[int, str]:
    if resources.compute_nodes:
        node = resources.compute_nodes[0]
        return node.numa_node, node.cpus
    if resources.local_numa_node is None:
        raise RuntimeError('runtime placement qualification requires compute_nodes or local_numa_node')
    local_node = resources.local_numa_node
    cpus = Path(f'/sys/devices/system/node/node{local_node}/cpulist').read_text().strip()
    return local_node, cpus


def _spillover_affinity_probe(spec, domain, index, lifecycle):
    """Real vCPU affinity roundtrip; eligibility thresholds are unit-tested separately."""
    from .llc_spillover import SameSocketSpillover
    from .priority import physical_cluster_groups
    settings = spec.execution.tool_call_cpu_spillover
    if settings is None:
        return None
    pools = SameSocketSpillover(
        {n.numa_node: n.cpus for n in spec.resources.compute_nodes}, settings.model_dump(),
        lambda cpus, vcpus: physical_cluster_groups(cpus, min_physical_cores=vcpus,
            include_smt=spec.execution.tool_call_cpu_include_smt))
    home_cpus, home_node = domain.placements[index]
    peers = pools.groups(home_node, spec.sandbox.vcpu)
    if not peers:
        raise RuntimeError('B spillover qualification needs a same-socket peer for the probe node')
    selected = min(peers)
    leaf = domain.leaves[index, 'tool']
    memory_before = (leaf/'cpuset.mems.effective').read_text().strip()
    try:
        remote = domain._apply_thread_affinity(index, 'tool', selected)
        check = lifecycle.sandbox.commands.run('true', timeout=30)
        if check.exit_code:
            raise RuntimeError('B spillover guest liveness failed on peer CPUs')
        memory_remote = (leaf/'cpuset.mems.effective').read_text().strip()
    finally:
        restored = domain._apply_thread_affinity(index, 'tool', home_cpus)
    memory_restored = (leaf/'cpuset.mems.effective').read_text().strip()
    if not memory_before == memory_remote == memory_restored:
        raise RuntimeError('B spillover affinity probe changed memory-node policy')
    return {'home_numa': home_node, 'execution_numa': peers[selected],
            'peer_threads': remote, 'restored_threads': restored,
            'memory_nodes_before_remote_after': [memory_before, memory_remote, memory_restored],
            'passed': True, 'scope': 'real_vm_affinity_and_liveness_not_load_threshold_activation'}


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
    spillover_observations = []
    primary = None
    cleanup = []
    snapshots = any(p.reclamation is ReclamationPolicy.SNAPSHOT_PAUSE for p in spec.policies)
    from .base_cache import qualification_warm_bytes
    pool = WarmSnapshotPool(spec.resources.warm_memory_capacity_mib*MIB,
        external_warm_bytes=qualification_warm_bytes(spec.resources),
        transfer_concurrency=spec.resources.pool_transfer_concurrency,
        snapshot_transfer_concurrency=spec.resources.snapshot_transfer_concurrency,
        transfer_timeout_seconds=spec.resources.pool_transfer_timeout_seconds) if spec.resources.warm_memory_capacity_mib else None
    from clawbox.cube.managed_snapshot import SnapshotStore
    store = SnapshotStore.for_experiment(spec.resources, artifact_root, probe_id,
                                        pool=pool, emit=observations.append)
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
                    cgroup_token=domain.token(index,role), verify_cgroup=verify,
                    prepare_cgroup=lambda index=index,role=role: domain.prepare(index,role),
                    warm_snapshot_root=spec.resources.warm_snapshot_root,
                    cold_snapshot_root=cold_root,
                    snapshot_mechanism=spec.resources.snapshot_mechanism,
                    managed_snapshot_store=store, snapshot_home_node=local_node,
                    lazy_restore=spec.resources.lazy_restore,
                    snapshot_storage=spec.resources.snapshot_storage, snapshot_pool=pool,
                    default_snapshot_tier=spec.resources.default_snapshot_tier,
                    snapshot_reservation_bytes=(vm.memory_mib+256)*MIB,
                    **peer_options)
                lifecycles.append(lifecycle)
                lifecycle.start()
                if role == 'tool' and spec.execution.tool_call_cpu_spillover is not None:
                    spillover_observations.append(dict(phase='created',
                        **_spillover_affinity_probe(spec, domain, index, lifecycle)))
                from .base_cache import verify_created_mapping
                cache_mapping = verify_created_mapping(spec.resources, lifecycle.sandbox_id, vm.template)
                leaf=domain.leaves[index,role]
                observations.append({'phase':'created', 'role':role,'priority':domain.priorities[index],
                    'base_template_cache': cache_mapping,
                    'current_bytes':int((leaf/'memory.current').read_text()),
                    'memory_stat':(leaf/'memory.stat').read_text()})
                if snapshots:
                    lifecycle.sandbox.files.write('/tmp/clawbox-priority-marker',probe_id)
                    lifecycle.checkpoint_and_evict()
                    lifecycle.restore()
                    if role == 'tool' and spec.execution.tool_call_cpu_spillover is not None:
                        spillover_observations.append(dict(phase='restored',
                            **_spillover_affinity_probe(spec, domain, index, lifecycle)))
                    observations.append({'phase': 'restored', 'role': role,
                        'base_template_cache': verify_created_mapping(
                            spec.resources, lifecycle.sandbox_id, vm.template)})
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
            'spillover_affinity_observations': spillover_observations,
            'spillover_affinity_verified': bool(spillover_observations) and primary is None
                and len(spillover_observations) == (4 if snapshots else 2),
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
