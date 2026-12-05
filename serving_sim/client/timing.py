"""Measured request and stream boundaries; legacy stacks retain their return delay."""
from __future__ import annotations
from typing import Any


def return_delay(params: dict, cfg: dict, prompt_tokens: Any = 0, *, stream: bool = False,
                 terminal: Any = False, echo_prompt: bool = True) -> Any:
    """Seconds to stream delivery or completed response, scalar or NumPy prompt counts.

    Prompt-id echo is terminal-chunk work (Dynamo extensions.rs:812-820).
    An explicit client_return_s remains a caller override for both boundaries.
    """
    if 'client_return_s' in cfg:
        return cfg['client_return_s']
    if 'transport' not in params:
        return params['client_return_s']
    if params['transport'].get('protocol') != 'terminal_echo':
        raise ValueError('Interim transport convention: use its original code revision or the recorded delivery projection')
    if stream:
        return params['frontend_return_s'] + (params['frontend_return_s_per_ktok'] * prompt_tokens * terminal / 1000
                                              if echo_prompt else 0.)
    return params['client_return_s'] + (params['client_return_s_per_ktok'] * prompt_tokens / 1000
                                       if echo_prompt else 0.)
