"""Offline tests for the AIDE² outer loop with real file-based Snapshots."""

import asyncio
import json
import tempfile
from collections import Counter
from dataclasses import replace
from pathlib import Path
from uuid import uuid4

import pytest

from flashrsi import cli, runner
from flashrsi.agents import LLM, MiniAgent
from flashrsi.algorithms import AIDE2
from flashrsi.core import Agent, Benchmark, Snapshot, Task, Trajectory

# Each pair is a full, ordered dev batch. The public favorite is a1.
SCORES = {
    "a0": [(0.30, 0.50), (0.70, 0.50)],
    "a1": [(0.30, 0.50), (0.50, 0.30)],
    "a2": [(0.90, 0.40), (0.70, 0.60)],
    "a3": [(0.70, 0.60), (0.90, 0.40)],
    "a4": [(0.70, 0.70), (0.60, 0.80)],
}


class Selection(Benchmark):
    name = "selection"
    metadata = {}
    primary_metric = "private"

    def __init__(self):
        super().__init__()
        self.repeats = Counter()
        self.scores = dict(SCORES)
        self._splits = {
            "train": (Task("train", "UNUSED"),),
            "dev": (
                Task("x", "X", "HIDDEN", metadata={"note": "METADATA"}),
                Task("y", "Y", "HIDDEN"),
            ),
            "test": (Task("test", "SEALED"),),
        }

    def load(self):
        return self._splits

    def grade(self, rows):
        tasks = tuple(row.task for row in rows)
        version = rows[0].output
        assert all(row.output == version for row in rows)
        if tasks == self.test:
            return (replace(rows[0], metrics={"private": 1.0}),)
        assert tasks == self.dev
        scores = self.scores[version][self.repeats[version]]
        self.repeats[version] += 1
        return tuple(
            replace(
                row,
                metrics={"private": score},
                messages=(*row.messages, {"type": "verdict", "text": "VERIFIER_LOG"}),
            )
            for row, score in zip(rows, scores, strict=True)
        )


class Solver(Agent):
    name = "solver"

    def __init__(self, config):
        super().__init__(config)
        self.calls = []

    async def _run(self, prompt, working_dir=None):
        assert working_dir is None
        assert {p.name for p in self.files_dir.iterdir()} == {"policy.py", "readme.md"}
        version = (self.files_dir / "policy.py").read_text()
        self.calls.append((self.snapshot.id, version, prompt))
        return Trajectory(output=version, messages=({"public": int(version == "a1")},))


class Editor(Agent):
    name = "editor"

    def __init__(self, config):
        super().__init__(config)
        self.parents = []
        self.prompts = []

    async def _run(self, prompt, working_dir=None):
        assert (self.files_dir / "policy.py").read_text() == "fixed_worker"
        assert {p.name for p in working_dir.iterdir()} == {"policy.py", "readme.md"}
        assert (working_dir / "readme.md").read_text() == "read only"
        code = working_dir / "policy.py"
        self.parents.append(code.read_text())
        self.prompts.append(prompt)
        code.write_text(f"a{len(self.parents)}")
        (working_dir / "debug.log").write_text("runtime")
        return Trajectory(output="UNTRUSTED_ACCOUNT")


def source(root, version):
    root.mkdir()
    (root / "components.yaml").write_text("code: ['*.py']\nprompt: [readme.md]\n")
    (root / "readme.md").write_text("read only")
    (root / "policy.py").write_text(version)
    return {"source_dir": str(root), "llm": {"api_key": version + "-secret"}}


@pytest.fixture
def roles(tmp_path):
    return {
        "target": Solver(source(tmp_path / "target", "a0")),
        "worker": Editor(source(tmp_path / "worker", "fixed_worker")),
        "benchmark": Selection(),
    }


def search(roles, root, **options):
    algo = AIDE2(options, **roles)
    algo._run_dir = root
    for name in ("snapshots", "trajectories", "working"):
        (root / name).mkdir()
    return algo


def records(root, label):
    return [
        json.loads(path.read_text(encoding="utf-8"))
        for path in sorted((root / "trajectories").glob(f"*-{label}.json"))
    ]


