#!/usr/bin/env python3
"""Run paper CPU attribution after the frozen follow-up campaign stops."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import time


BASE = Path("/data/clawbox-cpu-gpu-joint-20261206")
CAMPAIGN = BASE / "formal-campaign-paper-followup-20261207" / "state.json"
ANALYZER = BASE / "paper-cpu-attribution-20261207.py"
OUTPUT = BASE / "analysis" / "paper-cpu-attribution-20261207.json"
REFERENCE_RUNS = (
    "cpu-gpu-joint-progress-v2-t0-20261206-01",
    "cpu-gpu-joint-progress-v2-tplus-20261207-01",
)


def main() -> int:
    while True:
        state = json.loads(CAMPAIGN.read_text())
        if state.get("status") != "running":
            break
        time.sleep(30)

    run_ids = list(REFERENCE_RUNS)
    run_ids.extend(
        str(point["run_id"])
        for point in state.get("points", [])
        if point.get("run_id")
    )
    roots = []
    for run_id in run_ids:
        root = BASE / "results" / run_id
        if len(list((root / "arms").glob("*.json"))) == 1:
            roots.append(root)

    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    if len(roots) < 2:
        raise RuntimeError(f"only {len(roots)} analyzable runs after campaign")
    subprocess.run(
        [sys.executable, str(ANALYZER), str(OUTPUT), *(str(root) for root in roots)],
        check=True,
    )
    print(json.dumps({
        "campaign_status": state.get("status"),
        "output": str(OUTPUT),
        "runs": [root.name for root in roots],
    }, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
