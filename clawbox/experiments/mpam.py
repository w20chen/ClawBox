"""Tool-directed L3 allocation with experiment-owned resctrl groups."""
from collections import Counter, defaultdict, deque
from functools import lru_cache
from hashlib import blake2b, sha256
from pathlib import Path
from threading import RLock
from time import monotonic
import re
import shlex
import math

from .topology import parse_cpu_list


@lru_cache(maxsize=None)
def cache_domain(cpus):
    ids = set()
    for cpu in parse_cpu_list(cpus):
        cache = Path(f'/sys/devices/system/cpu/cpu{cpu}/cache')
        ids.add(next(int((p / 'id').read_text()) for p in cache.glob('index*')
                     if (p / 'level').read_text().strip() == '3'))
    if len(ids) != 1:
        raise ValueError(f'MPAM needs one shared L3 per compute pool: {cpus} maps to {ids}')
    return ids.pop()


def l3_masks(group, resource='L3'):
    for line in (group / 'schemata').read_text().splitlines():
        if line.strip().startswith(resource + ':'):
            return {int(k): int(v, 16) for k, v in
                    (pair.split('=') for pair in line.split(':')[1].split(';'))}
    raise RuntimeError(f'resctrl does not expose {resource} allocation')


def mapped_head(command, tool_masks):
    """Match command positions only. An explicit Python module precedes its interpreter."""
    digest = 'sha256:' + sha256((command or '').encode()).hexdigest()
    if digest in tool_masks:
        return digest
    if all(k == '*' or k.startswith('sha256:') for k in tool_masks):
        return None
    from clawbox.tuning.clawtune import shell_command_prefix_tokens
    tokens = shell_command_prefix_tokens(command)
    for i, head in enumerate(tokens):
        if i and tokens[i-1] not in ('&&', '||', ';', '|', '&', '|&', '('):
            continue
        if (head in ('python', 'python3') and i+2 < len(tokens)
                and tokens[i+1] == '-m' and tokens[i+2] != '*' and tokens[i+2] in tool_masks):
            return tokens[i+2]
        if head != '*' and head in tool_masks:
            return head
    return None


def select_mask(index, head, rule):
    """For a profiling sweep, keep each session/tool pair in one cohort."""
    if isinstance(rule, int):
        return rule
    digest = blake2b(f'{index}:{head}'.encode(), digest_size=8).digest()
    return rule[int.from_bytes(digest, 'big') % len(rule)]