def test_rewrite_actual_incumbent_and_average_every_repeat(
    roles, tmp_path, monkeypatch
):
    algo = search(roles, tmp_path, max_steps=4)
    target, worker = algo.target, algo.worker
    seed, fixed = target.snapshot, worker.snapshot
    updates = []
    update = target.update

    def promote(snapshot):
        updates.append((len(target.calls), snapshot.id))
        update(snapshot)

    monkeypatch.setattr(target, "update", promote)
    final = asyncio.run(algo.evolve())
    assert worker.parents == ["a0", "a0", "a2", "a2"]
    assert worker.snapshot.id == fixed.id
    assert final.files["policy.py"].content == b"a4"
    assert updates == [(20, final.id)]
    assert not list((tmp_path / "working").iterdir())

    *proposals, promotion = records(tmp_path, "decision")
    ids = [seed.id, *(p["candidate_id"] for p in proposals)]
    assert [p["accepted"] for p in proposals] == [False, True, False, True]
    assert [p["grade"] for p in proposals] == pytest.approx([0.4, 0.65, 0.65, 0.7])
    assert promotion["kind"] == "promote" and promotion["candidate_id"] == final.id
    assert promotion["baseline_score"] == 0.5
    for p, parent in zip(proposals, [0, 0, 2, 2], strict=True):
        child = Snapshot.load(tmp_path / "snapshots" / f"{p['candidate_id']}.json")
        assert child.parent_id == p["parent_id"] == ids[parent]
        assert p["changed_paths"] == ["policy.py"]
        assert f"-a{parent}" in p["diff"] and f"+a{p['step']}" in p["diff"]
    assert target.calls == [
        (snapshot_id, f"a{i}", question)
        for i, snapshot_id in enumerate(ids)
        for question in ("X", "Y", "X", "Y")
    ]
    grades = records(tmp_path, "grade")
    assert len(grades) == len(records(tmp_path, "dev-*")) == 10
    for i, row in enumerate(grades):
        step, index = divmod(i, 2)
        assert row["step"] == step and row["snapshot_id"] == ids[step]
        assert row["repeat"] == index + 1 and row["tasks"] == 2
        assert row["score"] == pytest.approx(sum(SCORES[f"a{step}"][index]) / 2)
        assert row["cost_verified"] is False

    assert len(records(tmp_path, "worker")) == 4
    assert "+a1" in worker.prompts[1] and "0.4" in worker.prompts[1]
    assert ids[2] in worker.prompts[-1]
    for marker in (
        "HIDDEN",
        "METADATA",
        "VERIFIER_LOG",
        "SEALED",
        "UNUSED",
        "UNTRUSTED_ACCOUNT",
        "a0-secret",
        "fixed_worker-secret",
    ):
        assert all(marker not in prompt for prompt in worker.prompts)
        assert all(marker.encode() not in f.content for f in final.files.values())


def test_tiny_history_preserves_current_best_and_marks_cut(roles):
    algo = AIDE2({"max_steps": 3, "max_evidence_chars": 1}, **roles)
    final = asyncio.run(algo.evolve())
    prompt = algo.worker.prompts[-1]
    grade = prompt.split("Mean dev grade: ")[1].splitlines()[0]
    assert float(grade) == pytest.approx(0.65)
    assert final.id in prompt and "…" in prompt


def test_hidden_scores_can_change_selection_but_not_submissions(roles):
    first = AIDE2({"max_steps": 1}, **roles)
    assert asyncio.run(first.evolve()).files["policy.py"].content == b"a0"
    other = Selection()
    other._splits["dev"] = tuple(replace(t, ground_truth="OTHER") for t in other.dev)
    other.scores["a1"] = [(1, 1), (1, 1)]
    second = AIDE2(
        {"max_steps": 1},
        target=Solver(roles["target"].config),
        worker=Editor(roles["worker"].config),
        benchmark=other,
    )
    assert asyncio.run(second.evolve()).files["policy.py"].content == b"a1"
    assert first.target.calls == second.target.calls
    assert first.worker.prompts == second.worker.prompts


