"""Topology expansion and explicit provenance for best-effort cluster predictions."""
from __future__ import annotations

import copy
import json
import re
from pathlib import Path

from serving_sim.engine.stack import load_stack
from serving_sim.engine.engine_real import DECODE_TIME_SWITCHES, SUPPORTED
from serving_sim.engine.config import resolve_layout


def expand(value: str | dict, stack: str = 'qwen3-32b', cpu_tier_gib: float = 0) -> dict:
    """Expand N×cards shorthand; explicit card values override stack defaults."""
    if isinstance(value, str):
        m = re.fullmatch(r'(?:(\d+)x)?(\d+A|\d+P\d+D)', value)
        if not m:
            raise ValueError('topology: use 8A, 3P5D, 2x8A or an explicit object')
        nodes = int(m[1] or 1)
        shape = m[2]
        if shape.endswith('A'):
            roles = ['A'] * int(shape[:-1])
        else:
            p, d = re.fullmatch(r'(\d+)P(\d+)D', shape).groups()
            roles = ['P'] * int(p) + ['D'] * int(d)
        value = dict(nodes=nodes, cards=[dict(node=n, role=role, stack=stack, cpu_tier_gib=cpu_tier_gib)
                                        for n in range(nodes) for role in roles])
    spec = copy.deepcopy(value)
    stack = spec.pop('stack', stack)
    cpu_tier_gib = spec.pop('cpu_tier_gib', cpu_tier_gib)
    defaults = spec.pop('card_defaults', {})
    if 'shortcut' in spec:
        if 'cards' in spec:
            raise ValueError('topology: shortcut and explicit cards cannot be combined')
        base = expand(spec.pop('shortcut'), stack, cpu_tier_gib)
        base['cards'] = [{**c, **defaults} for c in base['cards']]
        base.update(spec)
        spec = base
    else:
        spec['cards'] = [{**defaults, **c} for c in spec.get('cards', [])]
    unknown = set(spec) - {'nodes', 'cards', 'links', 'router', 'client', 'kv_pool'}
    if unknown:
        raise ValueError(f'topology: unsupported fields {sorted(unknown)}')
    spec.setdefault('nodes', 1)
    if not spec.get('cards'):
        raise ValueError('topology.cards: at least one card is required')
    for c in spec['cards']:
        c.setdefault('node', 0)
        c.setdefault('stack', stack)
        c.setdefault('cpu_tier_gib', cpu_tier_gib)
    spec.setdefault('links', {})
    spec.setdefault('router', {})
    spec.setdefault('client', {})
    return spec


PREFIX_MATCH_UNIT = 64                           # divides the 1,600-token hybrid block; standard baseline since 2026-11-11
SHARED_PREFIX_SWITCH = 'mamba_shared_prefix_checkpoint'   # standard baseline since 2026-11-16


def standard(shortcut: str = '8A') -> dict:
    """The standard deployment for a shortcut: Qwen3.6-27B FP8 (stack qwen36-r2) with MTP k=2 on every card, prefix
    cache hits at 64-token boundaries (vLLM's prefix_match_unit; unset, hits land on the 1,600-token hybrid block),
    a GDN state checkpointed where a request's prefix shared with another request ends (vLLM's
    enable_mamba_shared_prefix_checkpoint; unset, the chunk stops at the last 1,600-token boundary before it), a
    52 GiB CPU KV tier per card pooled into one Mooncake Store shared by all cards, and Dynamo's soft session
    affinity of 1800 s. The checkpoint is turned off by the run switch mamba_shared_prefix_checkpoint false
    (configure); turning any other of these off takes an explicit topology file."""
    spec = expand(shortcut, 'qwen36-r2', 52)
    spec['kv_pool'] = 'mooncake'
    for c in spec['cards']:
        c['mtp_k'] = 2
        c['prefix_match_unit'] = PREFIX_MATCH_UNIT
        c[SHARED_PREFIX_SWITCH] = True
    spec['router'] = dict(affinity_s=1800)
    return spec


def read(path: Path) -> dict:
    if path.suffix.lower() in ('.yaml', '.yml'):
        import yaml
        return expand(yaml.safe_load(path.read_text()))
    return expand(json.loads(path.read_text()))


def warn(validity: dict, message: str) -> None:
    if message not in validity['warnings']:
        validity['warnings'].append(message)





