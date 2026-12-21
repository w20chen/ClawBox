"""One CPU return update per eligible exec, using existing host knowledge."""
import math
from typing import NamedTuple


class ExecEtaPolicy(NamedTuple):
    conditional: bool = False
    p90: bool = False
    horizon: float = 5.
    silent: bool = False

    @property
    def enabled(self):
        return self.conditional or self.p90 or self.silent


CHECK_SECONDS = 10.0
VALID_SECONDS = 5.0
SILENT_REMAINING = 10.0


def public_exec_tail(tool_kb):
    """Compute once per KB owner. Public seed evidence is immutable across sessions."""
    from tool_resource.runtime_kb import ToolCallQuery

    sample = tool_kb.predict_load_samples(ToolCallQuery('', 'exec', None, 0.0)).get('duration_ms')
    if not sample or tuple(sample['context']) != ('public', 'tool_name'):
        return None
    tail = [ms / 1000 for ms in sample['values'] if ms > CHECK_SECONDS * 1000]
    if len(tail) < 3:
        return None
    return math.fsum(tail) / len(tail) - CHECK_SECONDS


def eligible(models):
    """Only the broad ToolKB fallback, never replace a command-specific forecast."""
    if models['lattice']['targets']['duration_ms']['status'] == 'available':
        return False
    target = models['tool']['targets']['duration_ms']
    return (target['status'] == 'available'
            and target['context'] == ['public', 'tool_name']
            and 0 < target['p50'] <= CHECK_SECONDS * 1000)


def remaining_at_p50(p50: float, p90_ms: float | None, horizon: float) -> float | None:
    if (p50 <= CHECK_SECONDS or not isinstance(p90_ms, (int, float))
            or not math.isfinite(p90_ms)):
        return None
    remaining = p90_ms / 1000. - p50
    return remaining if remaining > horizon else None


def revision(remaining: float, delay: float, horizon: float, *, extend: bool = False) -> dict | None:
    # Preserve the callback deadline. A longer lease never moves the predicted return.
    if delay >= VALID_SECONDS or remaining - delay <= horizon:
        return None
    validity = VALID_SECONDS
    if extend:
        validity = max(validity, min(10., remaining - horizon))
    return dict(remaining_s=remaining - delay, valid_for_s=validity - delay)
