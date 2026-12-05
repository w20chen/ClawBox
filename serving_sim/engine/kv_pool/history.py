"""Pool KV for trace rounds the replay never runs (TraceLab hole calls, tracelab_trace.history_tokens).

When a call with `history_tokens` > 0 is sent, before any router places it, the objects a card's
MooncakeStoreConnector lookup needs for a hit of that many prompt tokens (aligned as the lookup aligns, below the
prompt's last token) are put into the pool: no GPU compute and no put transfer, since they stand for rounds computed
before the call that are absent from the trace. Whichever card the router then picks loads them through the normal
connector path, which charges the load; the master's capacity and eviction apply to them as to any object.

The put is made by the store client of the card that ran the session's previous call (the lowest-index card on node
0 if there is none), so the objects go to that card's node; the master's allocator picks the segment, as for any put
from that client. The call itself is routed as usual and may land on any card.

Not in that card's GPU prefix cache: vLLM 0.31 has no path that creates a cached hybrid prefix without a request.
Full-attention blocks could be hashed into the block pool directly, but align-mode GDN states are cached through
per-request manager state (producer partial tails, boundary-state offloads, MTP speculative blocks), an active decode
span leaves the card's native state unmaterialized, and Dynamo sees device blocks only through KV events published
at the card's steps.

The objects are exactly the native load keys at the hit (load_keys: per-group chunk keys, tail keys and the
Mamba states the load mask keeps) plus, for EAGLE groups, the proof key one lookup margin past the hit, put in prefix
order. A failed put, or objects whose lookup hit differs from the target, stops the run: its hole calls would no
longer replay the trace. `check` refuses at startup a workload with hole calls and no pool.
"""
from __future__ import annotations

SWITCHES = {
    'pool_history_seed': 'Seed the pool with the provider-cached prefix of TraceLab hole calls at send (default '
                         'True; False turns it off)',
}


def load_keys(worker, hashes, hit: int, tails) -> set[str]:
    """The native receive thread's keys at a pool hit of `hit` tokens, including its tail-key override and load
    mask."""
    mask = worker.coord.load_mask(hashes, hit)
    boundaries = {b.group_id: b.num_tokens for b in tails}
    keys = set()
    for group, db in enumerate(worker.token_dbs):
        for start, end, h in db.process_tokens(hit, hashes, 0):
            if not mask[group][start // db.block_size]:
                continue
            if end == hit:
                h = hashes[boundaries[group] // db.hash_block_size - 1]
            keys.add(db.key_for(h))
    return keys


def seed(sim, call) -> None:
    """Put the call's history objects into the pool at its send (module docstring)."""
    from vllm.distributed.kv_transfer.kv_connector.v1.mooncake.store.coordinator import ExternalCachedBlockPool
    from vllm.sampling_params import SamplingParams
    from vllm.v1.kv_cache_interface import FullAttentionSpec, MambaSpec
    from vllm.v1.request import Request
    from serving_sim.engine.kv_pool.mooncake import MooncakeStore
    from serving_sim.workload.call import prompt_tokens
    if not sim.cfg.get('pool_history_seed', True):
        return
    earlier = [c for c in call.session.calls[-2:] if c is not call]
    engine = earlier[-1].engine if earlier else None
    if engine is None:
        engine = min((e for e in sim.engines if e.e.get('node', 0) == 0), key=lambda e: e.idx)
    parts = [p for p in engine.card.parts if isinstance(p, MooncakeStore)]
    if len(parts) != 1:
        raise ValueError('history seeding needs one Mooncake pool connector per card')
    part = parts[0]
    pool, worker = part.pool, part.w
    if worker.enable_group_semantics:
        raise ValueError('history seeding does not set Mooncake group ids')
    history = call.history_tokens
    coord, hbs = worker.coord, worker.hash_block_size
    request = Request(f'history-{call.uid}', prompt_tokens(call.keys(engine.B), call.P, engine.B, call.uid),
                      SamplingParams(max_tokens=1), None, block_hasher=engine.v.hasher)
    hashes = request.block_hashes
    position = {bytes(h): i for i, h in enumerate(hashes)}

    def lookup(identities: set) -> int:
        """worker.lookup's hit over these objects alone."""
        available = ExternalCachedBlockPool(hbs, identities)
        _, got = coord.find_longest_cache_hit(hashes, coord.align_lookup_length(call.P), available)
        if got >= call.P:
            _, got = coord.find_longest_cache_hit(hashes, coord.align_lookup_length(call.P - 1), available)
        return got

    every = {(g, bytes(h)) for g in range(len(worker.token_dbs)) for h in hashes}
    # The history, aligned as the lookup aligns, capped by the longest hit a lookup can return (MTP drops a block).
    hit = min(coord.align_lookup_length(min(history, call.P - 1)), lookup(every))
    pool.st['history_seed_calls'] += 1
    pool.st['history_seed_requested_tokens'] += history
    if hit <= 0:
        return
    keys = set(load_keys(worker, hashes, hit,
                         worker._tail_key_boundaries(hashes, hit, ExternalCachedBlockPool(hbs, every))))
    identity, sizes = {}, []
    for group, db in enumerate(worker.token_dbs):
        identity.update((db.key_for(h), (group, bytes(h))) for h in hashes)
        sizes.append(sum(db.prepare_value_for_block(0)[1]))
        spec = worker._kv_cache_groups[group].kv_cache_spec
        if isinstance(spec, FullAttentionSpec):
            if group in coord.eagle_group_ids:
                margin = hbs if coord.enable_partial_hash_hits and db.block_size > hbs else db.block_size
                keys.add(db.key_for(hashes[min(hit + margin, len(hashes) * hbs) // hbs - 1]))
        elif not isinstance(spec, MambaSpec):
            raise ValueError('history seeding supports full attention and Mamba groups only')
    by_size: dict[int, list[str]] = {}
    for key in sorted(keys, key=lambda k: (position[identity[k][1]], identity[k][0])):   # prefix order
        by_size.setdefault(sizes[identity[key][0]], []).append(key)
    ix = pool.card_ix[engine.engine_id]
    stored = set()
    for size, batch in sorted(by_size.items()):
        code, _ = pool.master.put_start(ix, batch, size)
        alloc = [k for k, c in zip(batch, code) if c == 0]
        end = pool.master.put_end(ix, alloc) if alloc else []
        if any(c < 0 for c in code) or any(c != 0 for c in end):
            raise RuntimeError(f'history seeding: call {call.request_id}: {sum(c < 0 for c in code)} of {len(batch)} '
                               f'puts failed (start {sorted(set(code))}, end {sorted(set(end))}); the pool cannot '
                               'hold this history, so the run is invalid')
        stored.update(batch)
        pool.st['history_seed_objects'] += len(alloc)
        pool.st['history_seed_bytes'] += len(alloc) * size
        pool.st['history_seed_existing_objects'] += sum(1 for c in code if c == 1)
    got = lookup({identity[k] for k in stored})
    if got != hit:
        raise RuntimeError(f'history seeding: call {call.request_id}: seeded objects give a lookup hit of {got}, '
                           f'not {hit}')
    pool.st['history_seed_tokens'] += hit


def check(sim, has_history: bool) -> None:
    """At startup: a workload with hole calls and seeding on needs the Mooncake pool."""
    if has_history and sim.cfg.get('pool_history_seed', True) and getattr(sim, 'kv_pool', None) is None:
        raise ValueError('the workload has TraceLab hole calls and history seeding needs the Mooncake pool; set '
                         'pool_history_seed false to run them without it')
