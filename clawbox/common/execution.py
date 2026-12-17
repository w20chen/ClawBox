"""Shared command outcomes and VM lifecycle failures."""
from __future__ import annotations

from dataclasses import dataclass


class LifecycleError(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class CommandResult:
    exit_code: int
    stdout: str
    stderr: str
    duration_s: float
