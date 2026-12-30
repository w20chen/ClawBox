from pathlib import Path

import pytest

from clawbox.experiments.configuration import BaselineConfig, read_document
from clawbox.integrations import serving_sim_source as source


def test_bundled_simulator_assets_are_verified():
    assert source.verify_simulator_source() == source.SERVING_SIM_REVISION
    assert source.bundled_continuum_profile().is_file()


def test_paper12_and_service_report_the_same_simulator_tree():
    root = Path(__file__).resolve().parents[1]
    manifest = read_document(root / 'configs/experiments/full1280/paper12/manifest.json')
    assert manifest['simulator_tree'] == source.SERVING_SIM_REVISION
    assert manifest['simulator_upstream_revision'] == source.SERVING_SIM_UPSTREAM_REVISION


def test_missing_bundled_simulator_assets_fail(tmp_path, monkeypatch):
    monkeypatch.setattr(source, 'bundled_simulator_root', lambda: tmp_path)
    with pytest.raises(ValueError, match='missing bundled simulator assets'):
        source.verify_simulator_source()


def test_full1280_baseline_explicitly_selects_thunderagent():
    root = Path(__file__).resolve().parents[1] / 'configs/experiments/full1280/paper12'
    document = read_document(root / 'baseline.yaml')
    BaselineConfig.model_validate(document)
    launch = document['inference']['configuration']['serving_sim_launch']
    assert launch['scheduling_policy'] == 'thunderagent'
    assert 'sim_root' not in launch
