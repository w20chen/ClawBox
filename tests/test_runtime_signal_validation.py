"""Compare the Runtime adapter against the installed ClawTune contracts."""
import copy
import importlib.util
import json
from pathlib import Path

import pytest


def test_compiled_signals_keep_acceptance_and_rejection(monkeypatch):
    pytest.importorskip('jsonschema_rs')
    contracts = pytest.importorskip('clawtune_kb.contracts')
    from jsonschema import ValidationError
    source = Path(__file__).resolve().parents[1] / 'scripts/timed-clawtune-sidecar.py'
    spec = importlib.util.spec_from_file_location('signal_launcher', source)
    launcher = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(launcher)
    root = contracts.data_root() / 'contracts'
    examples = sorted((root / 'examples').glob('signal*.json'))
    assert examples, 'ClawTune signal contract examples are required'
    original = contracts.validate
    monkeypatch.setattr(contracts, 'validate', original)  # restore after the test
    launcher._install_compiled_signal_validation()
    fast = contracts.validate
    checked = 0
    for path in examples:
        good = json.loads(path.read_text(encoding='utf-8'))
        cases = [good, dict(good, type='unknown'), dict(good, identity={}),
                 dict(good, extra_property=True), dict(good, payload=None)]
        cases.extend({k: v for k, v in good.items() if k != key} for key in good)
        if isinstance(good.get('payload'), dict):
            for key in good['payload']:
                bad = copy.deepcopy(good)
                bad['payload'][key] = {'invalid': ['shape']}
                cases.append(bad)
        for value in cases:
            try:
                original(value, 'signal.schema.json')
            except ValidationError as expected:
                with pytest.raises(ValidationError) as actual:
                    fast(value, 'signal.schema.json')
                assert str(actual.value) == str(expected)
            else:
                fast(value, 'signal.schema.json')
            checked += 1
    # Other contracts are deliberately not switched to a new validator.
    with pytest.raises(ValidationError) as expected:
        original({}, 'kb-seed.schema.json')
    with pytest.raises(ValidationError) as actual:
        fast({}, 'kb-seed.schema.json')
    assert str(actual.value) == str(expected.value)
    assert checked >= 50
