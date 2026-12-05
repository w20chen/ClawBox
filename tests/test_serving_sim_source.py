from copy import deepcopy
from pathlib import Path

import pytest

from clawbox.experiments.configuration import BaselineConfig, read_document
from clawbox.integrations import serving_sim_source as source


def test_bundled_simulator_assets_are_verified():
    assert source.verify_simulator_source() == source.SERVING_SIM_REVISION
    assert source.bundled_continuum_profile().is_file()


def test_missing_bundled_simulator_assets_fail(tmp_path, monkeypatch):
    monkeypatch.setattr(source, 'bundled_simulator_root', lambda: tmp_path)
    with pytest.raises(ValueError, match='missing bundled simulator assets'):
        source.verify_simulator_source()


def test_full1280_scheduler_baselines_only_select_the_policy():
    root = Path(__file__).resolve().parents[1] / 'configs/experiments/full1280/kunpeng'
    policies = ('native', 'continuum', 'thunderagent')
    normalized = []
    for policy in policies:
        document = read_document(root / f'baseline-scheduler-{policy}.yaml')
        BaselineConfig.model_validate(document)
        launch = document['inference']['configuration']['serving_sim_launch']
        assert launch['scheduling_policy'] == policy
        assert 'sim_root' not in launch
        value = deepcopy(document)
        value['name'] = '<scheduler-arm>'
        value['inference']['configuration']['serving_sim_launch']['scheduling_policy'] = '<policy>'
        normalized.append(value)
    assert normalized[1:] == normalized[:1] * 2
