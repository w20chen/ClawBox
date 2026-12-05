"""Native scheduler configuration; topology.py is the public configuration entry point."""
from __future__ import annotations


from serving_sim.engine.engine_real import SUPPORTED as SUPPORTED_REAL
from serving_sim.engine.stack import Stack
from serving_sim.engine.stack import load_stack

ENGINE_LIMITS = ('max_model_len', 'max_num_batched_tokens', 'max_num_seqs')


def resolve_layout(stack: Stack, layout: list[dict]) -> list[dict]:
    """Complete engine settings from measured stack values, without changing overrides."""
    d = stack.descriptor
    base = dict(model=d['model'], engine_version='0.31.0', kv_dtype=d['kv_dtype'], block=d['block_size'],
                kv_bytes_per_token=d['kv_bytes_per_token'], **{k: d[k] for k in ENGINE_LIMITS},
                hbm_blocks=stack.memory.get('hbm_blocks'), tier_blocks=0, nixl=False, overlays=[], kv_pool=None)
    hybrid = d.get('cache_layout') == 'hybrid'
    if hybrid:
        base.update(cache_layout='hybrid', model_revision=d['model_revision'], hbm_bytes=None,
                    cpu_tier_bytes=0, physical_layout=d['physical_layout'])
    out = []
    for e in layout:
        if e.get('role') not in ('A', 'P', 'D'):
            raise ValueError(f'cards.role={e.get("role")!r}: expected A, P or D')
        unknown = set(e) - set(base) - {'role', 'node', 'stack', 'tp', 'tier_fallback', 'mtp_k', 'prefix_match_unit',
                                        'mamba_shared_prefix_checkpoint', 'pool_group_semantics', 'pool_write_policy'}
        if unknown:
            raise ValueError(f'cards: unknown fields {sorted(unknown)}')
        if e.get('pool_write_policy', 'write_through') not in ('write_through', 'write_back', 'write_ahead'):
            raise ValueError(f'cards.pool_write_policy={e["pool_write_policy"]!r}')
        if e.get('pool_write_policy') in ('write_back', 'write_ahead') and e.get('kv_pool') != 'mooncake':
            raise ValueError('write_back/write_ahead requires the Mooncake pool')
        if e.get('pool_write_policy') in ('write_back', 'write_ahead') and not hybrid:
            raise ValueError('write_back/write_ahead requires the hybrid card adapter')
        if e.get('mamba_shared_prefix_checkpoint') and not hybrid:
            raise ValueError('mamba_shared_prefix_checkpoint requires the hybrid card adapter')
        if e.get('tp', 1) != 1:
            raise ValueError('cards.tp: only TP=1 has an implementation')
        if hybrid:
            # Physical role A uses the same layout as the unmeasured tier-enabled A path.
            # a tier-enabled A card has its own measured budget ('T') when the stack measured one
            roles = stack.memory['roles']
            role = 'T' if e['role'] == 'A' and e.get('cpu_tier_bytes', 0) and 'T' in roles else e['role']
            facts = roles[role]
            if facts['physical_layout'] != base['physical_layout']:
                raise ValueError('cards.physical_layout conflicts with native cache layout')
            base['hbm_bytes'] = facts['hbm_bytes']
        out.append({**base, **e})
    return out


def run_stack(cfg: dict) -> Stack:
    return load_stack(cfg['stack'], SUPPORTED_REAL)


def load_params(cfg: dict) -> dict:
    p = run_stack(cfg).params(cfg['step_form'], cfg.get('params_override'))
    if cfg.get('tier_fallback'):
        p.update(cfg['tier_fallback'])
    return p