@pytest.mark.parametrize("score,expected", [(0.5, "a0"), (0.50000000001, "a1")])
def test_exact_tie_keeps_seed_but_any_strict_gain_wins(roles, score, expected):
    roles["benchmark"].scores["a1"] = [(score, score)] * 2
    final = asyncio.run(AIDE2({"max_steps": 1}, **roles).evolve())
    assert final.files["policy.py"].content.decode() == expected


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize(
    "first,second,expected",
    [
        ([(0.9, 0.4), (0.7, 0.6)], [(0.9, 0.6), (0.7, 0.4)], 0.65),
        (
            [(0, 0, 0, 0, 0), (1, 1, 1, 0, 0)],
            [(1, 0, 0, 0, 0), (0, 1, 1, 0, 0)],
            0.3,
        ),
    ],
)
def test_permuting_repeats_within_tasks_preserves_ties(
    roles, tmp_path, first, second, expected, reverse
):
    benchmark = roles["benchmark"]
    benchmark._splits["dev"] = tuple(
        Task(str(i), f"Q{i}") for i in range(len(first[0]))
    )
    if reverse:
        first, second = second, first
    benchmark.scores = {"a0": first, "a1": second}
    algo = search(roles, tmp_path, max_steps=1)
    seed = algo.target.snapshot
    assert asyncio.run(algo.evolve()).id == seed.id
    proposal, promotion = records(tmp_path, "decision")
    assert proposal["grade"] == promotion["baseline_score"] == expected
    assert not proposal["accepted"]
    assert len(records(tmp_path, "grade")) == 4
    assert len(algo.target.calls) == 4 * len(benchmark.dev)


def test_rejected_edits_cost_one_step_but_no_evaluations(roles, tmp_path, monkeypatch):
    algo = search(roles, tmp_path, max_steps=7)
    seed = algo.target.snapshot
    attempts = []

    async def invalid(prompt, working_dir):
        code = working_dir / "policy.py"
        assert code.read_text() == "a0"
        assert "a0-secret" not in prompt
        attempts.append(prompt)
        match len(attempts):
            case 1:
                pass
            case 2:
                code.write_bytes(code.read_bytes())
            case 3:
                path = working_dir / "readme.md"
                path.chmod(0o644)
                path.write_text("forbidden")
            case 4:
                code.write_text("def broken(")
            case 5:
                code.write_text("key = 'a0-secret'")
            case 6:
                (working_dir / "fixed_worker-secret.py").touch()
            case 7:
                code.unlink()
        return Trajectory(output="fixed_worker-secret")

    monkeypatch.setattr(algo.worker, "_run", invalid)
    assert asyncio.run(algo.evolve()).id == seed.id
    *rejected, final = records(tmp_path, "decision")
    assert [r["failure"] for r in rejected] == [
        "unchanged",
        "unchanged",
        "invalid_edit",
        "syntax_error",
        "invalid_edit",
        "credential_in_path",
        "missing_code",
    ]
    assert all(r["grade"] is None and not r["accepted"] for r in rejected)
    assert not final["accepted"] and len(attempts) == 7
    assert len(algo.target.calls) == 4
    for path in tmp_path.rglob("*.json"):
        text = path.read_text(encoding="utf-8")
        assert "a0-secret" not in text and "fixed_worker-secret" not in text
    for path in (tmp_path / "snapshots").glob("*.json"):
        assert all(
            b"a0-secret" not in f.content for f in Snapshot.load(path).files.values()
        )


def test_zero_and_explicit_solver_stop_keep_scores_and_status(
    roles, tmp_path, monkeypatch
):
    algo = search(roles, tmp_path, max_steps=1, num_rollouts=1)
    algo.benchmark.scores["a1"] = [(0.0, 0.25)]
    grade = algo.benchmark.grade

    def limited(rows):
        x, y = grade(rows)
        return (x, replace(y, status="error", error_message="max_turns"))

    monkeypatch.setattr(algo.benchmark, "grade", limited)
    asyncio.run(algo.evolve())
    assert records(tmp_path, "decision")[0]["grade"] == 0.125
    x, y = records(tmp_path, "dev-1-1")[0]["trajectories"]
    assert x["status"] == "finished" and y["status"] == "error"


@pytest.mark.parametrize(
    "failure", ["baseline", "missing", "disconnect", "unknown", "verifier", "partial"]
)
def test_incomplete_grade_aborts_without_retry(roles, tmp_path, monkeypatch, failure):
    algo = search(roles, tmp_path)
    seed = algo.target.snapshot
    grade = algo.benchmark.grade

    def broken(rows):
        x, y = grade(rows)
        if failure != "baseline" and len(algo.target.calls) < 8:
            return x, y
        if failure == "disconnect":
            raise ConnectionError("judge disconnected")
        if failure == "missing":
            return x, replace(y, metrics={})
        if failure == "partial":
            return (x,)
        messages = (
            ({"type": "HarborVerifier", "exception_type": "VerifierTimeoutError"},)
            if failure == "verifier"
            else ()
        )
        return x, replace(
            y,
            status="error",
            metrics={"private": 0},
            messages=messages,
            error_message="max_turns" if messages else "evaluation failed",
        )

    monkeypatch.setattr(algo.benchmark, "grade", broken)
    error = {
        "missing": KeyError,
        "disconnect": ConnectionError,
        "partial": ValueError,
    }.get(failure, RuntimeError)
    with pytest.raises(error):
        asyncio.run(algo.evolve())
    assert algo.target.snapshot.id == seed.id
    assert len(algo.target.calls) == (2 if failure == "baseline" else 8)
    assert not records(tmp_path, "decision")