def configure(spec: dict, **overrides) -> dict:
    """Resolve every card/link, preserving measured numerical defaults exactly."""
    if set(overrides) & {'placement', 'pool_lookup_probe'}:
        raise ValueError('experimental placement options are not part of the simulator release')
    spec = expand(spec)
    if type(spec['nodes']) is not int or spec['nodes'] < 1:
        raise ValueError('topology.nodes: expected positive integer')
    validity = dict(cards=[], links=[], warnings=[], prediction=True)
    layout = []
    for i, c in enumerate(spec['cards']):
        if not 0 <= c['node'] < spec['nodes']:
            raise ValueError(f'cards[{i}].node: outside topology.nodes')
        st = load_stack(c['stack'], SUPPORTED)
        d = st.descriptor
        if c.get('role') not in ('A', 'P', 'D'):
            raise ValueError(f'cards[{i}].role: expected A, P or D')
        fixed = dict(model=d['model'], engine_version='0.31.0', kv_dtype=d['kv_dtype'],
                     kv_bytes_per_token=d['kv_bytes_per_token'], nixl=c['role'] in ('P', 'D'), overlays=[])
        for field, expected in fixed.items():
            if field in c and c[field] != expected:
                raise ValueError(f'cards[{i}].{field}: this stack/native path requires {expected!r}')
        if 'tier_fallback' in c:
            raise ValueError(f'cards[{i}].tier_fallback: internal field; use links.cpu_tier')
        if d.get('cache_layout') == 'hybrid':
            if c.get('block', d['block_size']) != d['block_size'] or c.get('hbm_blocks') is not None:
                raise ValueError(f'cards[{i}]: hybrid block geometry is fixed; KV capacity uses hbm_bytes')
        tier = c['cpu_tier_gib']
        if tier < 0:
            raise ValueError(f'cards[{i}].cpu_tier_gib: must be nonnegative')
        e = {k: v for k, v in c.items() if k != 'cpu_tier_gib'}
        hybrid = st.descriptor.get('cache_layout') == 'hybrid'
        if 'mtp_k' in e:                             # MTP: vLLM refuses the default max_num_seqs (engine/hybrid.py)
            from serving_sim.engine.hybrid import MTP_MAX_NUM_SEQS
            if not hybrid:
                raise ValueError(f'cards[{i}].mtp_k: MTP is measured on the hybrid stack only')
            e.setdefault('max_num_seqs', MTP_MAX_NUM_SEQS)
        if spec.get('kv_pool') is not None:
            if spec['kv_pool'] != 'mooncake' or not tier:
                raise ValueError(f"kv_pool: 'mooncake' pools every card's CPU tier; cards[{i}] needs cpu_tier_gib > 0")
            e['kv_pool'] = 'mooncake'
        if hybrid:
            e['cpu_tier_bytes'] = int(tier * 2**30)
        else:
            e['tier_blocks'] = int(tier * 2**30) // (st.descriptor['block_size'] * st.descriptor['kv_bytes_per_token'])
        for field in ('tier_blocks', 'cpu_tier_bytes'):
            if field in c and c[field] != e.get(field):
                raise ValueError(f'cards[{i}].{field}: derived from cpu_tier_gib; do not supply conflicting units')
        e['nixl'] = c['role'] in ('P', 'D')
        e = resolve_layout(st, [e])[0]
        for field in ('max_model_len', 'max_num_batched_tokens', 'max_num_seqs', 'block'):
            if type(e[field]) is not int or e[field] <= 0:
                raise ValueError(f'cards[{i}].{field}: expected a positive integer')
        layout.append(e)
        facts = dict(card=i, node=c['node'], stack=st.stack_id,
                     step=dict(kind='measured', source=f'{st.stack_id}:step', cost_engine=st.descriptor['engine_version']),
                     kv=dict(kind='assumed' if any(k in c for k in ('hbm_blocks', 'hbm_bytes')) else 'measured',
                             source='card override' if any(k in c for k in ('hbm_blocks', 'hbm_bytes')) else f'{st.stack_id}:memory'),
                     tier=dict(kind='measured' if not tier or st.tier else 'assumed', source=f'{st.stack_id}:tier'))
        facts['settings'] = {}
        for field in ('max_model_len', 'max_num_batched_tokens', 'max_num_seqs', 'block'):
            measured = d['block_size'] if field == 'block' else d[field]
            changed = e[field] != measured
            facts['settings'][field] = dict(value=e[field], measured_value=measured,
                                           kind='assumed' if changed else 'measured',
                                           source='user override' if changed else f'{st.stack_id}:stack.{field}')
            if changed:
                warn(validity, f'card {i}: {field}={e[field]} overrides measured {measured}')
        if tier and not {'tier_store_rate' , 'tier_load_rate'} <= st.tier.keys():
            fallback = load_stack('qwen3-32b', SUPPORTED).tier
            facts['tier'] = dict(kind='assumed', source='qwen3-32b:tier', rule='latency + physical bytes / measured bandwidth')
            e['tier_fallback'] = dict(fallback)
            warn(validity, f'card {i}: CPU tier has no own measurement; use qwen3-32b physical-byte bandwidth and latency')
        if e['max_model_len'] > st.descriptor['max_model_len']:
            facts['step'] = dict(facts['step'], kind='extrapolated', rule='fitted-form extension beyond context calibration')
            warn(validity, f'card {i}: context above {st.descriptor["max_model_len"]}; extrapolate fitted step form')
        validity['cards'].append(facts)
    if SHARED_PREFIX_SWITCH in overrides:          # run switch: every card (hybrid.py checks it takes effect)
        for i, e in enumerate(layout):
            if e.get('cache_layout') != 'hybrid':
                raise ValueError(f'{SHARED_PREFIX_SWITCH}: cards[{i}] is not a hybrid card')
            e[SHARED_PREFIX_SWITCH] = bool(overrides[SHARED_PREFIX_SWITCH])
    knobs = {k: overrides[k] for k in DECODE_TIME_SWITCHES if overrides.get(k) is not None}
    if len(knobs) > 1:
        raise ValueError(f'{" and ".join(knobs)} are mutually exclusive')
    for k, value in knobs.items():                 # run switch (engine_real SWITCHES): non-physical step time
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 < value < float('inf'):
            raise ValueError(f'{k}: expected a finite number > 0')
        validity['non_physical'] = {k: value}
        warn(validity, f'{k}={value}: non-physical decode step time (engine_real SWITCHES); not a hardware prediction')
    if {e['node'] for e in layout} != set(range(spec['nodes'])):
        raise ValueError('topology.nodes: each declared node must contain at least one card')
    if len({e['block'] for e in layout}) != 1:
        raise ValueError('cards.block: one router requires one block size')
    roles = {e['role'] for e in layout}
    if roles != {'A'} and roles != {'P', 'D'}:
        raise ValueError('cards.role: use A cards or both P and D cards')
    st = load_stack(layout[0]['stack'], SUPPORTED)
    rate = st.transfer['nixl_rate']['bytes_per_s']
    lat = st.transfer.get('nixl_lat_s', {}).get('seconds', .001)
    intra = dict(bandwidth_bytes_s=rate, latency_s=lat)
    intra.update(spec['links'].get('intra_node', {}))
    inter = dict(intra)
    inter.update(spec['links'].get('inter_node', {}))
    if set(spec['links']) - {'intra_node', 'inter_node', 'cpu_tier'}:
        raise ValueError('links: only intra_node, inter_node and cpu_tier are implemented')
    for kind, link in spec['links'].items():
        if set(link) - {'bandwidth_bytes_s', 'latency_s'}:
            raise ValueError(f'links.{kind}: unsupported fields')
    tier_link = spec['links'].get('cpu_tier')
    for kind, link in (('intra_node', intra), ('inter_node', inter)):
        if link['bandwidth_bytes_s'] <= 0 or link['latency_s'] < 0:
            raise ValueError(f'links.{kind}: bandwidth must be positive and latency nonnegative')
        if kind == 'inter_node' and spec['nodes'] == 1:
            if link != intra:
                raise ValueError('links.inter_node: no inter-node path exists on a single node')
            continue
        measured = dict(bandwidth_bytes_s=rate, latency_s=lat)
        user_changed = any(link[k] != measured[k] for k in measured)
        mooncake_network = kind == 'inter_node' and spec.get('kv_pool') == 'mooncake' and spec['nodes'] > 1
        if roles == {'A'} and user_changed and not mooncake_network:
            raise ValueError(f'links.{kind}: an A-only topology has no P-to-D transfer path')
        assumed = kind == 'inter_node' or user_changed or 'nixl_lat_s' not in st.transfer
        validity['links'].append(dict(link=kind, kind='assumed' if assumed else 'measured',
                                    source='user override' if user_changed else f'{st.stack_id}:transfer',
                                    rule='latency + bytes / bandwidth; FIFO card directions and cross-node NIC directions',
                                    bandwidth_source=f'{st.stack_id}:transfer.nixl_rate' if not user_changed else 'user override',
                                    bandwidth_kind='assumed' if kind == 'inter_node' or user_changed else 'measured',
                                    latency_kind='measured' if 'nixl_lat_s' in st.transfer and not user_changed and kind == 'intra_node' else 'assumed',
                                    latency_source=f'{st.stack_id}:transfer.nixl_lat_s' if 'nixl_lat_s' in st.transfer else 'assumed fixed 1ms',
                                    used=roles == {'P', 'D'} or mooncake_network, **link))
        if assumed and (roles == {'P', 'D'} or mooncake_network):
            warn(validity, f'{kind}: link uses {"user bandwidth/latency" if user_changed else st.stack_id + " bandwidth plus available/default latency"}')
    if tier_link:
        if not any(e['tier_blocks'] or e.get('cpu_tier_bytes') for e in layout):
            raise ValueError('links.cpu_tier: no card has a CPU tier')
        if tier_link['bandwidth_bytes_s'] <= 0 or tier_link.get('latency_s', 0) < 0:
            raise ValueError('links.cpu_tier: invalid bandwidth or latency')
        for e, facts in zip(layout, validity['cards']):
            if e['tier_blocks'] or e.get('cpu_tier_bytes'):
                facts['tier'] = dict(kind='assumed', source='links.cpu_tier user override',
                                     rule='latency + physical bytes / bandwidth')
                e['tier_fallback'] = dict(tier_store_rate=tier_link['bandwidth_bytes_s'], tier_load_rate=tier_link['bandwidth_bytes_s'],
                                          tier_store_lat_s=tier_link.get('latency_s', 0), tier_load_lat_s=tier_link.get('latency_s', 0))
        validity['links'].append(dict(link='cpu_tier', kind='assumed', source='user override', rule='latency + physical bytes / bandwidth', **tier_link))
        warn(validity, 'cpu_tier link: use user bandwidth and latency')
    router = dict(arm='agg' if roles == {'A'} else 'load', local_prefill_threshold=0, affinity_s=0, cd_ratio=.7)
    router.update(spec['router'])
    unknown = set(router) - {'arm', 'local_prefill_threshold', 'affinity_s', 'cd_ratio'}
    if unknown:
        raise ValueError(f'router: unknown fields {sorted(unknown)}')
    if router['cd_ratio'] != .7:
        raise ValueError('router.cd_ratio: only 0.7 is implemented by the pinned native shim')
    allowed_arms = {'agg'} if roles == {'A'} else {'load', 'prefix', 'local'}
    if router['arm'] not in allowed_arms:
        raise ValueError('router.arm contradicts cards.role')
    threshold = router['local_prefill_threshold']
    if type(threshold) is not int or threshold < 0:
        raise ValueError('router.local_prefill_threshold must be a nonnegative integer')
    if router['arm'] != 'local' and threshold != 0:
        raise ValueError('router.local_prefill_threshold: nonzero is implemented only for arm=local')
    affinity = router['affinity_s']
    if not isinstance(affinity, (int,float)) or affinity < 0 or not float(affinity).is_integer():
        raise ValueError('router.affinity_s: native shim requires whole nonnegative seconds')
    if len(layout) == 1 and affinity:
        raise ValueError('router.affinity_s: the single-card direct frontend has no affinity router')
    if spec['nodes'] != 1 or len(layout) != 8 or (roles == {'P', 'D'} and sum(e['role'] == 'P' for e in layout) != 4):
        warn(validity, 'topology card count/node count/split has no end-to-end hardware validation; prediction')
    cfg = dict(stack=st.stack_id, step_form=st.step['selected'], layout=layout, real_engine=True,
               engine_version='0.31.0', dynamo_stack='session', router=None if len(layout) == 1 and roles == {'A'} else 'dynamo',
               pd_arm=router['arm'], cd_threshold=router['local_prefill_threshold'], cd_ratio=router['cd_ratio'],
               session_affinity_ttl_s=router['affinity_s'], kv_pool=spec.get('kv_pool'), nixl_rate=intra['bandwidth_bytes_s'], nixl_lat_s=intra['latency_s'],
               pd_hop_s=st.transfer.get('pd_hop_s', {}).get('seconds', .005),
               concurrency=128, replacements=False, replacement_delay_mean_s=10.0, tool_speed=1.0,
               seed=42, noise_seed=None, client_timeout=False, client_timeout_s=3600.0, arrival='ramp', workload='p128v2',
               links=dict(intra_node=intra, inter_node=inter, **({'cpu_tier': tier_link} if tier_link else {})), validity=validity, topology=spec)
    client_keys = {'workload', 'arrival', 'concurrency', 'replacements', 'replacement_delay_mean_s',
                   'tool_speed', 'seed', 'noise_seed', 'client_timeout', 'client_timeout_s', 'stop_s',
                   'request_signals', 'kv_census_s', 'client_pre_s', 'client_return_s', 'client_call_overhead_s',
                   'session_start_s', 'agent_policy', 'agent_policy_kwargs', 'real_cpu_factor'}
    if set(spec['client']) - client_keys:
        raise ValueError(f'client: unknown fields {sorted(set(spec["client"]) - client_keys)}')
    cfg.update(spec['client'])
    cfg.update(overrides)
    # Save all resolved engine and link values, not only shorthand overrides.
    cfg['topology'] = dict(spec, cards=[dict({k:v for k,v in copy.deepcopy(e).items() if k != 'tier_fallback'}, cpu_tier_gib=c['cpu_tier_gib']) for e,c in zip(layout,spec['cards'])],
                           links=cfg['links'], router=router, client={k: cfg[k] for k in sorted(client_keys) if k in cfg})
    return cfg


def announce(cfg: dict) -> None:
    print(json.dumps(cfg['topology'], indent=2))
    print(f'best-effort: {len(cfg["validity"]["warnings"])} assumptions, see validity.json', flush=True)
