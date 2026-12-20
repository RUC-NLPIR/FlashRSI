"""Offline checks for the two levels of the scheduling example."""

import asyncio
import json

import pytest
from test_aide2 import records

from examples import aide2_minimal as demo
from flashrsi.core import Snapshot, Task

PUBLIC = (1, 1, 2)
PRIVATE = (2, 3, 2, 3, 2)


def test_example_counts_actual_schedules_around_each_submission(monkeypatch, capsys):
    events = []
    schedule = demo._schedule
    run = demo._Scheduler._run

    def measured(jobs, rule):
        loads, score = schedule(jobs, rule)
        events.append((tuple(jobs), rule, loads))
        return loads, score

    async def submit(self, prompt, working_dir=None):
        assert json.loads(prompt) == list(PUBLIC)
        assert [p.name for p in self.files_dir.iterdir()] == ["policy.txt"]
        result = await run(self, prompt, working_dir)
        events.append(("submit", result.output))
        return result

    monkeypatch.setattr(demo, "_schedule", measured)
    monkeypatch.setattr(demo._Scheduler, "_run", submit)
    asyncio.run(demo.main())
    report = json.loads(capsys.readouterr().out)
    assert report["public_jobs"] == list(PUBLIC)
    assert report["public_limit_per_run"] == 3 and report["edits"] == 2
    assert report["public_evaluations"] == 9
    assert report["private_evaluations"] == 3
    assert report["selected"] == "a1"
    versions = report["versions"]
    assert [v["version"] for v in versions] == ["a0", "a1", "a2"]
    assert [v["parent"] for v in versions] == [None, "a0", "a1"]
    assert [v["ties"] for v in versions] == ["first", "last", "last"]
    assert [v["submission"] for v in versions] == ["LPT", "Reverse", "LPT"]
    assert [v["private_score"] for v in versions] == [6 / 7, 1, 6 / 7]

    expected = []
    for i, version in enumerate(versions):
        order = ["LPT", "Reverse"] if i < 2 else ["Reverse", "LPT"]
        assert version["order"] == order
        nodes = version["nodes"]
        assert [n["rule"] for n in nodes] == ["FIFO", *order]
        assert [n["parent"] for n in nodes] == [None, "FIFO", "FIFO"]
        assert [n["score"] for n in nodes] == [2 / 3, 1, 1]
        assert [n["loads"] for n in nodes] == [[3, 1], [2, 2], [2, 2]]
        expected.append((PUBLIC, "FIFO", [3, 1]))
        expected.extend((PUBLIC, rule, [2, 2]) for rule in order)
        expected.append(("submit", version["submission"]))
        expected.append((PRIVATE, version["submission"], [6, 6] if i == 1 else [7, 5]))
    assert events == expected


def test_only_parent_policy_reaches_editor(tmp_path, monkeypatch):
    benchmark = demo._Scheduling()
    benchmark._splits["test"] = (Task("test", "SEALED"),)
    source = tmp_path / "source"
    source.mkdir()
    algo = demo._experiment(source, benchmark)
    algo._run_dir = tmp_path
    for name in ("working", "snapshots", "trajectories"):
        (tmp_path / name).mkdir()
    parents = []
    edit = algo.worker._run

    async def inspect(prompt, working_dir):
        assert not working_dir.is_relative_to(tmp_path)
        assert [p.name for p in working_dir.iterdir()] == ["policy.txt"]
        assert "SEALED" not in prompt and json.dumps(PRIVATE) not in prompt
        parents.append((working_dir / "policy.txt").read_text().strip())
        return await edit(prompt, working_dir)

    monkeypatch.setattr(algo.worker, "_run", inspect)
    selected = asyncio.run(algo.evolve())
    assert parents == ["LPT Reverse first", "LPT Reverse last"]
    assert algo.worker.edits == 2
    assert [row.task.task_id for row in benchmark.graded] == ["jobs"] * 3
    assert not records(tmp_path, "test*")
    first, second, promotion = records(tmp_path, "decision")
    assert first["accepted"] and not second["accepted"]
    assert first["candidate_id"] == second["parent_id"] == selected.id
    assert promotion["candidate_id"] == selected.id
    policies = [*parents, "Reverse LPT last"]
    parent_id = None
    for entry, policy in zip(records(tmp_path, "dev-*"), policies, strict=True):
        snapshot = Snapshot.load(
            tmp_path / "snapshots" / f"{entry['snapshot_id']}.json"
        )
        assert snapshot.parent_id == parent_id
        assert list(snapshot.files) == ["policy.txt"]
        assert snapshot.files["policy.txt"].content.decode().strip() == policy
        parent_id = snapshot.id
    assert parent_id == second["candidate_id"]


