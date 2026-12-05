"""Measured stack descriptors, native cache capacities, step models and transfer constants."""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

from serving_sim.engine.stepmodel import FORMS

PARAMS_DIR = Path(__file__).resolve().parent.parent / "params"
STATUSES = ("validated", "calibrated", "fitted")


@dataclass(frozen=True)
class Stack:
    stack_id: str
    status: str
    descriptor: dict
    memory: dict
    step: dict
    tier: dict
    frontend: dict
    client: dict
    transfer: dict
    engine_loop: dict

    def params(self, model: str, override: dict | None = None) -> dict:
        """The step model `model` with the stack's tier, memory, frontend and client constants, as one flat dict;
        `override` (DIAGNOSTIC) replaces any of them."""
        models = self.step["models"]
        if model not in models:
            raise KeyError(f"stack {self.stack_id} has no step model {model!r}; it has {sorted(models)}")
        p = dict(step_model=model, **models[model], **self.tier, **self.frontend, **self.client)
        if "dram_usable_fraction" in self.memory:          # stacks with a host DRAM tier (LMCache)
            p["dram_usable_fraction"] = self.memory["dram_usable_fraction"]
        # RealEngine's measured timing (engine_real.py); a stack without them has no such key, so RealEngine fails
        if "nixl_post" in self.transfer:
            p["nixl_post"] = self.transfer["nixl_post"]
        if "empty_step_ms" in self.engine_loop:
            p["empty_step_ms"] = self.engine_loop["empty_step_ms"]["ms"]
        if 'transport' in models[model]:
            # Research calibration separates serialized transport from a burst's
            # client-side queue, and stream delivery from completed-response work.
            p.update(models[model]['transport']['parameters'])
        p.update(override or {})
        return p


def check_descriptor(stack_id: str, desc: dict, supported: dict) -> None:
    """Refuse a descriptor the engine module cannot run: its code constants are the stack's facts."""
    bad = []
    if desc.get("cache_layout") == "hybrid":
        if desc["engine_version"] != "0.31.0" or desc.get("mamba_cache_mode") != "align":
            bad.append("hybrid layout requires vLLM 0.31.0 and mamba_cache_mode=align")
        if not desc.get("model_revision"):
            bad.append("hybrid model revision is required")
    if desc["engine"] != supported["engine"] or desc["engine_version"] not in supported["engine_versions"]:
        bad.append(f"engine {desc['engine']} {desc['engine_version']} (module runs {supported['engine']} "
                   f"{sorted(supported['engine_versions'])})")
    for k in ("block_size", "kv_bytes_per_token", "dense"):
        if supported[k] is not None and desc[k] != supported[k]:      # None: a parameter of the module
            bad.append(f"{k} {desc[k]} (module: {supported[k]})")
    if bad:
        raise ValueError(f"stack {stack_id} cannot run on this engine module: {'; '.join(bad)}")


def stack_document(raw: bytes, root: Path) -> dict:
    """Expand named research candidates over one unchanged frozen stack document."""
    document = json.loads(raw)
    if 'candidate_of' not in document:
        return document
    base = json.loads((root / f"{document['candidate_of']}.json").read_text())
    original = base['step']['models'][base['step']['selected']]
    return dict(base, stack_id=document['stack_id'], status_note=document['status_note'],
                step=dict(base['step'], selected=document['default_candidate'],
                          models={name: dict(original, **changes)
                                  for name, changes in document['candidates'].items()}))


def load_stack(stack_id: str, supported: dict, root: Path = PARAMS_DIR) -> Stack:
    file_id, _, selected = stack_id.partition(":")
    path = Path(root) / f"{file_id}.json"
    raw = path.read_bytes()
    d = stack_document(raw, Path(root))
    if d["stack_id"] != file_id:
        raise ValueError(f"{path} declares stack_id {d['stack_id']!r}")
    if selected:
        d["step"] = dict(d["step"], selected=selected)
    if d["status"] not in STATUSES:
        raise ValueError(f"{path}: status {d['status']!r} not in {STATUSES}")
    for name, m in d["step"]["models"].items():
        if d["stack"].get("cache_layout") == "hybrid" and m["form"] != "hybrid_op":
            raise ValueError("hybrid stacks require calibrated hybrid_op tables; legacy forms are plumbing-only")
        if m["form"] not in FORMS:
            raise ValueError(f"{path}: step model {name} has form {m['form']!r}, not one of {FORMS}")
        if m["form"] == "hybrid_op":
            from serving_sim.engine.hybrid_stepmodel import validate_tables
            validate_tables(m)
            if d["stack"].get("cache_layout") != "hybrid":
                raise ValueError("hybrid_op requires a declared hybrid cache layout")
            if d["stack"].get("physical_layout") != m["physical_layout"]:
                raise ValueError("hybrid table and stack physical layouts differ")
        if ("num_experts" in m) == bool(d["stack"]["dense"]):
            raise ValueError(f"{path}: step model {name} {'has' if 'num_experts' in m else 'lacks'} the "
                             f"expert-coverage term, and the stack's descriptor says dense {d['stack']['dense']}")
        for k in ("num_experts", "experts_per_token"):
            if k in m and m[k] != d["stack"].get(k):
                raise ValueError(f"{path}: step model {name} has {k} {m[k]}, the descriptor {d['stack'].get(k)}")
    if d["step"]["selected"] not in d["step"]["models"]:
        raise ValueError(f"{path}: selected step model {d['step']['selected']!r} is not in step.models")
    check_descriptor(stack_id, d["stack"], supported)
    return Stack(stack_id, d["status"], d["stack"], d["memory"], d["step"], d["tier"], d["frontend"], d["client"],
                 d.get("transfer", {}), d.get("engine_loop", {}))