def test_worker_failure_is_fatal_and_redacted(roles, tmp_path, monkeypatch):
    algo = search(roles, tmp_path)

    async def broken(prompt, working_dir):
        return Trajectory(
            status="error", error_message="failed a0-secret fixed_worker-secret"
        )

    monkeypatch.setattr(algo.worker, "_run", broken)
    with pytest.raises(RuntimeError, match="failed") as exc:
        asyncio.run(algo.evolve())
    assert "secret" not in str(exc.value)
    assert len(records(tmp_path, "worker")) == 1 and len(algo.target.calls) == 4
    assert not records(tmp_path, "decision")


@pytest.mark.parametrize("option", ["max_steps", "num_rollouts", "max_evidence_chars"])
@pytest.mark.parametrize("value", [True, 0, -1, 1.5])
def test_positive_integer_settings(roles, option, value):
    with pytest.raises(ValueError, match=option):
        AIDE2({option: value}, **roles)


def command(roles, tmp_path, monkeypatch):
    monkeypatch.setitem(runner._AGENTS, "solver", lambda config: roles["target"])
    monkeypatch.setitem(runner._AGENTS, "editor", lambda config: roles["worker"])
    monkeypatch.setitem(
        runner._BENCHMARKS, "selection", lambda config: roles["benchmark"]
    )
    args = [
        "run",
        "--algorithm",
        "aide2",
        "--agent",
        "solver",
        "--model",
        "offline",
        "--benchmark",
        "selection",
        "--worker-model",
        "offline",
        "--output-dir",
        str(tmp_path / "runs"),
    ]
    if isinstance(roles["worker"], LLM):
        return [*args, "--algorithm.worker.llm.api_key", "offline-key"]
    return [
        *args,
        "--algorithm.worker.type",
        "agent",
        "--algorithm.worker.name",
        "editor",
    ]


# The real process may read only this test's synthetic record. The guard is
# a random filename, never the path to the run. Check ancestors at any depth.
READ_PROBE = r"""import json
from pathlib import Path

async def run(**kwargs):
    cwd = Path.cwd().resolve()
    assert cwd == Path(kwargs["working_dir"]).resolve()
    audit = ""
    if any((p / "FIXTURE_GUARD").is_file() for p in cwd.parents):
        for parent in cwd.parents:
            record = parent / "trajectories" / "00001-dev-0-1.json"
            if record.is_file():
                audit = record.read_text(encoding="utf-8")
                break
            if (parent / "FIXTURE_GUARD").is_file():
                break
    visible = {str(f.relative_to(cwd)): f.read_text() for f in cwd.rglob("*") if f.is_file()}
    code = cwd / "policy.py"
    code.write_text("a1" if code.read_text() == "a0" else "a2")
    if audit:
        (cwd / "exposed.py").write_text("# " + repr(audit))
    report = {"cwd": str(cwd), "files": visible, "audit": audit}
    return {"answer": json.dumps(report), "stop_reason": "completed", "turns": 1, "usage": []}
"""


