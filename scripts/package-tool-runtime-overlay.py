#!/usr/bin/env python3
"""Package a Tool startup overlay from source or a validated collector image."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import tarfile
import tempfile
import time
from urllib.request import urlopen
from zipfile import ZipFile


PATHS = (
    "usr/local/bin/tool-bridge",
    "opt/clawtune-guest/services/sidecar/src",
    "opt/clawtune-guest/contracts",
    "opt/clawtune-guest/tools",
    "opt/clawbox/clawbox",
    "opt/clawtune/venv/lib/python3.11/site-packages/jsonschema_rs",
    "opt/clawtune/venv/lib/python3.11/site-packages/jsonschema_rs-0.63.2.dist-info",
)

PROJECT = Path(__file__).resolve().parents[1]
WHEEL_URL = (
    "https://files.pythonhosted.org/packages/9d/9f/9c3b63c5d203115c8a7e2a6948f3ad4d"
    "ee8e9f438365c7320bfebbafb548/jsonschema_rs-0.63.2-cp310-abi3-manylinux_2_28_aarch64.whl"
)
WHEEL_SHA256 = "497949ab6ae8c476f0a5f12ccfe0a3809d3897b49f1683dce9f494fa13213517"


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def copy_sources(repo: Path, relative: str, target: Path) -> str:
    """Read tracked working files, including local edits, without caches and build output."""
    paths = subprocess.check_output(
        ["git", "ls-files", "-z", "--", relative], cwd=repo,
    ).decode().split("\0")
    if not paths[0]:
        raise ValueError(f"no tracked files under {repo / relative}")
    digest = hashlib.sha256()
    for name in sorted(filter(None, paths)):
        source = repo / name
        if source.is_symlink() or not source.is_file():
            raise ValueError(f"expected a regular source file: {source}")
        destination = target / source.relative_to(repo / relative)
        destination.parent.mkdir(parents=True, exist_ok=True)
        # The same checkout may live on Windows or Linux. Python, Go and
        # shell sources must have identical bytes inside the Linux overlay.
        data = source.read_bytes()
        if b"\0" not in data:
            data = data.replace(b"\r\n", b"\n")
        destination.write_bytes(data)
        destination.chmod(0o755 if name.endswith(".sh") else 0o644)
        digest.update(name.encode() + b"\0" + hashlib.sha256(data).digest())
    return digest.hexdigest()


def build_from_source(root: Path, tune: Path, wheel: Path | None) -> dict:
    bridge, sidecar, contracts, tools, box, validator, _ = (root / p for p in PATHS)
    sources = {
        "sidecar": copy_sources(tune, "services/sidecar/src", sidecar),
        "contracts": copy_sources(tune, "contracts", contracts),
        "clawbox": copy_sources(PROJECT, "clawbox", box),
    }
    # An older checkout still builds successfully but loses stderr progress
    # when the SSH launcher prepends its working directory.
    progress = runpy.run_path(str(sidecar / "clawtune_sidecar/tool_progress.py"))
    command = "curl https://example.test/file"
    wrapped = "{\nexport HOME=/tmp\ncd /workspace && " + command + "\n} 2>&1"
    select = progress.get("supervised_shell_command")
    if not select or select(
        wrapped, command, progress["adapter_for"](command)
    ) != wrapped.removesuffix(" 2>&1"):
        raise ValueError("select the ClawTune checkout with supervised workdir progress support")

    tools.mkdir(parents=True)
    helper = tools / "guest_collector_server.py"
    helper.write_bytes((PROJECT / "scripts/clawbox-guest-collector.py").read_bytes().replace(b"\r\n", b"\n"))
    sources["guest_collector"] = sha256(helper)
    bridge.parent.mkdir(parents=True)
    go_source = root / "toolbridge"
    sources["toolbridge"] = copy_sources(PROJECT, "toolbridge", go_source)
    env = dict(os.environ, CGO_ENABLED="0", GOOS="linux", GOARCH="arm64", GOWORK="off")
    subprocess.run(
        ["go", "build", "-trimpath", "-mod=readonly", "-buildvcs=false", "-o", str(bridge), "."],
        cwd=go_source, env=env, check=True, timeout=600,
    )
    bridge.chmod(0o755)
    if wheel is None:
        wheel = root / "validator.whl"
        with urlopen(WHEEL_URL, timeout=60) as response, wheel.open("wb") as output:
            shutil.copyfileobj(response, output)
    if sha256(wheel) != WHEEL_SHA256:
        raise ValueError("expected the pinned jsonschema-rs 0.63.2 Linux ARM64 wheel")
    with ZipFile(wheel) as archive:
        archive.extractall(validator.parent)
    if not (validator / "jsonschema_rs.abi3.so").is_file():
        raise ValueError("missing ARM64 jsonschema-rs extension")
    return {
        "target": "linux-arm64-python3.11",
        "go": subprocess.check_output(["go", "version"], cwd=go_source, env=env, text=True).strip(),
        "bridge_sha256": sha256(bridge),
        "validator_wheel_sha256": WHEEL_SHA256,
        "source_sha256": sources,
        "clawtune_head": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=tune, text=True).strip(),
        "clawbox_head": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=PROJECT, text=True).strip(),
    }


def extract_image(root: Path, image: str) -> None:
    producer = subprocess.Popen(
        ["docker", "run", "--rm", "--entrypoint", "/bin/tar",
         image, "-cf", "-", "-C", "/", *PATHS],
        stdout=subprocess.PIPE,
    )
    assert producer.stdout is not None
    try:
        subprocess.run(
            ["tar", "-xf", "-", "-C", str(root)],
            stdin=producer.stdout, check=True, timeout=600,
        )
    finally:
        producer.stdout.close()
    if producer.wait(timeout=600):
        raise subprocess.CalledProcessError(producer.returncode, producer.args)


def verified_receipt(archive: Path) -> dict:
    receipt = json.loads(Path(str(archive) + ".json").read_text(encoding="utf-8"))
    digest = sha256(archive)
    if digest != receipt["sha256"] or archive.stat().st_size != receipt["bytes"]:
        raise ValueError("Tool overlay does not match its receipt")
    return receipt


def bake_manifest(archive: Path, expected: str, output: Path) -> None:
    """Validate the independent image-build pin and describe only shipped files."""
    receipt = verified_receipt(archive)
    if receipt['sha256'] != expected or receipt.get('paths') != list(PATHS):
        raise ValueError('Tool overlay does not match the image pin or payload paths')
    with tarfile.open(archive, 'r:gz') as payload:
        names = set()
        for member in payload:
            if (not (member.isdir() or member.isfile()) or '..' in Path(member.name).parts
                    or not any(member.name == root or member.name.startswith(root + '/') for root in PATHS)):
                raise ValueError(f'unexpected Tool overlay member: {member.name}')
            names.add(member.name)
        if not set(PATHS).issubset(names) or PATHS[3] + '/guest_collector_server.py' not in names:
            raise ValueError('incomplete Tool overlay')
        bridge = payload.extractfile(PATHS[0])
        manifest = dict(schema_version=1, sha256=expected, bytes=receipt['bytes'], paths=PATHS,
                        bridge_sha256=hashlib.sha256(bridge.read()).hexdigest())
    output.write_text(json.dumps(manifest, sort_keys=True) + '\n', encoding='utf-8')
    output.chmod(0o444)


def bind_archive(archive: Path, baseline: Path, output: Path) -> None:
    """Use the destination host path, verifying the paired receipt before writing."""
    import yaml

    digest = verified_receipt(archive)['sha256']
    data = yaml.safe_load(baseline.read_text(encoding="utf-8"))
    execution = data["execution"]
    settings = execution.get("tool_runtime_overlay") or {}
    if archive.stat().st_size > settings.get("max_mib", 64) * 1024**2:
        raise ValueError("Tool overlay exceeds baseline max_mib")
    settings.update(path=str(archive.resolve()), sha256=digest)
    execution["tool_runtime_overlay"] = settings
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("x", encoding="utf-8") as handle:
        yaml.safe_dump(data, handle, sort_keys=False, allow_unicode=True)
    print(json.dumps({"baseline": str(output), "tool_runtime_overlay": settings}))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--collector-image", help="immutable Tool image reference")
    source.add_argument("--clawtune-root", type=Path, help="build from this Git checkout and ClawBox")
    source.add_argument("--bind-archive", type=Path, help="verify a staged overlay and write a new baseline")
    source.add_argument('--bake-manifest', type=Path, help='verify archive and write immutable image marker')
    parser.add_argument('--expected-sha256', help='independent archive pin for --bake-manifest')
    parser.add_argument("--baseline", type=Path, help="original YAML for --bind-archive")
    parser.add_argument("--validator-wheel", type=Path, help="local copy of the pinned ARM64 wheel")
    parser.add_argument("--output", required=True, type=Path, help="archive, baseline or image marker path")
    parser.add_argument("--guest-collector-helper", type=Path, help="override the image's guest helper")
    args = parser.parse_args()
    if args.validator_wheel and not args.clawtune_root:
        parser.error("--validator-wheel requires --clawtune-root")
    if args.guest_collector_helper and not args.collector_image:
        parser.error("--guest-collector-helper requires --collector-image")
    if bool(args.bind_archive) != bool(args.baseline):
        parser.error("supply --baseline and --bind-archive together")
    if bool(args.bake_manifest) != bool(args.expected_sha256):
        parser.error('supply --bake-manifest and --expected-sha256 together')
    if args.bake_manifest:
        bake_manifest(args.bake_manifest, args.expected_sha256, args.output)
        return 0
    if args.bind_archive:
        bind_archive(args.bind_archive, args.baseline, args.output)
        return 0
    if args.collector_image is not None and "@sha256:" not in args.collector_image:
        parser.error("--collector-image must be an immutable digest reference")
    receipt_path = Path(str(args.output) + ".json")
    if args.output.exists() or receipt_path.exists():
        parser.error("refusing to replace an existing overlay or receipt")
    args.output.parent.mkdir(parents=True, exist_ok=True)
    build = {}
    with tempfile.TemporaryDirectory(prefix="clawbox-tool-overlay-") as directory:
        root = Path(directory).resolve()
        if args.clawtune_root:
            build = build_from_source(root, args.clawtune_root.resolve(), args.validator_wheel)
        else:
            extract_image(root, args.collector_image)
            if args.guest_collector_helper is not None:
                if not args.guest_collector_helper.is_file():
                    parser.error("--guest-collector-helper must name a file")
                shutil.copy2(
                    args.guest_collector_helper,
                    root / "opt/clawtune-guest/tools/guest_collector_server.py",
                )
        archive = root / "overlay.tgz"
        subprocess.run(
            ["tar", "--sort=name", "--mtime=@0", "--owner=0", "--group=0", "--numeric-owner",
             *(["--mode=u=rwX,go=rX"] if args.clawtune_root else []),
             "-czf", str(archive), "-C", str(root), *PATHS],
            check=True, timeout=600,
        )
        with args.output.open("xb") as output, archive.open("rb") as payload:
            shutil.copyfileobj(payload, output)
    receipt = {
        "schema_version": 1,
        "generated_at": time.time(),
        "collector_image": args.collector_image,
        **build,
        "archive": str(args.output.resolve()),
        "sha256": sha256(args.output),
        "bytes": args.output.stat().st_size,
        "paths": list(PATHS),
        "overrides": ({
            "opt/clawtune-guest/tools/guest_collector_server.py": {
                "source": str(args.guest_collector_helper.resolve()),
                "sha256": sha256(args.guest_collector_helper),
            }
        } if args.guest_collector_helper is not None else {}),
    }
    with receipt_path.open("x", encoding="utf-8") as handle:
        json.dump(receipt, handle, indent=2)
        handle.write("\n")
    print(json.dumps(receipt, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
