#!/usr/bin/env python3
"""Package the small runtime collector repair from one validated Tool image."""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import time


PATHS = (
    "usr/local/bin/tool-bridge",
    "opt/clawtune-guest/services/sidecar/src",
    "opt/clawtune-guest/contracts",
    "opt/clawtune-guest/tools",
    "opt/clawbox/clawbox",
    "opt/clawtune/venv/lib/python3.11/site-packages/jsonschema_rs",
    "opt/clawtune/venv/lib/python3.11/site-packages/jsonschema_rs-0.63.2.dist-info",
)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--collector-image", required=True)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument(
        "--guest-collector-helper", type=Path,
        help="optional audited helper override for an older live ToolBridge",
    )
    args = parser.parse_args()
    if "@sha256:" not in args.collector_image:
        parser.error("--collector-image must be an immutable digest reference")
    if args.output.exists() or args.output.with_suffix(args.output.suffix + ".json").exists():
        parser.error("refusing to replace an existing overlay or receipt")
    args.output.parent.mkdir(parents=True, exist_ok=True)
    temporary = args.output.with_name(args.output.name + ".tmp")
    try:
        with tempfile.TemporaryDirectory(prefix="clawbox-tool-overlay-") as directory:
            root = Path(directory)
            producer = subprocess.Popen(
                ["docker", "run", "--rm", "--entrypoint", "/bin/tar",
                 args.collector_image, "-cf", "-", "-C", "/", *PATHS],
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
            if args.guest_collector_helper is not None:
                if not args.guest_collector_helper.is_file():
                    parser.error("--guest-collector-helper must name a file")
                shutil.copy2(
                    args.guest_collector_helper,
                    root / "opt/clawtune-guest/tools/guest_collector_server.py",
                )
            subprocess.run(
                ["tar", "-czf", str(temporary), "-C", str(root), *PATHS],
                check=True, timeout=600,
            )
        digest = hashlib.sha256(temporary.read_bytes()).hexdigest()
        temporary.replace(args.output)
    finally:
        temporary.unlink(missing_ok=True)
    receipt = {
        "schema_version": 1,
        "generated_at": time.time(),
        "collector_image": args.collector_image,
        "archive": str(args.output.resolve()),
        "sha256": digest,
        "bytes": args.output.stat().st_size,
        "paths": list(PATHS),
        "overrides": ({
            "opt/clawtune-guest/tools/guest_collector_server.py": {
                "source": str(args.guest_collector_helper.resolve()),
                "sha256": hashlib.sha256(
                    args.guest_collector_helper.read_bytes()
                ).hexdigest(),
            }
        } if args.guest_collector_helper is not None else {}),
    }
    receipt_path = args.output.with_suffix(args.output.suffix + ".json")
    receipt_path.write_text(json.dumps(receipt, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(receipt, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
