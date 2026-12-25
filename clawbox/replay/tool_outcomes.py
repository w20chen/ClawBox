"""Classify replay Tool failures without making them task-validation verdicts."""
from __future__ import annotations

import json
import re
from pathlib import Path

from .model_gateway import DEFERRED_TOOL_TIMEOUT_PREFIX
from .trace import load_trace


_DEFERRED_TIMEOUT_COMMAND = re.compile(
    rf"\A{re.escape(DEFERRED_TOOL_TIMEOUT_PREFIX)}\d+\n"
)


def _unwrap_deferred_timeout(command: object) -> tuple[object, int]:
    """Return the trace command and lines added by the replay transport."""
    if not isinstance(command, str):
        return command, 0
    match = _DEFERRED_TIMEOUT_COMMAND.match(command)
    if match is None:
        return command, 0
    prefix = match.group(0)
    return command[len(prefix):], prefix.count("\n")


def _remove_wrapper_line_offset(text: str, lines: int) -> str:
    """Undo shell line-number changes caused only by the timeout wrapper."""
    if lines == 0:
        return text

    def shift(match: re.Match[str]) -> str:
        return f"{match[1]}{max(1, int(match[2]) - lines)}{match[3]}"

    return re.sub(r"(?m)^(\S*\bsh: )(\d+)(: )", shift, text)


def _failure(text: str, code: int | None = None) -> tuple[int, str] | None:
    text = text.replace("\r\n", "\n")
    # Imported research responses may append advice after the actual exit
    # marker. The advice is presentation, not evidence that the call succeeded.
    text = re.sub(
        r"\n\n\[Analyze the error above and try a different approach\.\]\s*$",
        "", text,
    )
    # Research tool imports preserve the original error in the next request.
    directory = re.fullmatch(
        r"Error: Directory not found: ([^\n]+)(?:\n\n\[Analyze the error above and try a different approach\.\])?",
        text.strip(),
    )
    if directory:
        return (1, "missing-directory:" + directory[1]) if code in (None, 1) else None
    exit_match = re.search(r"(?:\A|\n+)(?:Exit code: (\d+)|\(Command exited with code (\d+)\))\s*$", text)
    if exit_match:
        recorded_code = int(exit_match[1] or exit_match[2])
        if code is not None and code != recorded_code:
            return None
        code = recorded_code
        text = text[:exit_match.start()]
    if code is None or code == 0:
        return None
    # The importer translates list_dir into a native Python exec.
    missing = re.search(r"FileNotFoundError: \[Errno 2\] No such file or directory: '([^'\n]+)'\s*$", text)
    if missing:
        return code, "missing-directory:" + missing[1]
    return code, text.strip()


def _comparison_text(text: str, command: str) -> str:
    """Remove presentation fields, retaining diagnostics and test outcomes."""
    text = text.replace("\r\n", "\n")
    # Shells report the line within their generated script. Wrappers and
    # multiline transport can change that line without changing the failure.
    text = re.sub(r"(?m)^(\S*sh: )\d+(: )", r"\1<line>\2", text)
    text = re.sub(r"(?m)^(Ran \d+ tests? in )\d+(?:\.\d+)?s$", r"\1<elapsed>s", text)
    text = re.sub(
        r"(?m)^(=+ [^\n]+ in )\d+(?:\.\d+)?s( =+)$", r"\1<elapsed>s\2", text,
    )
    text = re.sub(
        r"(?m)^((?:\d+ (?:failed|passed|errors?|warnings?|skipped|xfailed|xpassed))"
        r"(?:, \d+ (?:failed|passed|errors?|warnings?|skipped|xfailed|xpassed))* in )"
        r"\d+(?:\.\d+)?s$",
        r"\1<elapsed>s", text,
    )
    # A package banner is not the exception. Changed failures below it still
    # have to agree, including their traceback, test counts, and exit code.
    text = re.sub(r"(?m)^(platform [^\n]*, pytest-)\S+(, pluggy-)\S+", r"\1<version>\2<version>", text)
    text = re.sub(r"(?m)^Using --randomly-seed=\d+\n?", "", text)
    text = re.sub(
        r"(?m)^plugins: (.+)$",
        lambda match: "plugins: " + ", ".join(sorted(match[1].split(", "))), text,
    )
    text = re.sub(r"(\.cpython-\d+-)(?:x86_64|aarch64)(-linux-gnu\.so)", r"\1<arch>\2", text)
    # Default object reprs expose process-specific addresses without changing
    # the exception or tested outcome.
    text = re.sub(r"(?<= at )0x[0-9a-fA-F]+", "<address>", text)
    if command.lstrip().startswith("ls "):
        # Preserve path, link target, permission bits, owner and group. File
        # sizes/date and the SELinux indicator vary across native task images.
        text = re.sub(
            r"(?m)^([bcdlps-][rwxStTs-]{9})\.?\s+(\d+\s+\S+\s+\S+)\s+\d+\s+"
            r"[A-Z][a-z]{2}\s+\d+\s+[\d:]+\s+(.+)$",
            r"\1 \2 <size> <date> \3", text,
        )
    if "git status --short" in command:
        text = re.sub(r"(?m)^\?\? openclaw-ssh-shared-[0-9a-f]+/\n?", "", text)
    if re.search(r"(?:^|[;&|]\s*)find\s+/\s", command) and "pytest" in command:
        # These two recorded diagnostics searched the whole generation host and
        # printed unrelated runner/cache files. Retain the task interpreter's
        # pytest path and every non-path diagnostic; later replay calls execute
        # this exact /opt/conda path.
        text = "\n".join(
            line for line in text.splitlines()
            if not line.startswith("/")
            or line == "/opt/conda/envs/testbed/bin/pytest"
        )
    return text.strip()


