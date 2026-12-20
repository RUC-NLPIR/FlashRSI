"""AIDE² failure attribution through the native adapters, using only local stubs."""

import asyncio
import json
from dataclasses import replace

import pytest
from test_aide2 import Selection, records, search

from flashrsi.agents.jiuwenswarm import Client, JiuwenSwarm
from flashrsi.agents.miniagent import MiniAgent
from flashrsi.benchmarks.jobbench import JobBench
from flashrsi.core import Agent, Trajectory

GOOD = """async def run(**kwargs):
    return {"answer": "ok", "stop_reason": "completed", "usage": [], "turns": 1}
"""
SEED = GOOD.replace('"ok"', '"seed"')
CRASH = """async def run(**kwargs):
    return missing_target_helper()
"""
CONFLICT = """async def run(**kwargs):
    if kwargs["question"] == "X":
        return {"answer": "", "stop_reason": "invalid_execution_protocol",
                "messages": [{"type": "NativeBudgetOutcome", "reason": "turn_limit"}],
                "usage": [], "turns": 1}
    return {"answer": "ok", "stop_reason": "completed", "usage": [], "turns": 1}
"""


class Submissions(Selection):
    def grade(self, rows):
        assert tuple(row.task for row in rows) == self.dev
        return tuple(
            replace(row, metrics={"private": float(row.output == "ok")}) for row in rows
        )


class Rewriter(Agent):
    name = "rewriter"

    def __init__(self, edits):
        super().__init__()
        self.edits = iter(edits)
        self.parents = []

    async def _run(self, prompt, working_dir=None):
        code = working_dir / "runtime/agent.py"
        self.parents.append(code.read_text())
        code.write_text(next(self.edits), encoding="utf-8")
        return Trajectory(output="edited")


def runtime_search(root, *edits, target=MiniAgent, seed=SEED, repeats=1):
    source = root / "source"
    (source / "runtime").mkdir(parents=True)
    (source / "components.yaml").write_text(
        "code: ['runtime/**']\nconfig: [config.yaml]"
    )
    (source / "config.yaml").write_text("{}")
    (source / "runtime/__init__.py").touch()
    (source / "runtime/agent.py").write_text(seed)
    config = {
        "source_dir": str(source),
        "llm": {
            "model_name": "offline",
            "api_key": "offline-placeholder",
            "base_url": "https://offline.invalid/v1",
        },
        "max_turns": 5,
        "timeout": 20,
    }
    return search(
        {
            "target": target(config),
            "worker": Rewriter(edits),
            "benchmark": Submissions(),
        },
        root,
        max_steps=len(edits),
        num_rollouts=repeats,
    )


def with_verifier(algo, monkeypatch, **exit_fields):
    """Exercise JobBench grading with offline host events, without installing Harbor."""
    tasks = tuple(
        replace(t, metadata={"task_checksum": f"checksum-{t.task_id}"})
        for t in algo.benchmark.dev
    )
    algo.benchmark = JobBench({})
    algo.benchmark._splits = {"train": (), "dev": tasks, "test": ()}
    algo.benchmark._tasks_by_id = {t.task_id: t for t in tasks}
    rollout = algo.target.rollout

    async def verified(tasks, *, snapshot):
        rows = []
        for row in await rollout(tasks, snapshot=snapshot):
            event = {
                "type": "HarborVerifier",
                "task_id": row.task.task_id,
                "task_checksum": row.task.metadata["task_checksum"],
                "snapshot_id": snapshot.id,
                "rewards": {"reward": float(row.output == "ok")},
            }
            if row.status == "error":
                event.update(
                    exception_type="NonZeroAgentExitCodeError",
                    error="Container agent exited with 1: ",
                )
                event.update(exit_fields)
            rows.append(replace(row, messages=(*row.messages, event)))
        return tuple(rows)

    monkeypatch.setattr(algo.target, "rollout", verified)


