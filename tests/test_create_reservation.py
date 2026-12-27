from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from clawbox.experiments.create_reservation import CreatePlan, CreateReservationEstimator, MIB
from clawbox.experiments.spec import CreateReservationSpec, ResourcesSpec
from test_configuration_contract import compile_pair, documents, dump_experiment, load_experiment, expand_matrix


def test_optional_reservation_survives_freeze_and_defaults_are_unchanged(tmp_path):
    baseline, workload = documents()
    static = compile_pair(baseline, workload)
    assert static.resources.create_reservation is None
    assert 'create_reservation' not in dump_experiment(static)
    baseline.setdefault('mechanisms', {}).setdefault('admission', {})['create_reservation'] = {
        'steady_mean_scale': 1.5, 'min_samples': 3, 'floor_mib': 128, 'peak_percentile': .95}
    path = tmp_path / 'dynamic.yaml'
    path.write_text(dump_experiment(compile_pair(baseline, workload)))
    arm = expand_matrix(load_experiment(path))[0]
    assert arm.resources.create_reservation.model_dump() == baseline['mechanisms']['admission']['create_reservation']


def test_bucket_cold_start_peak_guard_and_exact_size_isolation():
    estimator = CreateReservationEstimator(CreateReservationSpec())
    key = ('tool', 'a', 2048)
    for peak in [300, 300, 300]:
        estimator.observe(key, peak * MIB, 80 * MIB)
    assert estimator.estimate(key, 1024) == 1024
    estimator.observe(key, 1800 * MIB, 80 * MIB)
    assert estimator.estimate(key, 1024) == 1800
    for other in [('runtime', 'a', 2048), ('tool', 'b', 2048), ('tool', 'a', 2049)]:
        assert estimator.estimate(other, 1024) == 1024
    estimator.observe(key, 3000 * MIB, 80 * MIB)
    assert estimator.estimate(key, 1024) == 2048


def test_percentile_floor_and_scaled_steady_mean():
    estimator = CreateReservationEstimator(CreateReservationSpec(steady_mean_scale=1.5))
    key = ('tool', 'a', 2048)
    for peak in [100] * 9 + [1800]:
        estimator.observe(key, peak * MIB, 50 * MIB)
    assert estimator.estimate(key, 2048) == 256
    with ThreadPoolExecutor(8) as pool:
        list(pool.map(lambda _: estimator.observe(key, 300 * MIB, 750 * MIB), range(10)))
    assert estimator.estimate(key, 2048) == 600


def test_plan_uses_native_peak_and_freezes_claim_until_release(tmp_path):
    resources = ResourcesSpec.model_construct(lifecycle_reservation_scale=.5)
    tool = SimpleNamespace(template='same', memory_mib=2049)
    runtime = SimpleNamespace(template='same', memory_mib=2049)
    estimator = CreateReservationEstimator(CreateReservationSpec(min_samples=1))
    plan = CreatePlan(resources, tool, runtime, estimator)
    leaves = {(1, 'tool'): tmp_path}
    (tmp_path / 'memory.peak').write_text(str(1300 * MIB))
    (tmp_path / 'memory.current').write_text(str(200 * MIB))
    plan.sample('agent_runnable', leaves, 1)
    (tmp_path / 'memory.peak').write_text(str(2000 * MIB))
    (tmp_path / 'memory.current').write_text(str(100 * MIB))
    plan.sample('final_response_observed', leaves, 1)
    assert plan.pair_mib == 2050 == CreatePlan(resources, tool, runtime).pair_mib
    assert CreatePlan(resources, tool, runtime, estimator).amounts == {'tool': 1300, 'runtime': 1025}


def test_one_steady_sample_per_startup_and_no_cross_generation_feedback(tmp_path):
    resources = ResourcesSpec.model_construct()
    shape = SimpleNamespace(template='image', memory_mib=2048)
    estimator = CreateReservationEstimator(CreateReservationSpec(min_samples=1))
    plan = CreatePlan(resources, shape, shape, estimator)
    leaves = {(0, 'tool'): tmp_path, (0, 'runtime'): tmp_path}
    (tmp_path / 'memory.peak').write_text(str(400 * MIB))
    (tmp_path / 'memory.current').write_text(str(300 * MIB))
    plan.sample('agent_runnable', leaves, 0)
    (tmp_path / 'memory.current').write_text(str(900 * MIB))
    replacement = tmp_path / 'replacement'
    replacement.mkdir()
    (replacement / 'memory.current').write_text(str(100 * MIB))
    leaves[0, 'runtime'] = replacement
    plan.sample('model_start', leaves, 0)
    (tmp_path / 'memory.current').write_text(str(1700 * MIB))
    plan.sample('final_response_observed', leaves, 0)
    assert CreatePlan(resources, shape, shape, estimator).amounts == {'tool': 750, 'runtime': 2048}


@pytest.mark.parametrize('field,value', [('floor_mib', 0), ('steady_mean_scale', .5),
                                         ('min_samples', 0), ('peak_percentile', 1.01)])
def test_invalid_dynamic_settings(field, value):
    with pytest.raises(ValueError):
        CreateReservationSpec(**{field: value})