def _find_listing_equivalent(left: str, right: str, command: str) -> bool:
    """Compare find output without treating path order as command failure."""
    if not re.search(r"(?:^|[;&|]\s*)find\s+/\S*", command):
        return False

    def split(text: str) -> tuple[set[str], list[str]]:
        paths: set[str] = set()
        diagnostics: list[str] = []
        for line in text.splitlines():
            if line.startswith("/"):
                paths.add(re.sub(
                    r"(?i)(?<![\w])(?:amd64|x86_64|aarch64|arm64)(?![\w])",
                    "<arch>", line,
                ))
            else:
                diagnostics.append(line)
        return paths, diagnostics

    expected_paths, expected_diagnostics = split(left)
    actual_paths, actual_diagnostics = split(right)
    if expected_diagnostics != actual_diagnostics or not expected_paths:
        return False
    whole_host = bool(re.search(r"(?:^|[;&|]\s*)find\s+/\s", command))
    return (
        expected_paths.issubset(actual_paths)
        if whole_host else expected_paths == actual_paths
    )


def _pytest_outcome_signature(text: str) -> tuple[tuple[tuple[str, int], ...], tuple[str, ...]] | None:
    """Return order-insensitive pytest failures while retaining their detail."""
    summaries = [
        line for line in text.splitlines()
        if re.match(r"^=+ .+ =+$", line)
        and re.search(r"\b\d+ (?:failed|passed|errors?|warnings?|skipped|xfailed|xpassed)\b", line)
    ]
    if not summaries:
        return None
    counts: dict[str, int] = {}
    for count, kind in re.findall(
        r"\b(\d+) (failed|passed|errors?|warnings?|skipped|xfailed|xpassed)\b",
        summaries[-1],
    ):
        counts[{"errors": "error", "warnings": "warning"}.get(kind, kind)] = int(count)
    if not counts or not (counts.get("failed", 0) or counts.get("error", 0)):
        return None
    outcomes = tuple(sorted(re.findall(r"(?m)^(?:FAILED|ERROR)\s+[^\n]+$", text)))
    if not outcomes:
        return None
    return tuple(sorted(counts.items())), outcomes


def _pytest_failure_counts(text: str) -> tuple[tuple[str, int], ...] | None:
    """Return the final pytest counts even when its short summary was truncated."""
    summaries = [
        line for line in text.splitlines()
        if re.match(r"^=+ .+ =+$", line)
        and re.search(r"\b\d+ (?:failed|passed|errors?|warnings?|skipped|xfailed|xpassed)\b", line)
    ]
    if not summaries:
        return None
    counts = {
        {"errors": "error", "warnings": "warning"}.get(kind, kind): int(count)
        for count, kind in re.findall(
            r"\b(\d+) (failed|passed|errors?|warnings?|skipped|xfailed|xpassed)\b",
            summaries[-1],
        )
    }
    if not (counts.get("failed", 0) or counts.get("error", 0)):
        return None
    return tuple(sorted(counts.items()))