@pytest.mark.parametrize("failed_repeat,host", [(1, False), (2, False), (1, True)])
def test_crashed_rewrite_discards_all_repeats_and_recovers(
    tmp_path, monkeypatch, failed_repeat, host
):
    algo = runtime_search(tmp_path, CRASH, GOOD, repeats=2)
    if host:
        with_verifier(algo, monkeypatch)
    seed = algo.target.snapshot
    if failed_repeat == 2:
        # Script one perfect batch before the actual subprocess crash. No
        # task-side marker or path to the run is shared between repetitions.
        rollout = algo.target.rollout
        scripted = False

        async def perfect_once(tasks, *, snapshot):
            nonlocal scripted
            if snapshot.id != seed.id and not scripted:
                scripted = True
                return tuple(Trajectory(task=t, output="ok") for t in tasks)
            return await rollout(tasks, snapshot=snapshot)

        monkeypatch.setattr(algo.target, "rollout", perfect_once)
    final = asyncio.run(algo.evolve())
    failed, fixed, promotion = records(tmp_path, "decision")
    assert algo.worker.parents == [SEED, SEED]
    assert failed["parent_id"] == fixed["parent_id"] == seed.id
    assert failed["grade"] is None and not failed["accepted"]
    assert failed["failure"] == "candidate_runtime_error"
    assert fixed["grade"] == 1 and fixed["accepted"]
    assert promotion["kind"] == "promote"
    assert final.id == fixed["candidate_id"] == promotion["candidate_id"]
    assert len(records(tmp_path, "dev-*")) == 4 + failed_repeat
    attempts = records(tmp_path, "dev-1-*")
    assert len(attempts) == failed_repeat
    scores = [row["score"] for row in records(tmp_path, "grade") if row["step"] == 1]
    assert scores == ([1, None] if failed_repeat == 2 else [None])
    if failed_repeat == 2:
        assert all(t["metrics"]["private"] == 1 for t in attempts[0]["trajectories"])
    for row in attempts[-1]["trajectories"]:
        assert row["status"] == "error"
        assert "NameError" in row["error_message"]
        assert "runtime/agent.py" in row["error_message"].replace("\\", "/")


def test_seed_crash_is_fatal(tmp_path):
    algo = runtime_search(tmp_path, GOOD, seed=CRASH)
    with pytest.raises(RuntimeError):
        asyncio.run(algo.evolve())
    assert not algo.worker.parents and not records(tmp_path, "decision")


def test_candidate_crash_cannot_mask_another_tasks_verifier_failure(
    tmp_path, monkeypatch
):
    algo = runtime_search(tmp_path, CRASH, GOOD)
    grade = algo.benchmark.grade

    def mixed(rows):
        x, y = grade(rows)
        if x.status == "error":
            y = replace(
                y,
                error_message="evaluation timed out",
                messages=(*y.messages, {"exception_type": "VerifierTimeoutError"}),
            )
        return x, y

    monkeypatch.setattr(algo.benchmark, "grade", mixed)
    with pytest.raises(RuntimeError, match="task y failed"):
        asyncio.run(algo.evolve())
    assert algo.worker.parents == [SEED] and not records(tmp_path, "decision")


@pytest.mark.parametrize("host", [False, True])
def test_self_reported_budget_cannot_override_protocol_error(
    tmp_path, monkeypatch, host
):
    algo = runtime_search(tmp_path, CONFLICT)
    if host:
        with_verifier(algo, monkeypatch)
    seed = algo.target.snapshot
    with pytest.raises(RuntimeError):
        asyncio.run(algo.evolve())
    assert algo.target.snapshot.id == seed.id
    assert not records(tmp_path, "decision")
    first, second = records(tmp_path, "dev-1-1")[0]["trajectories"]
    assert first["error_message"] == "invalid_execution_protocol"
    assert first["usage"]["turns"] == 1
    assert first["messages"][1]["type"] == "NativeBudgetOutcome"
    assert second["metrics"][algo.benchmark.primary_metric] == 1


