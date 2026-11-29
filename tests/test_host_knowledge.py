from dataclasses import replace
import json

from clawbox.experiments.knowledge.host import SharedSeed
from clawbox.experiments.knowledge.layers import OverlayMap, SharedSequence
from clawtune_kb.store import create_seed
from tool_resource.runtime_kb import RuntimeToolResourceKB, ClauseResourceKB, CompletedCall, ToolCallQuery
from tool_time.lattice_kb import LatticeTimeKB, LATTICE_TIME_ALGORITHMS
def test_overlay_size_tracks_new_keys_and_overrides_without_rescanning():
    class CountedBase(dict):
        membership_reads = 0

        def __contains__(self, key):
            self.membership_reads += 1
            return super().__contains__(key)

    base = CountedBase({0: 'seed'})
    mapping = OverlayMap(base, {0: 'override', 1: 'new'})
    assert len(mapping) == 2
    for key in range(1, 2000):
        mapping[key] = key
    mapping[0] = 'override again'
    fork = mapping.copy()
    fork[2000] = 'private'
    reads = base.membership_reads
    for _ in range(100):
        assert len(mapping) == 2000
        assert len(fork) == 2001
        assert bool(mapping)
    assert base.membership_reads == reads
    assert 2000 not in mapping
    assert base == {0: 'seed'}
    assert len(dict(mapping)) == len(mapping)
    assert len(dict(fork)) == len(fork)


def observation(index=0, **kwargs):
    from tool_resource.runtime_kb import ClauseObservation
    values = dict(repo='org/repo', bin='python', argv=('python', 'work.py'), ts_start=float(index),
        ts_end=float(index+1), latency_ms=1000., cpu_ns_cumulative=2000000000, cpu_peak_cores=3.,
        sampled_peak_rss_mb=256., memory_total_peak_bytes=512*1024**2,
        memory_extra_peak_bytes=512*1024**2, memory_eligible=True,
        memory_measurement='cgroup_v2_environment_union_v1')
    values.update(kwargs)
    return ClauseObservation(**values)


def seed_at(tmp_path):
    rows = [observation(i, argv=('python', '-m', 'pytest', '-q', *(['tests/a.py'] if i else [])))
            for i in range(3)]
    calls = [CompletedCall('org/repo', 'exec', 'python -m pytest -q', i, i + 1) for i in range(3)]
    tool = RuntimeToolResourceKB.fit_public(calls)
    trie = ClauseResourceKB.fit_public(rows)
    for call in calls:
        tool.observe_completed_call(call)
    for row in rows:
        trie.observe_completed_clause(row)
    tool._advance(4.)
    trie._advance(4.)
    lattice = LatticeTimeKB.fit(rows)
    create_seed(tmp_path / 'seed', {
        'runtime-tool-resource-kb.json': tool.to_json_obj(),
        'clause-resource-kb.json': trie.to_json_obj(),
        'clause-lattice-time-kb.json': lattice.to_json_obj(),
    }, provenance={'test': True})
    return SharedSeed(tmp_path / 'seed')


def test_layered_models_equal_full_copies_and_isolate_pairs(tmp_path):
    seed = seed_at(tmp_path)
    first, other = seed.open(), seed.open()
    tool = RuntimeToolResourceKB.from_json_obj(seed.tool.to_json_obj())
    trie = ClauseResourceKB.from_json_obj(seed.trie.to_json_obj())
    lattice = LatticeTimeKB.from_json_obj(seed.lattice.to_json_obj())
    untouched = json.dumps(seed.lattice.to_json_obj(), sort_keys=True)
    for i, argv in enumerate((('python', '-m', 'pytest', '-q'),
                              ('python', '-m', 'pytest', '-q', '-x'),
                              ('python', '-m', 'pytest', '-q', 'tests/a.py'))):
        row = observation(20 + i * 10, argv=argv, latency_ms=8000 + i * 100,
                          memory_total_peak_bytes=0, imputed_targets=('memory_total_peak_bytes',))
        call = CompletedCall('org/repo', 'exec', 'python -m pytest -q', row.ts_start, row.ts_end)
        first = first.successor(call, [row])
        # Match the host's causal translation, retaining duration differences.
        translated = first.maintenance.rows[-1]
        tool.observe_completed_call(replace(call, ts_start=translated.ts_start, ts_end=translated.ts_end))
        trie.observe_completed_clause(translated)
        lattice.observe_completed_clause(translated)
        query = ToolCallQuery('org/repo', 'exec', call.command, 1000.)
        assert first.tool.predict_load_samples(query) == tool.predict_load_samples(query)
        for query_argv in (argv, (*argv, '--verbose')):
            clauses = [{'bin': 'python', 'argv': list(query_argv)}]
            assert first.trie.predict_load_samples('org/repo', clauses, 1000.) == trie.predict_load_samples('org/repo', clauses, 1000.)
            for algorithm in LATTICE_TIME_ALGORITHMS:
                assert first.lattice.predict_load_samples('org/repo', clauses, 1000., algorithm=algorithm) == lattice.predict_load_samples('org/repo', clauses, 1000., algorithm=algorithm)
            assert first.lattice.predict_resource_clauses('org/repo', clauses, 1000.) == lattice.predict_resource_clauses('org/repo', clauses, 1000.)
        assert other.generation == 0
        assert json.dumps(seed.lattice.to_json_obj(), sort_keys=True) == untouched
    assert first.generation == 3
    assert isinstance(first.maintenance.rows, SharedSequence)
    assert first.maintenance.rows.base is seed.maintenance.rows
    assert isinstance(first.maintenance.views['time'].raw_nodes, OverlayMap)