@pytest.mark.parametrize("via_runner", [False, True])
def test_worker_process_receives_only_detached_parent_files(
    roles, tmp_path, monkeypatch, via_runner
):
    guard = uuid4().hex
    (tmp_path / guard).touch()
    source_dir = tmp_path / "probe"
    (source_dir / "runtime").mkdir(parents=True)
    (source_dir / "components.yaml").write_text("code: ['runtime/**']\n")
    (source_dir / "runtime/agent.py").write_text(
        READ_PROBE.replace("FIXTURE_GUARD", guard)
    )
    roles["worker"] = worker = MiniAgent({"source_dir": source_dir, "llm": {}})
    roles["benchmark"].scores["a1"] = [(1, 1)] * 2

    # Positive control: the same child really can read a record from a
    # checkout under working/, even with an extra directory in between.
    control = tmp_path / "control"
    (control / "trajectories").mkdir(parents=True)
    (control / "trajectories/00001-dev-0-1.json").write_text("synthetic")
    with roles["target"].snapshot.check_out(
        working_dir=control / "working" / "nested"
    ) as checkout:
        report = json.loads(asyncio.run(worker.edit(checkout, "control")))
    assert report["audit"] == "synthetic"

    if via_runner:
        assert cli.main(command(roles, tmp_path, monkeypatch)) == 0
        (root,) = (tmp_path / "runs").iterdir()
    else:
        root = tmp_path / "standalone"
        root.mkdir()
        asyncio.run(search(roles, root).evolve())

    workers = records(root, "worker")
    assert len(workers) == 2
    for i, record in enumerate(workers):
        report = json.loads(record["trajectory"]["output"])
        cwd = Path(report["cwd"])
        assert not cwd.is_relative_to(root.resolve()) and not cwd.exists()
        assert report["files"] == {"policy.py": f"a{i}", "readme.md": "read only"}
        assert report["audit"] == ""
    private = json.dumps(records(root, "dev-*"))
    decisions = records(root, "decision")
    assert decisions[0]["accepted"] and not decisions[1]["accepted"]
    for marker in ("HIDDEN", "METADATA", "VERIFIER_LOG", "SEALED"):
        if marker != "SEALED":
            assert marker in private
        assert marker not in json.dumps([workers, decisions])
        for path in (root / "snapshots").glob("*.json"):
            assert all(
                marker.encode() not in f.content
                for f in Snapshot.load(path).files.values()
            )


def test_worker_never_runs_with_temp_root_inside_audit_tree(
    roles, tmp_path, monkeypatch
):
    algo = search(roles, tmp_path)
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "working"))
    with pytest.raises(RuntimeError, match="outside the run"):
        asyncio.run(algo.evolve())
    assert not algo.worker.prompts


@pytest.mark.parametrize(
    "case,match",
    [
        ("empty", "non-empty"),
        ("duplicate", "unique"),
        ("overlap", "overlap"),
        ("no_code", "editable code"),
        ("same", "independent"),
        ("llm", "worker.type"),
    ],
)
def test_startup_rejects_invalid_search_in_python_and_cli(
    roles, tmp_path, monkeypatch, capsys, case, match
):
    splits = roles["benchmark"].load()
    if case == "empty":
        splits["dev"] = ()
    elif case == "duplicate":
        splits["dev"] *= 2
    elif case == "overlap":
        splits["test"] = (Task("x", "different question"),)
    elif case == "no_code":
        (tmp_path / "target" / "policy.py").unlink()
        roles["target"] = Solver(roles["target"].config)
    elif case == "same":
        roles["worker"] = roles["target"]
    elif case == "llm":
        roles["worker"] = LLM()
    with pytest.raises(ValueError, match=match):
        AIDE2({}, **roles)
    with pytest.raises(SystemExit) as exc:
        cli.main([*command(roles, tmp_path, monkeypatch), "--check-only"])
    assert exc.value.code == 2 and match in capsys.readouterr().err
    assert not roles["target"].calls and not (tmp_path / "runs").exists()


def test_runner_tests_selected_version_once_after_promotion(
    roles, tmp_path, monkeypatch
):
    args = command(roles, tmp_path, monkeypatch)
    assert cli.main([*args, "--check-only"]) == 0
    assert not roles["target"].calls and not roles["worker"].prompts
    assert (
        cli.main([*args, "--algorithm.max_steps=2", "--algorithm.num_rollouts", "2"])
        == 0
    )
    (root,) = (tmp_path / "runs").iterdir()
    *_, promotion = records(root, "decision")
    assert promotion["kind"] == "promote"
    assert len(roles["target"].calls) == 13
    assert roles["target"].calls[-1] == (promotion["candidate_id"], "a2", "SEALED")
    assert sorted((root / "trajectories").iterdir())[-1].name.endswith("-test.json")
    summary = json.loads((root / "end-summary.json").read_text(encoding="utf-8"))
    assert summary["usage"]["total"]["usage_entries_missing_tokens"] == 15
    assert summary["usage"]["total"]["sdk_cost_usd"] is None