@pytest.mark.parametrize(
    "jobs, scores", [([3, 2, 2, 3, 2], [1, 6 / 7]), ([2, 1, 1], [1, 1])]
)
def test_public_feedback_can_stop_search_early(tmp_path, jobs, scores):
    target = demo._experiment(tmp_path, demo._Scheduling()).target
    early = asyncio.run(target.run(json.dumps(jobs)))
    assert early.output == "FIFO"
    assert [n["score"] for n in early.messages[-1]["nodes"]] == scores
    assert early.usage["public_evaluations"] == 2
    fresh = asyncio.run(target.run(json.dumps(PUBLIC)))
    assert fresh.output == "LPT"
    assert fresh.usage["public_evaluations"] == 3


def test_changing_hidden_jobs_only_changes_post_submission_scores(tmp_path):
    original = demo._Scheduling()
    other = demo._Scheduling(private=(2, 1, 1))
    other.load()
    algo = demo._experiment(tmp_path, original)
    seed = algo.target.snapshot
    selected = asyncio.run(algo.evolve())
    for snapshot, rule, old, new in [
        (seed, "LPT", 6 / 7, 1),
        (selected, "Reverse", 1, 2 / 3),
    ]:
        before = asyncio.run(algo.target.rollout(original.dev, snapshot=snapshot))
        after = asyncio.run(algo.target.rollout(other.dev, snapshot=snapshot))
        assert before == after
        assert before[0].output == rule and not before[0].metrics
        assert original.grade(before)[0].metrics["efficiency"] == old
        assert other.grade(after)[0].metrics["efficiency"] == new


def test_new_private_scores_can_change_the_next_parent(tmp_path):
    benchmark = demo._Scheduling(private=(2, 1, 1))
    algo = demo._experiment(tmp_path, benchmark)
    seed = algo.target.snapshot
    selected = asyncio.run(algo.evolve())
    assert selected.id == seed.id
    assert [r.output for r in benchmark.graded] == ["LPT", "Reverse", "Reverse"]
    assert [r.metrics["efficiency"] for r in benchmark.graded] == [1, 2 / 3, 2 / 3]
    _, first, second = (r.messages[-1] for r in benchmark.graded)
    assert first["parent_id"] == second["parent_id"] == seed.id
    assert second["order"] == ["Reverse", "LPT"] and second["ties"] == "first"


def test_fourth_public_evaluation_is_blocked_before_execution(monkeypatch):
    public = demo._PublicEvaluator(PUBLIC)
    for rule in ("FIFO", "LPT", "Reverse"):
        public.evaluate(rule)
    monkeypatch.setattr(demo, "_schedule", lambda *_: pytest.fail("fourth call ran"))
    with pytest.raises(RuntimeError, match="budget exhausted"):
        public.evaluate("FIFO")
    assert len(public.nodes) == 3


@pytest.mark.parametrize(
    "policy",
    [
        "LPT Reverse last budget=4",
        "LPT LPT first",
        "LPT Unknown first",
        "LPT Reverse best",
    ],
)
def test_snapshot_cannot_add_actions_or_override_the_budget(tmp_path, policy):
    algo = demo._experiment(tmp_path, demo._Scheduling())
    seed = algo.target.snapshot
    with seed.check_out() as directory:
        (directory / "policy.txt").write_text(policy)
        candidate = seed.commit(directory)
    with pytest.raises(ValueError):
        asyncio.run(algo.target.rollout(algo.benchmark.dev, snapshot=candidate))
    assert not algo.benchmark.graded