def test_1280_empty_scopes_share_seed_evidence(tmp_path):
    seed = seed_at(tmp_path)
    scopes = [seed.open() for _ in range(1280)]
    assert all(s.maintenance is seed.maintenance for s in scopes)
    assert all(s.tool._public is seed.tool._public for s in scopes)
    assert all(s.trie._repo.base is seed.trie._repo for s in scopes)


def test_published_generations_keep_samples_and_tool_class_results(tmp_path):
    seed = seed_at(tmp_path)
    first = seed.open().successor(CompletedCall('org/repo', 'exec', 'python -m pytest -q', 10., 12.),
                                 [observation(10)])
    query = ToolCallQuery('org/repo', 'exec', 'python -m pytest -q', 10000.)
    before = first.tool.predict_load_samples(query)
    next_view = first
    for i in range(70):
        next_view = next_view.successor(
            CompletedCall('org/repo', 'exec', query.command, 20.+i*2, 21.+i*2), [])
    assert first.tool.predict_load_samples(query) == before
    assert next_view.generation == 71
    commandless = replace(query, command=None)
    original = next_view.predict(commandless)['runtime']
    assert next_view.predict_tool_class(commandless) == original


def test_append_record_index_matches_full_index_and_keeps_old_generation():
    from types import SimpleNamespace
    from clawbox.experiments.knowledge.incremental import _RecordIndex
    from kb_common.feature_index import SupersetIndex
    rows = [SimpleNamespace(features=frozenset(v)) for v in [('a',), ('a','b'), ('c',)]]
    original = _RecordIndex(rows[:1])
    current = original.extend(rows[1:], 1)
    reference = SupersetIndex(enumerate(row.features for row in rows))
    for features in [(), ('a',), ('a','b'), ('c',), ('missing',)]:
        assert current.supersets(features) == reference.supersets(features)
    assert original.supersets(()) == {0}


def test_shared_coverage_trie_retains_ranks_and_private_metadata():
    from clawbox.experiments.knowledge.incremental import _fork_coverage_index
    from tool_time._lattice_vendor.features import CoverageIndex

    base = CoverageIndex([frozenset({'seed'})])
    new = tuple(frozenset({f'feature{i}'}) for i in range(64))
    first = dict.fromkeys(new, 1)
    ranks = {fs: i + 1 for i, fs in enumerate(new)}
    cache = {}
    one = _fork_coverage_index(base, new, first, ranks, cache)
    two = _fork_coverage_index(base, new, first.copy(), ranks.copy(), cache)
    assert one._trie is two._trie
    assert one is not two and one._order[0] is not two._order[0]
    reversed_ranks = {fs: 64 - i for i, fs in enumerate(new)}
    different = _fork_coverage_index(base, new, first, reversed_ranks, cache)
    assert different._trie is not one._trie
    query = frozenset().union(*new)
    assert list(one.subsets(query)) == list(new)
    assert list(different.subsets(query)) == list(reversed(new))
    successor = two.fork_added([query], {**first, query: 2}, {**ranks, query: 65})
    assert query in list(successor.subsets(query))
    assert query not in list(one.subsets(query))
    assert list(base.subsets(query)) == []


def test_resource_geometry_reuse_preserves_targets_and_published_views(tmp_path, monkeypatch):
    from clawbox.experiments.knowledge.incremental import _View

    seed = seed_at(tmp_path)
    cached, reference = seed.open(), seed.open()
    extend = _View.extend

    def uncached(self, *args, **kwargs):
        kwargs['structural_cache'] = None
        return extend(self, *args, **kwargs)

    updates = [
        observation(20, argv=('python', '-m', 'pytest', '-q', '-x', '-v', 'tests/new.py')),
        observation(30, argv=('python', '-m', 'pytest', '-q', '-x', 'tests/other.py'),
                    cpu_ns_cumulative=None, cpu_peak_cores=None, latency_ms=0.),
        observation(40, argv=('python', '-m', 'pytest', '-q', '-v', 'tests/new.py'),
                    memory_measurement='different_measurement', memory_total_peak_bytes=0),
    ]
    for row in updates:
        previous = cached
        before = {name: {fs: node.__dict__.copy() for fs, node in view.nodes.items()}
                  for name, view in previous.maintenance.views.items()}
        cached = cached.successor(None, [row])
        with monkeypatch.context() as patch:
            patch.setattr(_View, 'extend', uncached)
            reference = reference.successor(None, [row])
        assert cached.maintenance.views.keys() == reference.maintenance.views.keys()
        for name, actual in cached.maintenance.views.items():
            expected = reference.maintenance.views[name]
            assert list(actual.nodes) == list(expected.nodes)
            assert actual.parents == expected.parents
            assert actual.std == expected.std
            for fs in actual.nodes:
                assert actual.nodes[fs].__dict__ == expected.nodes[fs].__dict__
        for name, view in previous.maintenance.views.items():
            assert {fs: node.__dict__ for fs, node in view.nodes.items()} == before[name]
