"""One public configuration path for the three comparable GPU scheduling arms."""
from __future__ import annotations

import hashlib
from pathlib import Path


POLICIES = ('native', 'continuum', 'thunderagent')


def install_continuum_overlay(
    cfg: dict, profile: Path, *, retention_only: bool = False,
) -> dict:
    """Attach Continuum per card, optionally retaining only its KV lifetime logic."""
    profile = Path(profile).expanduser().resolve()
    digest = hashlib.sha256(profile.read_bytes()).hexdigest()
    overlay = 'continuum-retention' if retention_only else 'continuum'
    for card in cfg['layout']:
        if overlay not in card['overlays']:
            card['overlays'] = [*card['overlays'], overlay]
        card['continuum_profile'] = str(profile)
        card['continuum_profile_sha256'] = digest
    return dict(profile=str(profile), profile_sha256=digest, mode='prefill',
                retention_only=retention_only)


def configure_policy(cfg: dict, name: str, continuum_profile: Path | None = None) -> None:
    if name not in POLICIES:
        raise ValueError(f"scheduling_policy must be one of {POLICIES}")
    if name == 'continuum' and continuum_profile is None:
        raise ValueError('continuum requires --continuum-profile')
    if name != 'continuum' and continuum_profile is not None:
        raise ValueError('--continuum-profile is only valid with continuum')

    cfg['scheduling_policy'] = name
    cfg['router_policy'] = 'kv'
    receipt = dict(name=name)
    if name == 'thunderagent':
        if cfg.get('router') != 'dynamo' or {card['role'] for card in cfg['layout']} != {'A'}:
            raise ValueError('thunderagent requires a Dynamo-routed aggregated A-card topology')
        policy = Path(__file__).resolve().parents[1] / 'routers' / 'dynamo_thunderagent.yaml'
        digest = hashlib.sha256(policy.read_bytes()).hexdigest()
        cfg['router_policy'] = 'thunderagent'
        cfg['session_affinity_ttl_s'] = 1800
        cfg['topology']['router']['affinity_s'] = 1800
        receipt.update(implementation='Dynamo d66ae1a native plugin', policy_yaml=str(policy),
                       policy_yaml_sha256=digest, session_affinity_ttl_s=1800)
    elif name == 'continuum':
        if {card['role'] for card in cfg['layout']} != {'A'}:
            raise ValueError('continuum requires aggregated A-role cards')
        overlay = install_continuum_overlay(cfg, continuum_profile)
        receipt.update(implementation='Continuum 316a587 policy plus paper TTL estimator',
                       **overlay)
    else:
        receipt['implementation'] = 'native vLLM 0.31 scheduler and Dynamo KV router'
    cfg['policy'] = receipt
    cfg['validity']['scheduling_policy'] = name
