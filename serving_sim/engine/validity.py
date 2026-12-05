"""Runtime provenance, scoped to the current simulation rather than global warning filters."""
from contextvars import ContextVar
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from serving_sim.client.client import Sim
from serving_sim.engine.topology import warn

current = ContextVar('simulation_validity', default=None)


def note(message: str) -> None:
    record = current.get()
    if record is not None:
        warn(record, message)


def fit_coverage(sim: "Sim") -> dict:
    """Report occupied fit cells without changing costs or the event queue.

    The context coordinate is max(mean decode context, prefill attention work /
    prefill tokens), the two context means recorded in both historical and current
    step logs. This is aggregate-composition coverage, not maximum-context or
    heterogeneous-length coverage. Empty steps have no model-composition cell.
    """
    from serving_sim.engine.coverage import summarize
    reports = []
    if not hasattr(sim, '_fit_coverage_offsets'):
        sim._fit_coverage_offsets = {}
    for engine in sim.engines:
        stack = getattr(engine, 'e', {}).get('stack', sim.cfg.get('stack'))
        log = engine.steps_log
        offset, previous_card = sim._fit_coverage_offsets.get(engine.idx, (0, None))
        rows = ((r[2], r[3], r[4], r[14], r[15], max(0., r[1]-r[13]))
                for r in log.rows(offset))
        card = dict(card=engine.idx, **summarize(stack, rows, previous_card))
        sim._fit_coverage_offsets[engine.idx] = (len(log), card)
        reports.append(card)
    known = all(r['available'] for r in reports)
    steps = sum(r['steps'] for r in reports)
    seconds = sum(r['step_time_s'] for r in reports)
    outside = sum(r['outside_steps'] for r in reports if r['available'])
    outside_s = sum(r['outside_step_time_s'] for r in reports if r['available'])
    report = dict(cards=reports, steps=steps, step_time_s=seconds, available=known,
                  outside_step_share=outside/steps if known and steps else (0. if known else None),
                  outside_step_time_share=outside_s/seconds if known and seconds else (0. if known else None))
    record = sim.cfg.setdefault('validity', dict(cards=[], links=[], warnings=[], prediction=True))
    record['fit_coverage'] = report
    message = 'fit coverage: simulated steps fall outside occupied fit cells; see validity.json'
    if outside and not getattr(sim, '_fit_coverage_warned', False):
        if message not in record['warnings']:
            record['warnings'].append(message)
        print('WARNING: ' + message, flush=True)
        sim._fit_coverage_warned = True
    return report