def stopped_candidate(tmp_path, monkeypatch, reason="max_turns", turns=5):
    """The edit stops on X and solves Y, so counting an invalid stop would promote it."""
    algo = runtime_search(tmp_path, GOOD)
    seed = algo.target.snapshot

    async def run(prompt, working_dir=None):
        if algo.target.snapshot.id == seed.id:
            return Trajectory(output="seed")
        if prompt == "Y":
            return Trajectory(output="ok")
        return Trajectory(
            status="error",
            error_message=reason,
            usage={} if turns is None else {"turns": turns},
        )

    monkeypatch.setattr(algo.target, "_run", run)
    return algo


@pytest.mark.parametrize(
    "reason,turns,limit,accepted",
    [
        ("max_turns", 5, 5, True),
        ("max_turns", 1, 5, False),
        ("Reached maximum number of turns (5)", 5, 5, True),
        ("Reached maximum number of turns (1)", 5, 5, False),
        ("Reached maximum number of turns (1)", 1, 5, False),
        ("Reached maximum number of turns (1)", None, 5, False),
        ("Reached maximum number of turns (1)", 5, None, False),
        (
            "Reached maximum number of turns (5)\nClaude Code stderr (tail):\n(1)",
            5,
            5,
            True,
        ),
        (
            "Reached maximum number of turns (1)\nClaude Code stderr (tail):\n",
            5,
            5,
            False,
        ),
    ],
)
def test_stop_count_must_agree_with_usage_and_config(
    tmp_path, monkeypatch, reason, turns, limit, accepted
):
    algo = stopped_candidate(tmp_path, monkeypatch, reason, turns)
    if limit is None:
        del algo.target.config["max_turns"]
    else:
        algo.target.config["max_turns"] = limit
    if accepted:
        asyncio.run(algo.evolve())
        proposal, promotion = records(tmp_path, "decision")
        assert proposal["accepted"] and promotion["score"] == 0.5
    else:
        with pytest.raises(RuntimeError, match="task x failed"):
            asyncio.run(algo.evolve())
        assert not records(tmp_path, "decision")


@pytest.mark.parametrize("reward", [0.0, 1])
def test_verified_stop_keeps_benchmark_grade_and_host_record(
    tmp_path, monkeypatch, reward
):
    algo = stopped_candidate(tmp_path, monkeypatch)
    with_verifier(algo, monkeypatch, rewards={"reward": reward})
    asyncio.run(algo.evolve())
    proposal, promotion = records(tmp_path, "decision")
    assert proposal["accepted"] and promotion["score"] == 0.5
    x, y = records(tmp_path, "dev-1-1")[0]["trajectories"]
    assert x["status"] == "error" and x["metrics"]["reward"] == 0
    assert x["messages"][-1]["exception_type"] == "NonZeroAgentExitCodeError"
    assert x["messages"][-1]["rewards"]["reward"] == reward
    assert y["metrics"]["reward"] == 1


@pytest.mark.parametrize(
    "exit_fields",
    [
        {"rewards": None},
        {"rewards": {}},
        {"rewards": "invalid"},
        {"rewards": {"reward": False}},
        {"rewards": {"reward": 1.1}},
        {"exception_type": "VerifierTimeoutError"},
        {"exception_type": "UnknownExit"},
        {"error": "Container agent exited with 137: killed"},
        {"error": None},
        {"artifact_error": "archive failed"},
        {"task_id": "y"},
        {"task_checksum": "stale"},
        {"snapshot_id": "other"},
    ],
)
def test_host_exit_requires_bound_verifier_result(tmp_path, monkeypatch, exit_fields):
    algo = stopped_candidate(tmp_path, monkeypatch)
    with_verifier(algo, monkeypatch, **exit_fields)
    with pytest.raises(RuntimeError, match="task x failed"):
        asyncio.run(algo.evolve())
    assert not records(tmp_path, "decision")


