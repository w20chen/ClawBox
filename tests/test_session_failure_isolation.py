from concurrent.futures import Future, ThreadPoolExecutor
from threading import Event
from types import SimpleNamespace

import pytest

from clawbox.experiments.worker import (
    ArmInfrastructureError, _ignore_scheduler_cleanup_conflict,
    collect_session_results, classify_arm_failure, _SessionDeadline,
)
from clawbox.experiments.results import FailureCategory


@pytest.mark.parametrize("error", [
    RuntimeError("guest OOM"), TimeoutError("command deadline"),
    ValueError("agent failed"),
])
def test_failed_agent_does_not_cancel_running_or_queued_siblings(error):
    failed_observed, healthy_started = Event(), Event()
    records, sessions, failures = [], [], []

    def healthy():
        healthy_started.set()
        assert failed_observed.wait(2)
        return {"valid": True, "agent": "running"}

    def fail():
        assert healthy_started.wait(2)
        raise error

    def emit(record):
        records.append(record)
        failed_observed.set()

    with ThreadPoolExecutor(2) as pool:
        running = pool.submit(healthy)
        failed = pool.submit(fail)
        queued = pool.submit(lambda: {"valid": True, "agent": "queued"})
        result = collect_session_results(
            {running: 0, failed: 1, queued: 2}, timeout=3,
            sessions=sessions, failures=failures,
            events=SimpleNamespace(write=emit), arm_id="arm",
            check_health=lambda: None,
        )
    assert result is error
    assert {s["agent"] for s in sessions} == {"running", "queued"}
    assert failures == records
    assert failures[0]["session_id"] == "arm-0001"
    assert "raise error" in failures[0]["traceback"]
    assert not any(f.cancelled() for f in (running, failed, queued))


def test_incomplete_cleanup_escapes_for_arm_shutdown():
    failed, pending = Future(), Future()
    failed.set_exception(ArmInfrastructureError("session cleanup incomplete"))
    with pytest.raises(ArmInfrastructureError, match="cleanup incomplete"):
        collect_session_results(
            {failed: 0, pending: 1}, timeout=1, sessions=[], failures=[],
            events=SimpleNamespace(write=lambda record: None), arm_id="arm",
            check_health=lambda: None,
        )
    assert not pending.done()


def test_shared_controller_failure_escapes_for_arm_shutdown():
    failed, pending = Future(), Future()
    failed.set_exception(ValueError("local command failed"))
    def check():
        raise ArmInfrastructureError("shared policy controller failed")
    with pytest.raises(ArmInfrastructureError, match="shared policy"):
        collect_session_results(
            {failed: 0, pending: 1}, timeout=1, sessions=[], failures=[],
            events=SimpleNamespace(write=lambda record: None), arm_id="arm",
            check_health=check,
        )


def test_arm_deadline_still_stops_unfinished_agents():
    with pytest.raises(TimeoutError):
        collect_session_results(
            {Future(): 0}, timeout=.01, sessions=[], failures=[],
            events=SimpleNamespace(write=lambda record: None), arm_id="arm",
            check_health=lambda: None,
        )


def test_cutoff_recovers_only_successful_cleanup_for_pre_cutoff_completions():
    futures = {Future(): i for i in range(7)}
    early, crossed, at_end, late, failed, cancelled, active = futures
    logs, sessions = [], []
    events = SimpleNamespace(write=logs.append)

    def result(slot, t):
        return dict(valid=True, session_id=slot, timeline={'session_complete_unix_s': t})

    early.set_result(result('early', 820.))
    with pytest.raises(_SessionDeadline, match='6 session futures unfinished') as deadline:
        collect_session_results(futures, timeout=.05, sessions=sessions, failures=[],
                                events=events, arm_id='arm', check_health=lambda: None)
    crossed.set_result(result('0528', 898.06))
    at_end.set_result(result('boundary', 900.))
    late.set_result(result('late', 900.1))
    failed.set_exception(ArmInfrastructureError('cleanup incomplete'))
    cancelled.cancel()
    timeout = deadline.value.settle(900., sessions, events)
    assert str(timeout) == '5 session futures unfinished'
    assert [x['session_id'] for x in sessions] == ['early', '0528']
    assert not active.done()
    assert logs == [dict(event='measurement_cleanup_settled', pending_at_cutoff=6,
                         completed_before_cutoff=['0528'], unfinished=5)]


def test_cutoff_does_not_change_unresolved_results():
    cancelled = Future()
    cancelled.cancel()
    deadline = _SessionDeadline({cancelled, Future()})
    assert deadline.settle(900., [], None) is deadline


def test_unknown_local_error_is_not_reported_as_shared_infrastructure_failure():
    assert classify_arm_failure(ValueError("bad response"), session_failure=True) == FailureCategory.AGENT
    assert classify_arm_failure(
        ValueError("bad response"), session_failure=True,
        infrastructure_error=ArmInfrastructureError("cleanup failed"),
    ) == FailureCategory.INFRASTRUCTURE


@pytest.mark.parametrize(("status", "policy", "session_failed", "expected"), [
    (409, "off", True, True),
    (409, "joint-kv", True, False),
    (409, "off", False, False),
    (500, "off", True, False),
])
def test_only_off_policy_failed_session_cleanup_ignores_terminal_conflict(
        status, policy, session_failed, expected):
    error = RuntimeError("scheduler rejected terminal signal")
    error.response = SimpleNamespace(status_code=status)
    assert _ignore_scheduler_cleanup_conflict(
        error, collaboration_policy=policy, session_failed=session_failed,
    ) is expected
