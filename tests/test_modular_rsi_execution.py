"""Sampled execution checks are independent of solving and grading success."""

import asyncio

import pytest
from test_modular_rsi import script, setup

from flashrsi.algorithms.modular_rsi import _mcp
from flashrsi.core import Trajectory


def failure(error, *messages):
    return Trajectory(status="error", error_message=error, messages=messages)


@pytest.fixture
def gate(tmp_path, monkeypatch):
    algo = setup(tmp_path, script)
    records = []
    monkeypatch.setattr(
        algo, "_record", lambda kind, data: records.append((kind, data))
    )

    def check(*responses):
        responses = iter(responses)

        async def run(prompt, working_dir=None):
            return next(responses)

        monkeypatch.setattr(algo.target, "_run", run)
        passed = asyncio.run(
            algo._execution_gate(
                algo.target.snapshot, algo.benchmark.train[:2], "integration"
            )
        )
        kind, result = records[-1]
        assert kind == "gate" and result["passed"] is passed
        return result

    return algo, check


@pytest.mark.parametrize(
    "row",
    [
        failure('{"code":"TURN_LIMIT_EXCEEDED","retryable":false}'),
        failure("max_turns"),
        failure("Reached maximum number of turns (30)"),
        failure("stopped", {"type": "NativeBudgetOutcome", "reason": "turn_limit"}),
        failure("stopped", {"type": "ResultMessage", "subtype": "error_max_turns"}),
    ],
)
def test_turn_limit_passes_execution_but_stays_a_solver_failure(gate, row):
    algo, check = gate
    result = check(row, row, row, row)
    assert result["passed"] and result["outcome"] == "passed"
    assert result["attempts"] == [
        {"task_ids": ["e0", "e1"], "outcomes": {"e0": "turn_limit", "e1": "turn_limit"}}
    ]
    groups = asyncio.run(
        algo._contrast(
            algo.target.snapshot, algo.benchmark.train[:1], {}, "integration"
        )
    )
    assert groups[0]["group"] == "negative"
    for trace in groups[0]["failures"]:
        assert trace["status"] == "error"
        assert trace["error_message"] == row.error_message
        assert trace["metrics"]["accuracy"] == 0


@pytest.mark.parametrize(
    "row",
    [
        failure('{"code":"MAX_ITERATIONS_REACHED"}'),
        failure('{"code":"RUNTIME_ERROR","message":"max_turns"}'),
        failure('{"code":"TURN_LIMIT_EXCEEDED"'),
        failure("Traceback: RuntimeError: reached maximum number of turns (30)"),
        failure("NameError: missing function"),
        failure("execution protocol broken"),
        failure("output token limit reached"),
        failure(
            "max_turns", {"type": "HarborVerifier", "exception_type": "ProtocolError"}
        ),
        failure(
            "max_turns", {"type": "HarborVerifier", "artifact_error": "archive failed"}
        ),
        failure(
            "no result",
            {"type": "ResultMessage", "subtype": "error_max_turns"},
            {"type": "HarborVerifier", "error": "no result"},
        ),
    ],
)
def test_hard_or_unknown_errors_take_precedence_over_retry(gate, row):
    _, check = gate
    result = check(failure('{"code":"TIMEOUT"}'), row)
    assert not result["passed"] and result["outcome"] == "failed"
    assert len(result["attempts"]) == 1
    assert result["attempts"][0]["outcomes"] == {"e0": "infrastructure", "e1": "error"}


@pytest.mark.parametrize(
    "row",
    [
        failure('{"code":"TIMEOUT"}'),
        failure('{"code":"RATE_LIMIT_EXCEEDED"}'),
        failure("MiniAgent timed out after 5s"),
        failure(
            "startup timed out",
            {
                "type": "HarborVerifier",
                "exception_type": "EnvironmentStartTimeoutError",
            },
        ),
        failure(
            "max_turns",
            {"type": "HarborVerifier", "exception_type": "SandboxException"},
        ),
    ],
)
def test_retry_only_affected_tasks_once(gate, row):
    _, check = gate
    result = check(Trajectory(output="0"), row, failure("max_turns"))
    assert result["passed"]
    assert [a["task_ids"] for a in result["attempts"]] == [["e0", "e1"], ["e1"]]
    result = check(row, Trajectory(), row)
    assert not result["passed"] and result["outcome"] == "inconclusive"
    assert [a["task_ids"] for a in result["attempts"]] == [["e0", "e1"], ["e0"]]


@pytest.mark.parametrize("error", [TimeoutError, ConnectionError])
def test_batch_transport_failure_retries_same_sample_once(gate, monkeypatch, error):
    algo, check = gate
    batches = []

    async def outage(tasks, *, snapshot):
        batches.append([t.task_id for t in tasks])
        raise error("connection unavailable")

    monkeypatch.setattr(algo.target, "rollout", outage)
    result = check()
    assert not result["passed"] and result["outcome"] == "inconclusive"
    assert batches == [["e0", "e1"], ["e0", "e1"]]


def test_mcp_checks_use_only_last_attempt_for_each_task(gate, monkeypatch):
    _, check = gate
    monkeypatch.setattr(
        _mcp,
        "required",
        lambda *args: {"required_servers": ["s"], "removed_servers": []},
    )
    status = {
        "type": "MCPStatus",
        "servers": [{"name": "s", "status": "connected", "tools": ["t"]}],
        "successful_calls": ["mcp__s__t"],
    }
    called = Trajectory(messages=(status,))
    idle = Trajectory(messages=({**status, "successful_calls": []},))
    timeout = failure('{"code":"TIMEOUT"}', status)
    assert check(called, timeout, idle)["passed"]
    assert check(idle, timeout, idle)["outcome"] == "failed"
    assert check(called, failure("max_turns"))["outcome"] == "failed"
