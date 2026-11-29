from types import SimpleNamespace

import pytest

from clawbox.integrations import serving_sim_source as source


@pytest.mark.parametrize('revision,dirty,valid', [
    (source.SERVING_SIM_REVISION, 0, True),
    ('3f329c14' * 5, 0, False),
    (source.SERVING_SIM_REVISION, 1, False),
])
def test_simulator_revision_and_tracked_sources_are_verified(tmp_path, monkeypatch, revision, dirty, valid):
    monkeypatch.setattr(source.subprocess, 'check_output', lambda *a, **kw: revision + '\n')
    monkeypatch.setattr(source.subprocess, 'run', lambda *a, **kw: SimpleNamespace(returncode=dirty))
    if valid:
        assert source.verify_simulator_source(tmp_path) == source.SERVING_SIM_REVISION
    else:
        with pytest.raises(ValueError, match='simulator'):
            source.verify_simulator_source(tmp_path)