def _truncated_pytest_failure_equivalent(left: str, right: str) -> bool:
    """Match randomized pytest failures using only evidence retained in a trace."""
    if _pytest_failure_counts(left) != _pytest_failure_counts(right):
        return False
    retained_failures = set(re.findall(
        r"(?m)^([^\n]+::[^\n]+?)\s+FAILED\s+\[\s*\d+%\]$", left,
    ))
    replay_failures = set(re.findall(
        r"(?m)^([^\n]+::[^\n]+?)\s+FAILED\s+\[\s*\d+%\]$", right,
    ))
    if not retained_failures or not retained_failures.issubset(replay_failures):
        return False
    exception_lines = re.compile(
        r"(?m)^\s*(?:E\s+|\|\s+|\+\s+)?"
        r"([A-Za-z_][\w.]+(?:Error|Exception|Warning)(?::[^\n]*)?)\s*$"
    )
    expected_exceptions = set(exception_lines.findall(left))
    return bool(expected_exceptions) and expected_exceptions == set(exception_lines.findall(right))


def _load_sensitive_timing_assertion(text: str, command: str) -> dict | None:
    """Recognize one pytest wall-clock ceiling failure, without hiding test errors."""
    if not re.search(r"(?:^|\s)-m\s+pytest(?:\s|$)|(?:^|[\s/])pytest(?:\s|$)", command):
        return None
    counts = dict(_pytest_failure_counts(text) or ())
    if counts.get("failed") != 1 or counts.get("error", 0):
        return None
    failures = re.findall(r"(?m)^FAILED\s+([^\s]+)(?:\s+-.*)?$", text)
    if len(failures) != 1:
        return None
    # Require the retained source excerpt to show that the compared value is
    # elapsed wall time. A generic numerical upper-bound assertion can be a
    # real functional regression and must remain fatal.
    if not re.search(
        r"(?m)^>\s*.*(?:time\.time|time\.monotonic|time\.perf_counter)\(\).*",
        text,
    ):
        return None
    assertion = re.search(
        r"AssertionError:\s*([0-9]+(?:\.[0-9]+)?) not less than or equal to "
        r"([0-9]+(?:\.[0-9]+)?)",
        text,
    )
    if assertion is None:
        return None
    return {
        "classification": "load_sensitive_wall_clock_assertion",
        "test": failures[0],
        "observed_seconds": float(assertion[1]),
        "limit_seconds": float(assertion[2]),
    }


def _equivalent_failure(expected: tuple[int, str], actual: tuple[int, str] | None,
                        command: str) -> bool:
    if actual is None or actual[0] != expected[0]:
        return False
    left, right = (_comparison_text(value[1], command) for value in (expected, actual))
    if left == right:
        return True
    if _find_listing_equivalent(left, right, command):
        return True
    # pytest-randomly and parallel collection can reorder progress, tracebacks,
    # and the final FAILED lines. Accept only an identical final count and the
    # identical detailed FAILED/ERROR lines as an unordered set.
    left_pytest = _pytest_outcome_signature(left)
    if left_pytest is not None and left_pytest == _pytest_outcome_signature(right):
        return True
    # Research recordings may omit a middle block. Match both retained ends;
    # never use a truncation marker to excuse a new exception in the output.
    marker = re.search(r"\n\n\.\.\. \(\d+ chars truncated\) \.\.\.\n\n", left)
    if marker is None or re.search(r"chars truncated", left[marker.end():]):
        return False
    if _truncated_pytest_failure_equivalent(left, right):
        return True
    diagnostics = r"(?m)^(?:E\s+)?(?:[\w.]+(?:Error|Exception|Warning)|FAILED|ERROR|FAIL:)[^\n]*"
    if re.findall(diagnostics, left) != re.findall(diagnostics, right):
        return False
    return right.startswith(left[:marker.start()]) and right.endswith(left[marker.end():])


def match_recorded_tool_failures(
    trace: Path, spans: list[dict], *, session_id: str, reported_failures: int,
    harmless_failures: list[dict] | None = None,
    unexpected_failures: list[dict] | None = None,
) -> list[dict]:
    return match_tool_failures(load_trace(trace), spans, session_id=session_id,
        reported_failures=reported_failures, harmless_failures=harmless_failures,
        unexpected_failures=unexpected_failures)


