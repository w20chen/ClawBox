"""Accelerate two value-only loops while retaining the installed worker's lookup algorithm.

The candidate keys are built natively in the master's fixed-width layout and the existence statuses are read
natively, so no per-key Python object is made. No store query is cached or omitted. The native coordinator and tail-boundary
logic run unchanged. The logic fingerprints fail closed on an unreviewed SDK.
"""
from __future__ import annotations

import ast
import copy
import functools
import hashlib
import inspect
import linecache
import sys
from pathlib import Path
import textwrap
from collections.abc import Sequence

# Fingerprints use the required execution interpreter's Python 3.12 AST schema.
LOOKUP_LOGIC_SHA = '9f16654af7f03fbe8a89e9940524238f61d47f212aa897f9f95312d6a6b62b62'
KEY_FORMAT_SHA = '272874079e0745c3e3cc0763cbf50afa2abc5c90b42d4ca36b03ff087a68f99c'
_HELPER_SOURCE = Path(__file__).read_text()
_info: dict | None = None
_source = ''


def _candidates(prefixes: Sequence[Sequence[str] | None], block_hashes: Sequence[bytes], units: int):
    """The candidate keys, packed in the master's key layout (the store passes them on unchanged), and the
    (group, hash) of each candidate."""
    from serving_sim.native import lib
    from serving_sim.engine.kv_pool.mooncake import KEYLEN
    return lib.lookup_candidates(prefixes, block_hashes, units, KEYLEN)


def _existing(meta, prefixes: Sequence[Sequence[str]], status) -> set[tuple[int, bytes]]:
    """exists_set from the master's status buffer; `meta` already holds each group's namespace count."""
    from serving_sim.native import lib
    return lib.lookup_existing(meta, status)


def _logic_sha(node: ast.FunctionDef) -> str:
    node = copy.deepcopy(node)
    if (node.body and isinstance(node.body[0], ast.Expr) and isinstance(node.body[0].value, ast.Constant)
            and isinstance(node.body[0].value.value, str)):
        node.body.pop(0)
    return hashlib.sha256(ast.dump(node, include_attributes=False).encode()).hexdigest()


def _function(source: str) -> ast.FunctionDef:
    tree = ast.parse(textwrap.dedent(source))
    if len(tree.body) != 1 or not isinstance(tree.body[0], ast.FunctionDef):
        raise RuntimeError('expected one installed function')
    return tree.body[0]


def _transform(source: str) -> str:
    node = _function(source)
    if _logic_sha(node) != LOOKUP_LOGIC_SHA:
        raise RuntimeError('unreviewed Mooncake worker lookup logic')
    candidates = [i for i, stmt in enumerate(node.body) if isinstance(stmt, ast.For)
                  and isinstance(stmt.iter, ast.Call) and isinstance(stmt.iter.func, ast.Name)
                  and stmt.iter.func.id == 'enumerate' and isinstance(stmt.iter.args[0], ast.Attribute)
                  and stmt.iter.args[0].attr == 'token_dbs']
    if len(candidates) != 1:
        raise RuntimeError('candidate-key loop anchor differs')
    index = candidates[0]
    replacement = ast.parse('''if fine_grained:
    candidate_keys, candidate_meta = __sim_lookup_candidates__(
        [self._lookup_key_prefixes[i] if self._kv_cache_groups[i].kv_cache_spec.prefix_cacheable else None
         for i in range(len(self.token_dbs))], block_hashes,
        min(len(block_hashes), token_len // self.hash_block_size))
else:
    pass
''').body[0]
    replacement.orelse = [node.body[index]]
    node.body[index] = replacement
    existing = [i for i, stmt in enumerate(node.body) if isinstance(stmt, ast.For)
                and isinstance(stmt.iter, ast.Name) and stmt.iter.id == 'candidate_meta']
    if len(existing) != 1:
        raise RuntimeError('exists-set loop anchor differs')
    index = existing[0]
    prior = node.body[index-2:index+1]
    if (len(prior) != 3 or not isinstance(prior[0], ast.Assign) or not isinstance(prior[1], ast.Assign)
            or not isinstance(prior[0].targets[0], ast.Name) or prior[0].targets[0].id != 'exists_set'
            or not isinstance(prior[1].targets[0], ast.Name) or prior[1].targets[0].id != 'pos'):
        raise RuntimeError('exists-set initialization anchor differs')
    replacement = ast.parse('''if fine_grained:
    exists_set = __sim_lookup_existing__(candidate_meta, self._lookup_key_prefixes, res)
else:
    pass
''').body[0]
    replacement.orelse = prior
    node.body[index-2:index+1] = [replacement]
    tree = ast.fix_missing_locations(ast.Module(body=[node], type_ignores=[]))
    return ast.unparse(tree)+'\n'


def install_lookup() -> None:
    """Replace only reviewed pure materialization loops in the in-process SDK method."""
    global _info, _source
    from vllm.distributed.kv_transfer.kv_connector.v1.mooncake.store.worker import MooncakeStoreWorker
    from vllm.distributed.kv_transfer.kv_connector.v1.mooncake.store.data import PoolKey
    original = MooncakeStoreWorker.lookup
    if getattr(original, '_sim_lookup_loops', False):
        return
    if _logic_sha(_function(inspect.getsource(PoolKey.build_key_string))) != KEY_FORMAT_SHA:
        raise RuntimeError('unreviewed Mooncake pool-key format')
    _source = _transform(inspect.getsource(original))
    namespace = original.__globals__
    namespace['__sim_lookup_candidates__'] = _candidates
    namespace['__sim_lookup_existing__'] = _existing
    filename = '<serving_sim.lookup_loops>'
    linecache.cache[filename] = (len(_source), None, _source.splitlines(True), filename)
    local = {}
    exec(compile(_source, filename, 'exec'), namespace, local)
    replacement = functools.update_wrapper(local['lookup'], original)
    replacement._sim_lookup_loops = True
    MooncakeStoreWorker.lookup = replacement
    _info = dict(lookup_logic_sha256=LOOKUP_LOGIC_SHA, key_format_sha256=KEY_FORMAT_SHA,
                 scope='fine-grained key materialization/existence folding only; native RPC/coordinator unchanged',
                 python=sys.version, helper_sha256=hashlib.sha256(_HELPER_SOURCE.encode()).hexdigest())


def runtime_info() -> dict:
    """Identity of the installed execution patch, separate from scientific validity."""
    if _info is None:
        raise RuntimeError('lookup acceleration was not installed')
    return dict(_info)


def runtime_source() -> str:
    return _source


def runtime_helper_source() -> str:
    return _HELPER_SOURCE
