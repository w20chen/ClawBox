import importlib.util
import json
from pathlib import Path

import pytest


def module():
    spec = importlib.util.spec_from_file_location(
        "register_cube_template", Path("scripts/register-cube-template.py").resolve()
    )
    loaded = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(loaded)
    return loaded


def test_reporting_retains_runtime_environment(monkeypatch):
    helper = module()
    image = "registry/runtime@sha256:" + "a" * 64
    values = ["PATH=/opt/clawtune/venv/bin:/usr/bin", "CLAWTUNE_REVISION=pinned",
              "HOME=/home/openclaw", "SETTING=a=b", "EMPTY="]
    monkeypatch.setattr(helper.subprocess, "check_output", lambda *a, **k: json.dumps(values))
    env = helper.template_environment(image, True)
    assert env == {"PATH": "/opt/clawtune/venv/bin:/usr/bin", "CLAWTUNE_REVISION": "pinned",
                   "HOME": "/home/openclaw", "SETTING": "a=b", "EMPTY": "",
                   "CLAWBOX_GUEST_FREE_PAGE_REPORTING": "true"}


def test_ordinary_registration_needs_no_local_image(monkeypatch):
    helper = module()
    def unavailable(*args, **kwargs):
        raise FileNotFoundError("docker")
    monkeypatch.setattr(helper.subprocess, "check_output", unavailable)
    assert helper.template_environment("registry/runtime:tag", False) is None
    with pytest.raises(RuntimeError, match="pull this exact image"):
        helper.template_environment("registry/runtime@sha256:" + "a" * 64, True)
    with pytest.raises(ValueError, match="immutable"):
        helper.template_environment("registry/runtime:tag", True)