def match_tool_failures(
    actions, spans: list[dict], *, session_id: str, reported_failures: int,
    harmless_failures: list[dict] | None = None,
    unexpected_failures: list[dict] | None = None,
) -> list[dict]:
    """Audit native replay execution, separating workload from output changes.

    Audit callers remain strict when ``unexpected_failures`` is omitted. The
    experiment worker supplies that sink so divergences are reported while the
    trace continues. In that mode output equality is not required: equal test
    workloads can have different assertions, and unknown changes are reported
    as unverified rather than as proven harmful. Native artifact validation and
    replay completeness still establish actual execution and call coverage.
    """
    ignored = harmless_failures if harmless_failures is not None else []
    expected = {}
    recorded_commands = {}
    recorded_outputs = {}
    for action, following in zip(actions, actions[1:]):
        calls = action.output.get("tool_calls") or []
        messages = following.input
        assistants = [i for i, item in enumerate(messages)
                      if item.get("role") == "assistant" and item.get("tool_calls")]
        if not assistants:
            continue
        index = assistants[-1]
        original_calls = messages[index]["tool_calls"]
        results = {item.get("tool_call_id"): item.get("content")
                   for item in messages[index + 1:] if item.get("role") == "tool"}
        if len(calls) != len(original_calls):
            continue
        for call, original in zip(calls, original_calls):
            function = call.get("function") or {}
            if function.get("name") != "exec":
                continue
            args = function.get("arguments")
            args = json.loads(args) if isinstance(args, str) else args
            content = results.get(original.get("id"))
            if not isinstance(args, dict) or not isinstance(content, str):
                continue
            identity = call.get("id")
            if identity in recorded_commands:
                raise ValueError("recorded Tool call IDs are not unique")
            recorded_commands[identity] = args.get("command")
            recorded_outputs[identity] = content
            failure = _failure(content)
            if failure:
                expected[identity] = (args.get("command"), failure)

    matched = []
    for span in spans:
        if span.get("session_id") != session_id:
            continue
        output = span.get("output") or {}
        code = output.get("exit_code")
        if span.get("status", {}).get("code") == "ok" and code in (None, 0):
            continue
        identity = span.get("span_id")
        result = output.get("result") or {}
        details = result.get("details") or {}
        text = details.get("aggregated")
        if not isinstance(text, str):
            text = "\n".join(item.get("text", "") for item in result.get("content", []) if item.get("type") == "text")
        execution = span.get("execution") or {}
        command = execution.get("requested_command") or execution.get("payload_command")
        command, wrapper_lines = _unwrap_deferred_timeout(command)
        if wrapper_lines:
            text = _remove_wrapper_line_offset(text, wrapper_lines)
        evidence = expected.get(identity)
        timing_flake = None
        if (
            evidence is None
            and type(code) is int
            and code == 1
            and not details.get("noOutputTimedOut")
            and not details.get("exitSignal")
            and recorded_commands.get(identity) == command
        ):
            timing_flake = _load_sensitive_timing_assertion(text, command)
        if timing_flake is not None:
            item = {"call_id": identity, "exit_code": code, **timing_flake}
            ignored.append(item)
            continue
        reason = None
        if not evidence:
            reason = "recorded_call_did_not_fail"
        elif type(code) is not int:
            reason = "observed_exit_code_missing"
        elif code == 0:
            reason = "observed_failure_has_zero_exit_code"
        elif details.get("noOutputTimedOut"):
            reason = "observed_no_output_timeout"
        elif details.get("exitSignal"):
            reason = "observed_process_signal"
        elif command != evidence[0]:
            reason = "requested_command_changed"
        elif not _equivalent_failure(evidence[1], _failure(text, code), command):
            reason = "failure_outcome_changed"
        if reason is not None:
            if unexpected_failures is None:
                raise ValueError(f"unexpected replay Tool failure: {identity}")
            recorded_failure = evidence[1] if evidence else None
            assessment = None
            if (reason in {"recorded_call_did_not_fail", "failure_outcome_changed"}
                    and identity in recorded_commands
                    and command == recorded_commands[identity]
                    and type(code) is int and code != 0
                    and not details.get("noOutputTimedOut") and not details.get("exitSignal")
                    and execution.get("execution_id")):
                assessment = _workload_output_assessment(recorded_outputs[identity], text, code)
            if assessment is not None and assessment['classification'] == 'executed_workload_output_variation':
                ignored.append({'call_id': identity, 'exit_code': code, **assessment})
                continue
            unexpected_failures.append({
                "call_id": identity,
                "classification": (assessment or {}).get('classification', "harmful_replay_tool_divergence"),
                "reason": reason,
                **({'workload_assessment': assessment} if assessment is not None else {}),
                "command": command,
                "observed_exit_code": code,
                "recorded_exit_code": recorded_failure[0] if recorded_failure else 0,
                "observed_error_excerpt": text[-2000:],
                "recorded_error_excerpt": (
                    recorded_failure[1][-2000:] if recorded_failure else ""
                ),
            })
            continue
        matched.append({"call_id": identity, "exit_code": code,
                        "recorded_error": evidence[1][1]})
    # OpenClaw's ``toolSummary.failures`` is a final-answer warning-group
    # signal, not a count of failed Tool spans. One warning can summarize a
    # chain of failed commands. Every observed failed span is matched above;
    # require evidence on both sides without equating their cardinalities.
    if reported_failures < 1:
        raise ValueError("OpenClaw did not report a Tool failure signal")
    if not matched and not ignored and not unexpected_failures:
        if unexpected_failures is None:
            raise ValueError("Runtime Tool failure evidence does not cover OpenClaw failure signal")
        unexpected_failures.append({
            "call_id": None,
            "classification": "harmful_replay_tool_divergence",
            "reason": "runtime_failure_evidence_missing",
            "command": None,
            "observed_exit_code": None,
            "recorded_exit_code": None,
            "observed_error_excerpt": "",
            "recorded_error_excerpt": "",
        })
    return matched


