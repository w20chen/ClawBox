"""TraceLab generated workload specifications; source shapes are validated by the renderer."""
from __future__ import annotations
import json
from pathlib import Path
import numpy as np


def write_spec(d: Path, name: str, generator: str, source: str, **params) -> None:
    if generator != 'tracelab':
        raise ValueError('only the TraceLab generator is included')
    (d / f'{name}_spec.json').write_text(json.dumps(dict(generator=generator, source=source, **params), indent=1))


def build(d: Path, name: str) -> tuple[np.ndarray, dict]:
    spec = json.loads((d / f'{name}_spec.json').read_text())
    src = d / spec.pop('source')
    spec.pop('md5', None)  # historical source metadata is not recomputed
    with np.load(src) as z:
        arrays = {k: z[k] for k in z.files if k != 'meta'}
        meta = json.loads(str(z['meta']))
        if 'token_file' in meta:
            arrays['ids'] = np.load(d / meta['token_file'], mmap_mode='r')
    return GENERATORS[spec.pop('generator')](arrays, **spec)


def poisson(rng: np.random.Generator, rate: float, duration_s: float) -> list[float]:
    """Arrival times of a Poisson process of `rate` per second over [0, duration_s), drawn from `rng`."""
    t, out = 0.0, []
    while True:
        t += rng.exponential(1.0 / rate)
        if t >= duration_s:
            return out
        out.append(t)


def tracelab(src: dict, **params) -> tuple[np.ndarray, dict]:
    """Assemble a rendered TraceLab source using the shared piece arrival construction."""
    from serving_sim.workload.tracelab_trace import generate
    return generate(src, **params)


GENERATORS = {'tracelab': tracelab}
