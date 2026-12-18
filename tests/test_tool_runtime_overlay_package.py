import hashlib
import json
from pathlib import Path
import runpy
import subprocess

import pytest
import yaml


ROOT = Path(__file__).resolve().parents[1]
package = runpy.run_path(str(ROOT / "scripts/package-tool-runtime-overlay.py"))


def test_tracked_sources_include_local_edits_but_not_build_output(tmp_path):
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    src = repo / "src"
    src.mkdir()
    module = src / "tool.py"
    module.write_text("old\n")
    subprocess.run(["git", "add", "src"], cwd=repo, check=True)
    first = package["copy_sources"](repo, "src", tmp_path / "old")
    module.write_bytes(b"fixed\r\n")
    (src / "session.log").write_text("private")
    target = tmp_path / "new"
    assert package["copy_sources"](repo, "src", target) != first
    assert list(target.iterdir()) == [target / "tool.py"]
    assert (target / "tool.py").read_bytes() == b"fixed\n"


def staged_archive(tmp_path):
    path = tmp_path / "overlay.tgz"
    path.write_bytes(b"staged")
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    (tmp_path / "overlay.tgz.json").write_text(json.dumps({
        "archive": "/builder/overlay.tgz", "sha256": digest, "bytes": path.stat().st_size,
    }))
    return path, digest


@pytest.mark.parametrize("preset", ["full1280/paper12", "full1280/kunpeng", "llc/kunpeng"])
def test_bind_uses_destination_path_without_changing_experiment(tmp_path, preset):
    archive, digest = staged_archive(tmp_path)
    source = ROOT / "configs/experiments" / preset / "baseline.yaml"
    original = source.read_bytes()
    expected = yaml.safe_load(original)
    expected["execution"]["tool_runtime_overlay"].update(path=str(archive.resolve()), sha256=digest)
    output = tmp_path / "new.yaml"
    package["bind_archive"](archive, source, output)
    assert yaml.safe_load(output.read_bytes()) == expected
    assert source.read_bytes() == original
    with pytest.raises(FileExistsError):
        package["bind_archive"](archive, source, output)


def test_bad_receipt_and_size_limit_leave_no_baseline(tmp_path):
    archive, digest = staged_archive(tmp_path)
    output = tmp_path / "new.yaml"
    baseline = tmp_path / "original.yaml"
    baseline.write_text("execution: {tool_runtime_overlay: {max_mib: 1}}\n")
    archive.write_bytes(b"edited")
    with pytest.raises(ValueError, match="receipt"):
        package["bind_archive"](archive, baseline, output)
    archive.write_bytes(b"x" * (1024**2 + 1))
    (tmp_path / "overlay.tgz.json").write_text(json.dumps({
        "sha256": hashlib.sha256(archive.read_bytes()).hexdigest(), "bytes": archive.stat().st_size,
    }))
    with pytest.raises(ValueError, match="max_mib"):
        package["bind_archive"](archive, baseline, output)
    assert not output.exists()