def _executed_test_counts(text: str) -> dict | None:
    """Read workload counts, never test names, assertions or traceback text."""
    summaries = re.findall(
        r'(?m)^.*?((?:\d+ (?:passed|failed|skipped|xfailed|xpassed|errors?|warnings?|deselected)(?:, )?)+) in [\d.]+s[^\n]*$',
        text,
    )
    if summaries:
        counts = {kind.rstrip('s') if kind in {'errors', 'warnings'} else kind: int(n)
                  for n, kind in re.findall(r'(\d+) (passed|failed|skipped|xfailed|xpassed|errors?|warnings?|deselected)', summaries[-1])}
        return {'framework': 'pytest',
                'executed': sum(counts.get(k, 0) for k in ('passed', 'failed', 'xfailed', 'xpassed')),
                'skipped': counts.get('skipped', 0), 'errors': counts.get('error', 0),
                'deselected': counts.get('deselected', 0)}
    if re.search(r'(?m)^.*\bno tests ran in [\d.]+s', text):
        return {'framework': 'pytest', 'executed': 0, 'skipped': 0, 'errors': 0, 'deselected': 0}
    match = re.search(r'(?m)^Ran (\d+) tests? in [\d.]+s$', text)
    if match and '_FailedTest' not in text:
        return {'framework': 'unittest', 'executed': int(match[1])}
    return None


def _workload_output_assessment(recorded: str, observed: str, code: int) -> dict:
    """Conservative semantic assessment after command/native identity checks.

    Equal execution counts permit different test outcomes. A missing interpreter,
    failed installation or early collection abort is a real workload problem.
    Unknown changes retain their evidence; they are not silently certified.
    """
    before, after = _executed_test_counts(recorded), _executed_test_counts(observed)
    counts = {'recorded_tests': before, 'observed_tests': after}
    if code in {124, 137, 139, 143}:
        return dict(classification='harmful_replay_tool_divergence', workload_reason='execution_interrupted', **counts)
    if before is not None and after == before:
        return dict(classification='executed_workload_output_variation',
                    workload_reason='same_test_workload_counts', **counts)
    if before is not None and before['executed'] > 0 and (after is None or after['executed'] == 0):
        return dict(classification='harmful_replay_tool_divergence',
                    workload_reason='recorded_tests_not_executed', **counts)
    # Successful test bodies followed by a different assertion result are not
    # dependency failures merely because the traceback quotes an import.
    if after is None or after['executed'] == 0:
        blockers = (
            ('dependency_or_interpreter_missing', r'ModuleNotFoundError:|ImportError:|No module named |(?:command )?not found|cannot import name'),
            ('installation_failed', r'ERROR: (?:Could not install|Could not find|No matching distribution|Failed building)|too many 50[234] error responses'),
            ('test_collection_failed', r'Interrupted: .*errors? during collection|ERROR: (?:not found:|unrecognized arguments:)'),
        )
        for reason, pattern in blockers:
            if re.search(pattern, observed):
                return dict(classification='harmful_replay_tool_divergence', workload_reason=reason, **counts)
    # The same failing application frame proves the recorded script reached
    # the same operation; interpreter-specific traceback formatting is immaterial.
    frames = lambda text: re.findall(r'(?m)^\s*File "(/testbed/[^"\n]+)", line \d+, in ([^\n]+)', text)
    old_frames, new_frames = frames(recorded), frames(observed)
    if (old_frames and new_frames and old_frames[-1] == new_frames[-1]
            and before is None and after is None):
        old_error = re.findall(r'(?m)^([\w.]+(?:Error|Exception)):', recorded)
        new_error = re.findall(r'(?m)^([\w.]+(?:Error|Exception)):', observed)
        if old_error and new_error and old_error[-1] == new_error[-1]:
            return dict(classification='executed_workload_output_variation',
                        workload_reason='same_application_failure_site')
    return dict(classification='replay_workload_unverified',
                workload_reason=('test_workload_counts_changed' if before is not None or after is not None
                                 else 'output_changed_without_workload_proof'), **counts)