def command_prefixes(command, depth=0):
    """Conservative shell subset; None means an opaque operation needs full LLC.

    This parses command positions, never substring-matches arguments or script bodies.
    Shell expansion, here documents, background jobs and compound syntax stay unknown.
    """
    if not command or depth > 3 or any(c in command for c in '$`\n'):
        return None
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars=';&|()<>')
        lexer.whitespace_split = True
        lexer.commenters = '#'
        tokens = list(lexer)
    except ValueError:
        return None
    # Strip ordinary file/fd redirects before splitting pipelines (e.g. 2>&1).
    # Expansion was rejected above; here-docs/process substitutions stay opaque.
    clean, i = [], 0
    while i < len(tokens):
        token = tokens[i]
        if token in ('>', '>>', '<', '>&', '<&'):
            if (i + 1 >= len(tokens) or not tokens[i+1]
                    or any(c in tokens[i+1] for c in ';&|()<>')):
                return None
            if token in ('>&', '<&') and not (tokens[i+1].isdigit() or tokens[i+1] == '-'):
                return None
            if clean and clean[-1].isdigit():
                clean.pop()
            i += 2
            continue
        if any(c in token for c in '<>') and all(c in ';&|()<>' for c in token):
            return None
        clean.append(token)
        i += 1
    tokens = clean
    parts, current = [], []
    for token in tokens:
        if token in (';', '&&', '||', '|'):
            if not current:
                return None
            parts.append(current)
            current = []
        elif token and all(c in ';&|()' for c in token):
            return None
        else:
            current.append(token)
    if current:
        parts.append(current)
    elif tokens and tokens[-1] != ';':
        return None
    result = []
    for args in parts:
        while args and re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*=.*', args[0]):
            args = args[1:]
        if not args:
            continue
        args[0] = args[0].rsplit('/', 1)[-1]
        if args[0] in ('env', 'command', 'exec', 'sudo'):
            args = args[1:]
            if args and args[0] in ('--', '-n'):
                args = args[1:]
            nested = command_prefixes(shlex.join(args), depth + 1)
            if nested is None:
                return None
            result.extend(nested)
            continue
        if args[0] == 'timeout':
            if len(args) < 3 or not re.fullmatch(r'[0-9]+(?:\.[0-9]+)?[smhd]?', args[1]):
                return None
            nested = command_prefixes(shlex.join(args[2:]), depth + 1)
            if nested is None:
                return None
            result.extend(nested)
            continue
        if args[0] in ('sh', 'bash', 'dash'):
            if len(args) != 3 or args[1] not in ('-c', '-lc'):
                return None
            nested = command_prefixes(args[2], depth + 1)
            if nested is None:
                return None
            result.extend(nested)
            continue
        if args[0] == 'cd' or (args[0] == 'export' and all(
                re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*=.*', a) for a in args[1:])):
            continue
        if re.fullmatch(r'python(?:[23](?:\.[0-9]+)?)?', args[0]):
            # Only explicit module invocation; arbitrary Python code stays unknown.
            args[0] = 'python'
            while len(args) > 1 and args[1] in ('-u', '-B', '-I', '-E', '-s'):
                args.pop(1)
            if len(args) < 3 or args[1] != '-m':
                return None
            args = args[2:]
        result.append(tuple(args))
    return result or None


def classify_command(command, policy):
    prefixes = command_prefixes(command)
    if prefixes is None:
        return None
    matched = []
    for args in prefixes:
        candidates = [(len(p), rule) for rule in policy.classes for p in rule.prefixes
                      if args[:len(p)] == p]
        if not candidates:
            return None
        rule = max(candidates, key=lambda item: item[0])[1]
        if rule not in matched:
            matched.append(rule)
    return matched


class CachePartition:
    def __init__(self, prefix, ways, heads, emit, root=Path('/sys/fs/resctrl'), *, tool_masks=None,
                 occupancy_interval=0.0, mask_priorities=None, defer_seconds=0.0, min_recent_calls=0):
        self.root, self.ways, self.heads, self.emit = root, ways, tuple(heads), emit
        self.background = root / (prefix + '-background')
        self.foreground = root / (prefix + '-foreground')
        self.tool_masks = dict(tool_masks or {})
        self.default_mask = self.tool_masks.get('*', 0)
        self.mask_priorities = dict(mask_priorities or {})
        self.occupancy_interval = occupancy_interval
        self.defer_seconds = defer_seconds
        self.min_recent_calls = min_recent_calls
        self.recent = defaultdict(deque)
        self.dense = set()
        self.deferred = {}
        self.next_sample = 0.0
        masks = {w for rule in self.tool_masks.values()
                 for w in ((rule,) if isinstance(rule, int) else rule)}
        self.by_mask = {w: root / f'{prefix}-mask-{w:x}' for w in sorted(masks)}
        self.requests = {}
        self.initialized = set()
        self.groups = []
        self.lock = RLock()
        self.vms = {}
        self.calls = {}
        self.active = Counter()
        self.busy = Counter()
        self.events = Counter()
        self.stopped = False
        self.full = {}
        self.checked = set()

    def start(self):
        info = self.root / 'info/L3'
        if not (info / 'cbm_mask').is_file():
            raise RuntimeError('MPAM requires L3 allocation: enable arm64.mpam and mount resctrl')
        mask = int((info / 'cbm_mask').read_text(), 16)
        minimum = int((info / 'min_cbm_bits').read_text())
        if self.tool_masks:
            if any(m & ~mask or m.bit_count() < minimum for m in self.by_mask):
                raise ValueError(f'mpam_tool_masks must be subsets of {mask:#x} with at least {minimum} bits')
        elif not minimum <= self.ways <= mask.bit_count() or not self.heads:
            raise ValueError(f'Set mpam_background_ways in [{minimum}, {mask.bit_count()}] and supply protected heads')
        self.limited = 0 if self.tool_masks else (1 << self.ways) - 1
        self.full = l3_masks(self.root)
        if self.mask_priorities:
            if not self.mask_priorities.keys() <= self.by_mask.keys():
                raise ValueError('mpam_mask_priorities requires corresponding mpam_tool_masks')
            l3_masks(self.root, 'L3PRI')
        if self.limited & ~mask or not self.full or set(self.full.values()) != {mask}:
            raise RuntimeError('MPAM requires an unrestricted low-bit L3 mask in the parent')
        try:
            for group in self._groups().values():
                group.mkdir()
                self.groups.append(group)
                if l3_masks(group) != self.full:
                    raise RuntimeError(f'Unexpected inherited L3 mask: {group}')
        except BaseException:
            self.close()
            raise

    def _event(self, action, **fields):
        self.events[action] += 1
        row = dict(event='mpam_placement', action=action, **fields)
        self.emit(row)
        return row

    def _groups(self):
        if self.tool_masks:
            return {'shared' if not self.default_mask else 'conflict': self.background,
                    **{f'mask_{w:x}': g for w, g in self.by_mask.items()}}
        return {'foreground': self.foreground, 'background': self.background}

    def _mask(self, domain, value, group=None):
        group = group or self.background
        controls = f'L3:{domain}={value:x}\n'
        priority = self.mask_priorities.get(value)
        if priority is not None:
            controls += f'L3PRI:{domain}={priority}\n'
        (group / 'schemata').write_text(controls)
        if l3_masks(group)[domain] != value:
            raise RuntimeError(f'MPAM L3 mask readback failed on domain {domain}')
        if priority is not None and l3_masks(group, 'L3PRI')[domain] != priority:
            raise RuntimeError(f'MPAM L3 priority readback failed on domain {domain}')
        self._event('mask', domain=domain, group=group.name, mask=hex(value), ways=value.bit_count(),
                    l3_priority=priority)

    def _effective(self, masks):
        # Different active classes cannot be isolated within one VM.
        distinct = set(masks)
        if not distinct:
            return self.default_mask
        return distinct.pop() if len(distinct) == 1 else 0

    def _assign_mask(self, key, mask):
        group = self.by_mask.get(mask, self.background)
        domain = self.vms[key][0]
        if mask and (group, domain) not in self.initialized:
            self._mask(domain, mask, group)
            self.initialized.add((group, domain))
        self._move(key, group)

    def _move(self, key, group):
        domain, tids, leaf = self.vms[key]
        if not set(tids) <= set(map(int, (leaf / 'cgroup.threads').read_text().split())):
            raise RuntimeError(f'MPAM vCPUs no longer belong to {leaf}')
        for tid in tids:
            (group / 'tasks').write_text(f'{tid}\n')
        # Reading tasks walks the system task list. Check the first assignment
        # per group/domain, then rely on synchronous resctrl write errors.
        if (group, domain) not in self.checked:
            if not set(tids) <= set(map(int, (group / 'tasks').read_text().split())):
                raise RuntimeError(f'MPAM task membership check failed for {group}')
            self.checked.add((group, domain))
            self._event('verified', domain=domain, group=group.name, tids=tids)

    def attach(self, index, role, cpus, threads, leaf):
        domain = cache_domain(cpus)
        key = index, role
        with self.lock:
            if self.stopped:
                return
            if domain not in self.full or not threads:
                raise RuntimeError(f'No MPAM L3 or vCPUs for {key} in domain {domain}')
            self.vms[key] = domain, tuple(tid for tid, _ in threads), leaf
            if self.tool_masks:
                self._assign_mask(key, self._effective(self.requests.get(key, {}).values()))
            else:
                self._move(key, self.foreground if self.active[key] else self.background)
            self.events['attach_' + role] += 1

    def acquire(self, index, execution_id, command):
        from clawbox.tuning.clawtune import shell_command_heads
        head = (mapped_head(command, self.tool_masks) if self.tool_masks else
                next((h for h in shell_command_heads(command) if h in self.heads), None))
        key = index, 'tool'
        with self.lock:
            if self.stopped or execution_id in self.calls:
                raise RuntimeError(f'Invalid MPAM acquisition: {execution_id}')
            domain = self.vms[key][0]
            if self.min_recent_calls:
                self.recent[domain].append(monotonic())
            if head is None:
                current = self._effective(self.requests.get(key, {}).values()) if self.tool_masks else None
                return self._event('ordinary', execution_id=execution_id, domain=domain,
                                   **({'mask': hex(current or self.full[domain])} if self.tool_masks else {}),
                                   shared=bool(self.active[key]), release_required=False)
            if self.tool_masks:
                pending = self.requests.setdefault(key, {})
                previous = self._effective(pending.values())
                requested = select_mask(index, head, self.tool_masks[head])
                selected = self.default_mask if self.defer_seconds else requested
                effective = self._effective([*pending.values(), selected])
                if effective != previous:
                    self._assign_mask(key, effective)
                pending[execution_id] = selected
                if len(pending) == 1:
                    self.busy[domain] += 1
                self.calls[execution_id] = key
                self.active[key] += 1
                if self.defer_seconds:
                    self.deferred[execution_id] = (monotonic(), head, requested)
                return self._event('defer' if self.defer_seconds else 'assign',
                                   execution_id=execution_id, domain=domain, head=head,
                                   session_index=index,
                                   l3_priority=self.mask_priorities.get(effective),
                                   requested_mask=hex(requested), mask=hex(effective or self.full[domain]),
                                   ways=(effective or self.full[domain]).bit_count(),
                                   active_vms=self.busy[domain], release_required=True)
            if not self.active[key]:
                if not self.busy[domain]:
                    self._mask(domain, self.limited)
                self._move(key, self.foreground)
                self.busy[domain] += 1
            self.calls[execution_id] = key
            self.active[key] += 1
            return self._event('protect', execution_id=execution_id, domain=domain,
                               head=head, active_vms=self.busy[domain], release_required=True)

    def release(self, execution_id, *, if_assigned=False):
        with self.lock:
            if (self.stopped or if_assigned) and execution_id not in self.calls:
                return
            key = self.calls.pop(execution_id)
            self.deferred.pop(execution_id, None)
            domain = self.vms[key][0]
            self.active[key] -= 1
            if self.tool_masks:
                pending = self.requests[key]
                previous = self._effective(pending.values())
                del pending[execution_id]
                effective = self._effective(pending.values())
                if effective != previous and not self.stopped:
                    self._assign_mask(key, effective)
                if not pending:
                    del self.requests[key]
                    self.busy[domain] -= 1
                return self._event('release', execution_id=execution_id, domain=domain,
                                   mask=hex(effective or self.full[domain]), ways=(effective or self.full[domain]).bit_count())
            if not self.active[key] and not self.stopped:
                self._move(key, self.background)
                self.busy[domain] -= 1
                if not self.busy[domain]:
                    self._mask(domain, self.full[domain])
            return self._event('release', execution_id=execution_id, domain=domain)

    def _update_deferred(self, now):
        # Count new execs in the same L3, including those without a mask rule.
        # Hysteresis avoids moving every long-running VM on a single arrival.
        for domain, starts in self.recent.items():
            while starts and starts[0] <= now - self.defer_seconds:
                starts.popleft()
            if len(starts) >= self.min_recent_calls:
                self.dense.add(domain)
            elif 2 * len(starts) < self.min_recent_calls:
                self.dense.discard(domain)
        changes = []
        for eid, (start, head, requested) in self.deferred.items():
            if now - start < self.defer_seconds:
                continue
            key = self.calls[eid]
            domain = self.vms[key][0]
            pending = self.requests[key]
            apply = not self.min_recent_calls or domain in self.dense
            selected = requested if apply else self.default_mask
            if pending[eid] == selected:
                continue
            previous = self._effective(pending.values())
            pending[eid] = selected
            effective = self._effective(pending.values())
            if effective != previous:
                self._assign_mask(key, effective)
            mask = effective or self.full[domain]
            changes.append(self._event('assign' if apply else 'relax', execution_id=eid,
                                       session_index=key[0], domain=domain, head=head,
                                       age_seconds=now-start, recent_calls=len(self.recent.get(domain, ())),
                                       requested_mask=hex(requested), mask=hex(mask), ways=mask.bit_count(),
                                       l3_priority=self.mask_priorities.get(effective)))
        return changes

    def sample(self):
        # A hardware counter read may take milliseconds. Snapshot the active
        # domains first and allow VM assignment while reading the counters.
        with self.lock:
            if self.stopped:
                return []
            now = monotonic()
            rows = self._update_deferred(now) if self.defer_seconds else []
            active = [(d, n) for d, n in self.busy.items() if n]
            if not active or now < self.next_sample:
                return rows
            self.next_sample = now + self.occupancy_interval
        for domain, count in active:
            occupancy = {}
            for name, group in self._groups().items():
                path = group / 'mon_data' / f'mon_L3_{domain:02d}' / 'llc_occupancy'
                if path.exists():
                    value = path.read_text().strip()
                    occupancy[name] = int(value) if value.isdigit() else None
            with self.lock:
                if self.stopped:
                    break
                rows.append(self._event('sample', domain=domain, active_vms=count,
                                        occupancy_bytes=occupancy))
        return rows

    def active_ids(self):
        with self.lock:
            return tuple(sorted(self.calls))

    def stop(self, cancel):
        with self.lock:
            self.stopped = True
            if cancel and self.calls:
                self._event('cancel', executions=sorted(self.calls))
                self.calls.clear()
                self.deferred.clear()

    def close(self):
        with self.lock:
            self.stopped = True
            while self.groups:
                self.groups[-1].rmdir()
                self.groups.pop()

    def summary(self):
        return dict(mode='mpam', background_ways=None if self.tool_masks else self.ways,
                    protected_heads=() if self.tool_masks else self.heads, tool_masks=self.tool_masks,
                    full_masks=self.full, mask_priorities=self.mask_priorities,
                    defer_seconds=self.defer_seconds, min_recent_calls=self.min_recent_calls,
                    occupancy_interval_seconds=self.occupancy_interval,
                    events=dict(self.events))


class ClassDurationPartition(CachePartition):
    """Family/duration allocation, optionally isolating short and long calls."""

    def __init__(self, prefix, policy, emit, root=Path('/sys/fs/resctrl'), *, occupancy_interval=0):
        from .spec import MpamClassPolicy
        self.policy = MpamClassPolicy.model_validate(policy)
        masks = {f'class_{c.name}_{band}': self._requested_mask([c], band)
                 for c in self.policy.classes for band in range(3)}
        super().__init__(prefix, 1, (), emit, root, tool_masks=masks,
                         occupancy_interval=occupancy_interval)
        self.decisions = {}

    def _requested_mask(self, rules, band):
        mask = (1 << max(c.ways[band] for c in rules)) - 1
        if self.policy.layout == 'short_isolated' and band:
            mask <<= self.policy.classes[0].ways[0]
        return mask

    def start(self):
        if self.policy.layout == 'short_isolated':
            path = self.root / 'info/L3/cbm_mask'
            if path.is_file():
                short, long, _ = self.policy.classes[0].ways
                if int(path.read_text(), 16) != (1 << (short + long)) - 1:
                    raise ValueError('short_isolated short + long ways must exactly cover the hardware L3 mask')
        super().start()

    def _effective(self, masks):
        values = list(masks)
        if self.policy.layout == 'short_isolated':
            # Different partitions cannot isolate calls sharing the same vCPU threads.
            # Use full width until only one class remains.
            return values[0] if values and len(set(values)) == 1 else 0
        return max(values) if values and 0 not in values else 0

    def _band(self, seconds):
        return (0 if seconds < self.policy.short_seconds else
                1 if seconds < self.policy.long_seconds else 2)

    def acquire(self, index, execution_id, command, *, duration):
        rules = classify_command(command, self.policy)
        seconds = duration['predicted_duration_seconds']
        if seconds is not None and (isinstance(seconds, bool) or not isinstance(seconds, (int, float))
                                    or not math.isfinite(seconds) or seconds < 0):
            raise ValueError('MPAM requires a finite nonnegative duration prediction')
        band = self._band(seconds) if seconds is not None else None
        requested = self._requested_mask(rules, band) if rules and band is not None else 0
        reason = ('unknown_class' if not rules else 'prediction_unavailable' if band is None
                  else 'class_and_duration')
        key = index, 'tool'
        with self.lock:
            if self.stopped or execution_id in self.calls:
                raise RuntimeError(f'Invalid MPAM acquisition: {execution_id}')
            domain = self.vms[key][0]
            pending = self.requests.setdefault(key, {})
            previous = self._effective(pending.values())
            effective = self._effective([*pending.values(), requested])
            if effective != previous:
                self._assign_mask(key, effective)
            pending[execution_id] = requested
            if len(pending) == 1:
                self.busy[domain] += 1
            self.calls[execution_id] = key
            self.active[key] += 1
            self.decisions[execution_id] = (monotonic(), rules, seconds)
            return self._event('assign', execution_id=execution_id, session_index=index, domain=domain,
                               classes=[c.name for c in rules] if rules else [], reason=reason,
                               duration_band=('short', 'medium', 'long')[band] if band is not None else None,
                               requested_mask=hex(requested or self.full[domain]),
                               mask=hex(effective or self.full[domain]),
                               ways=(effective or self.full[domain]).bit_count(),
                               release_required=True, **duration)

    def release(self, execution_id, *, if_assigned=False):
        with self.lock:
            row = super().release(execution_id, if_assigned=if_assigned)
            self.decisions.pop(execution_id, None)
            return row

    def sample(self):
        rows = []
        with self.lock:
            if self.stopped:
                return rows
            now = monotonic()
            for eid, (start, rules, seconds) in self.decisions.items():
                if not rules or seconds is None:
                    continue
                key = self.calls[eid]
                pending = self.requests[key]
                age = now - start
                band = self._band(max(seconds, age))
                requested = self._requested_mask(rules, band)
                if pending[eid] == requested:
                    continue
                previous = self._effective(pending.values())
                effective = self._effective([v for k, v in pending.items() if k != eid] + [requested])
                if effective != previous:
                    self._assign_mask(key, effective)
                pending[eid] = requested
                domain = self.vms[key][0]
                rows.append(self._event('promote', execution_id=eid, session_index=key[0], domain=domain,
                                        classes=[c.name for c in rules], reason='elapsed_duration',
                                        age_seconds=age, duration_band=('short', 'medium', 'long')[band],
                                        requested_mask=hex(requested), mask=hex(effective or self.full[domain]),
                                        ways=(effective or self.full[domain]).bit_count()))
        return rows + super().sample()

    def stop(self, cancel):
        with self.lock:
            super().stop(cancel)
            if cancel:
                self.decisions.clear()

    def summary(self):
        return dict(mode='mpam', strategy=('duration_isolation_v1' if self.policy.layout == 'short_isolated' else 'class_duration_v1'),
                    class_policy=self.policy.model_dump(), full_masks=self.full,
                    concurrent_calls=('mixed_partitions_or_unknown_full' if self.policy.layout == 'short_isolated'
                                      else 'largest_request_unknown_full'),
                    occupancy_interval_seconds=self.occupancy_interval, events=dict(self.events))