@pytest.mark.parametrize(
    "error",
    [
        '{"code":"TURN_LIMIT_EXCEEDED"',
        "Traceback quoting reached maximum number of turns (5)",
        "NameError: missing_target_helper",
        "Solver process exited with 1: Traceback (most recent call last):\n"
        '  File "/tmp/checkout-test/runtime/agent.py", line 1, in run\n'
        "    async def run(**kwargs):\nNameError: unchanged statement",
        "Solver process exited with 1: Traceback (most recent call last):\n"
        '  File "/tmp/checkout-test/runtime/agent.py", line 2, in run\n'
        "    return missing_target_helper()\nNameError: unrelated source",
        "Solver process exited with 1: Traceback (most recent call last):\n"
        '  File "/tmp/checkout-test/runtime/agent.py", line 2, in run\n'
        '    return {"answer": "ok", "stop_reason": "completed", "usage": [], "turns": 1}\n'
        '  File "/tmp/verifier.py", line 1, in grade\n'
        "    return missing()\nNameError: verifier crash",
        "max_turns",
    ],
)
def test_ambiguous_or_contradictory_candidate_failure_is_fatal(
    tmp_path, monkeypatch, error
):
    algo = runtime_search(tmp_path, GOOD)
    seed = algo.target.snapshot

    async def run(prompt, working_dir=None):
        if algo.target.snapshot.id == seed.id:
            return Trajectory(output="seed")
        return Trajectory(
            status="error",
            error_message=error,
            usage={"turns": 1, "model_call_count": 5},
        )

    monkeypatch.setattr(algo.target, "_run", run)
    with pytest.raises(RuntimeError):
        asyncio.run(algo.evolve())
    assert algo.worker.parents == [SEED] and not records(tmp_path, "decision")


@pytest.mark.parametrize("host", [False, True])
@pytest.mark.parametrize(
    "code,count",
    [
        ("TURN_LIMIT_EXCEEDED", 5),
        ("TURN_LIMIT_EXCEEDED", 1),
        ("RATE_LIMIT_EXCEEDED", 1),
        ("TIMEOUT", 5),
        ("RUNTIME_ERROR", 5),
    ],
)
def test_only_confirmed_solver_turn_limit_keeps_both_tasks(
    tmp_path, monkeypatch, code, count, host
):
    answers = iter(["seed", "ok"])

    async def run(client, request, **kwargs):
        assert request["max_turns"] == 5
        if request["input"] == "Y":
            return {"status": "completed", "output": next(answers)}
        return {
            "status": "failed",
            "error": {
                "code": code,
                "message": "Reported TURN_LIMIT_EXCEEDED",
                "retryable": code == "RATE_LIMIT_EXCEEDED",
                "details": {},
            },
            "usage": {"model_calls": count},
        }

    monkeypatch.setattr(Client, "run", run)
    algo = runtime_search(tmp_path, GOOD, target=JiuwenSwarm)
    if host:
        with_verifier(algo, monkeypatch)
    if code != "TURN_LIMIT_EXCEEDED" or count != 5:
        with pytest.raises(RuntimeError):
            asyncio.run(algo.evolve())
        assert not algo.worker.parents and not records(tmp_path, "decision")
        return

    asyncio.run(algo.evolve())
    proposal, promotion = records(tmp_path, "decision")
    assert promotion["baseline_score"] == 0 and proposal["grade"] == 0.5
    assert (
        proposal["accepted"] and promotion["candidate_id"] == proposal["candidate_id"]
    )
    for batch in records(tmp_path, "dev-*"):
        x, y = batch["trajectories"]
        assert (x["status"], y["status"]) == ("error", "finished")
        assert json.loads(x["error_message"])["code"] == code
        assert x["usage"]["model_call_count"] == count
