import hashlib
import json
import os
from pathlib import Path
import runpy
import socket
import subprocess
import sys
import tarfile

import pytest
import yaml


ROOT = Path(__file__).resolve().parents[1]
package = runpy.run_path(str(ROOT / "scripts/package-tool-runtime-overlay.py"))


@pytest.mark.skipif(not hasattr(socket, 'SO_PEERCRED'), reason='Linux Tool guest')
def test_overlay_health_requires_live_authenticated_prewarmed_collector(tmp_path, monkeypatch):
    from clawbox.experiments.worker import _COLLECTOR_HEALTH

    monkeypatch.chdir(tmp_path)
    token = 'a' * 64
    (tmp_path / 'guest-collector.token').write_text(token)
    ready = tmp_path / 'prewarmed'
    command = [sys.executable, '-I', '-S', '-c', _COLLECTOR_HEALTH.replace('/run/clawtune', '.')]
    with socket.socket(socket.AF_UNIX) as listener:
        listener.bind('guest-collector.sock')
        listener.listen()
        listener.settimeout(3)
        ready.write_text(json.dumps(dict(pid=os.getpid() + 1, prewarmed=True)))
        assert subprocess.run(command, cwd=tmp_path).returncode != 0
        stale, _ = listener.accept()
        with stale:
            assert stale.recv(1) == b''
        ready.write_text(json.dumps(dict(pid=os.getpid(), prewarmed=True)))
        for state in ('closed', 'ready'):
            with subprocess.Popen(command, cwd=tmp_path) as child:
                connection, _ = listener.accept()
                with connection:
                    with connection.makefile('rb') as stream:
                        assert json.loads(stream.readline()) == dict(v=1, token=token, op='health')
                    response = json.dumps(dict(v=1, ok=True, state=state)) + '\n'
                    connection.sendall(response.encode())
                assert (child.wait(timeout=3) == 0) is (state == 'ready')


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


def test_bake_manifest_requires_complete_pinned_payload(tmp_path):
    archive = tmp_path / 'overlay.tgz'
    paths = package['PATHS']
    root = tmp_path / 'payload'
    for name in paths[1:]:
        (root / name).mkdir(parents=True)
    bridge = root / paths[0]
    bridge.parent.mkdir(parents=True)
    bridge.write_bytes(b'bridge')
    output = tmp_path / 'manifest.json'
    for complete in (False, True):
        if complete:
            (root / paths[3] / 'guest_collector_server.py').write_text('helper')
        with tarfile.open(archive, 'w:gz') as payload:
            for name in paths:
                payload.add(root / name, arcname=name)
        digest = package['sha256'](archive)
        (tmp_path / 'overlay.tgz.json').write_text(json.dumps(dict(
            bytes=archive.stat().st_size, sha256=digest, paths=paths, archive='/private/build/path')))
        with pytest.raises(ValueError, match='pin'):
            package['bake_manifest'](archive, '0' * 64, output)
        if not complete:
            with pytest.raises(ValueError, match='incomplete'):
                package['bake_manifest'](archive, digest, output)
            assert not output.exists()
    package['bake_manifest'](archive, digest, output)
    assert json.loads(output.read_text()) == dict(
        schema_version=1, paths=list(paths), sha256=digest, bytes=archive.stat().st_size,
        bridge_sha256=package['sha256'](bridge))
    assert not output.stat().st_mode & 0o222


def test_bind_uses_destination_path_without_changing_experiment(tmp_path):
    archive, digest = staged_archive(tmp_path)
    source = ROOT / "configs/experiments/full1280/paper12/baseline.yaml"
    original = source.read_bytes()
    expected = yaml.safe_load(original)
    expected["execution"]["tool_runtime_overlay"] = dict(path=str(archive.resolve()), sha256=digest)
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
