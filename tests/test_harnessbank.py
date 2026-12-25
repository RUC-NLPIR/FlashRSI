"""Offline GSME checks using pinned MiniAgent trees and scripted roles."""

import asyncio
import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import yaml
from algorithm_helpers import MemoryBenchmark

from flashrsi import _startup, runner
from flashrsi.agents import LLM, MiniAgent
from flashrsi.algorithms import HarnessBank
from flashrsi.config import load_config
from flashrsi.core import Snapshot, Trajectory
from flashrsi.integrations import supplied_context

PATH = MiniAgent.instruction_file


class Scores(MemoryBenchmark):
    def grade(self, results):
        return tuple(
            replace(r, metrics={"accuracy": float(r.output or 0)}) for r in results
        )


def design(content, why="planning", path=PATH):
    return [
        dict(path=path, why=why, explanation="Missing check"),
        dict(content=content, score=100),
    ]


def search(monkeypatch, replies, scores, *, active=True, benchmark=None, **kwargs):
    calls = []
    prompts = []
    answers = iter(replies)

    async def ask(self, prompt, working_dir=None):
        assert "test-only" not in prompt and "dev-only" not in prompt
        prompts.append(prompt)
        return Trajectory(output=json.dumps(next(answers)))

    async def run(self, prompt, working_dir=None):
        assert prompt in ("train-0", "train-1")
        text = self.snapshot.files[PATH].content.decode()
        name = text if text in scores else "seed"
        calls.append((name, prompt, self.snapshot.id))
        score = scores.get(name, 0)
        if isinstance(score, list):
            score = score.pop(0)
        if isinstance(score, Exception):
            raise score
        if score is None:
            return Trajectory(status="error", error_message="retry")
        messages = (
            ({"role": "system", "content": self.system_instruction(self.snapshot)},)
            if active or name == "seed"
            else ()
        )
        return Trajectory(output=str(score), messages=messages)

    monkeypatch.setattr(LLM, "_run", ask)
    monkeypatch.setattr(MiniAgent, "_run", run)
    algo = HarnessBank(
        {
            "max_steps": 1,
            "candidates": 1,
            "screen_size": 1,
            "confirm_samples": 1,
            **kwargs,
        },
        worker=LLM({"llm": {"model_name": "worker"}}),
        target=MiniAgent({"llm": {"model_name": "target"}}),
        benchmark=benchmark or Scores(),
    )
    return algo, calls, prompts


def test_cell_replacement_stable_and_immutable(monkeypatch):
    a, calls, _ = search(
        monkeypatch,
        design("A") + design("B") + design("C"),
        {"seed": -2, "A": -1, "B": 0, "C": 0},
        candidates=3,
    )
    root = a.target.snapshot
    best = asyncio.run(a.evolve())
    assert list(a.bank) == [("prompt", "planning")]
    assert best.files[PATH].content == b"B"
    assert best.parent_id == root.id and root.files[PATH].content != b"B"
    assert a.seen[1].files[PATH].content == b"A"
    assert len(calls) == a.spent == 11
    with pytest.raises(TypeError):
        best.files[PATH] = root.files[PATH]


@pytest.mark.parametrize("value", [0, -1, [1, 1, 0], [1, 0, 0]])
def test_no_gain_or_one_lucky_task(monkeypatch, value):
    a, _, _ = search(monkeypatch, design("A"), {"A": value})
    root = a.target.snapshot
    assert asyncio.run(a.evolve()) == root
    assert not a.bank


@pytest.mark.parametrize(
    "diagnosis",
    [
        [],
        {},
        {"why": "bogus", "path": PATH, "explanation": "a"},
        {"why": "planning", "path": "agent.yaml", "explanation": "a"},
        {"why": "planning", "path": "../prompts/system.md", "explanation": "a"},
    ],
)
def test_bad_diagnosis_never_edits(monkeypatch, diagnosis):
    a, calls, prompts = search(monkeypatch, [diagnosis], {})
    asyncio.run(a.evolve())
    assert len(calls) == 2 and len(prompts) == 1 and not a.bank
    assert "agent.yaml" not in a._read_text(a.target.snapshot)


def test_activation_and_duplicate(monkeypatch):
    a, calls, _ = search(
        monkeypatch, design("A") * 2, {"A": 1}, active=False, candidates=2
    )
    asyncio.run(a.evolve())
    assert not a.bank and len(calls) == 5


def test_budget_and_retry(monkeypatch):
    a, calls, _ = search(
        monkeypatch, design("A"), {"A": [1, None, 1, 1]}, max_rollouts=6, candidates=3
    )
    asyncio.run(a.evolve())
    assert [c[1] for c in calls[2:]] == ["train-0", "train-0", "train-1", "train-0"]
    assert a.bank and a.spent == 6
    a, calls, _ = search(monkeypatch, design("A"), {"A": [1, None, 1]}, max_rollouts=5)
    asyncio.run(a.evolve())
    assert not a.bank and a.spent == len(calls) == 5


def test_crash_reserved_once_and_replay(monkeypatch, tmp_path):
    a, _, _ = search(monkeypatch, design("A"), {"A": [1, RuntimeError("offline")]})
    a._run_dir = tmp_path
    for name in ("snapshots", "trajectories", "working"):
        (tmp_path / name).mkdir()
    with pytest.raises(RuntimeError, match="offline"):
        asyncio.run(a.evolve())
    assert a.spent == 5 and not a.bank
    assert (
        json.loads(
            sorted((tmp_path / "trajectories").glob("*reservation.json"))[
                -1
            ].read_text()
        )["spent"]
        == 5
    )
    with pytest.raises(RuntimeError, match="fresh"):
        asyncio.run(a.evolve())
    b, _, _ = search(monkeypatch, design("A"), {"A": 1})
    assert asyncio.run(b.evolve()).id == a.seen[-1].id


def test_concurrent_entry(monkeypatch):
    a, calls, _ = search(monkeypatch, design("A"), {"A": 1})

    async def both():
        return await asyncio.gather(a.evolve(), a.evolve(), return_exceptions=True)

    best, failed = asyncio.run(both())
    assert best.id == a.target.snapshot.id and isinstance(failed, RuntimeError)
    assert len(calls) == 5


def test_duplicate_train_ids_and_small_budget(monkeypatch):
    b = Scores()
    b.load()["train"] = (b.load()["train"][0],) * 2
    with pytest.raises(ValueError, match="unique"):
        search(monkeypatch, [], {}, benchmark=b)
    with pytest.raises(ValueError, match="baseline"):
        search(monkeypatch, [], {}, max_rollouts=1)


@pytest.mark.parametrize("retry", [False, True])
def test_runner_cross_cell_and_sealed_test(tmp_path, monkeypatch, retry):
    template = (
        Path(__file__).resolve().parents[1] / "examples/quickstarts/harnessbank.yaml"
    )
    values = yaml.safe_load(template.read_text())
    paths = {}
    for role, count in (("train", 8), ("dev", 1), ("test", 2)):
        path = tmp_path / f"{role}.json"
        path.write_text(
            json.dumps(
                [
                    dict(
                        id=f"{role}-{i}",
                        question=f"{role}-{i}?",
                        answer="red",
                        context="color",
                    )
                    for i in range(count)
                ]
            )
        )
        paths[role] = str(path)
    values["benchmark"]["data_path"] = paths
    values["run"]["output_dir"] = str(tmp_path / "runs")
    values["algorithm"]["max_rollouts"] = 102 + retry
    for role in (values["agent"], values["algorithm"]["worker"]):
        role["llm"].update(api_key="fake-secret", base_url="https://offline.invalid/v1")
    config = tmp_path / "config.yaml"
    config.write_text(yaml.safe_dump(values))
    monkeypatch.setattr(_startup.shutil, "which", lambda name: name)
    monkeypatch.setattr(
        _startup,
        "_docker",
        AsyncMock(return_value=SimpleNamespace(returncode=0, stdout="linux")),
    )
    answers = iter(design("A") + design("B", "retrieval") + [dict(content="AB")])
    prompts = []

    async def ask(self, prompt, working_dir=None):
        prompts.append(prompt)
        return Trajectory(output=json.dumps(next(answers)))

    failed = []

    async def solve(agent, task):
        text = agent.snapshot.files[PATH].content.decode()
        if retry and not failed and text == "A":
            failed.append(task.task_id)
            return Trajectory(
                status="error",
                error_message="offline interruption",
                usage={"input_tokens": 7, "output_tokens": 1},
            )
        ok = (
            text == "AB"
            or (text == "A" and int(task.task_id[-1]) < 4)
            or (text == "B" and int(task.task_id[-1]) >= 4)
        )
        return Trajectory(
            output="red" if ok else "blue",
            messages=(
                {"type": "RunConfig", "snapshot_id": agent.snapshot.id},
                {"role": "system", "content": agent.system_instruction(agent.snapshot)},
            ),
        )

    monkeypatch.setattr(LLM, "_run", ask)
    monkeypatch.setattr(supplied_context, "_solve", solve)
    directory, summary = asyncio.run(runner._run(load_config(config)))
    records = [
        json.loads(p.read_text())
        for p in sorted((directory / "trajectories").glob("*.json"))
    ]
    assert all("test-" not in p and "dev-" not in p for p in prompts)
    assert "Champion file:\nA\nDonor file:\nB" in prompts[-1]
    batches = [r for r in records if "trajectories" in r]
    ids = [[t["task"]["task_id"] for t in b["trajectories"]] for b in batches]
    assert ids[-1] == ["test-0", "test-1"]
    usage = json.loads((directory / "end-summary.json").read_text())["usage"]["roles"]
    assert usage["target"]["finished"]["records"] == 104
    assert usage["worker"]["finished"]["records"] == 5
    if retry:
        assert usage["target"]["failed"]["records"] == 1
        assert usage["target"]["failed"]["input_tokens"] == 7
        assert ids.pop(4) == failed == [ids[0][0]]
    assert ids[:-1] == [ids[0]] * 3 + ([ids[0][:2]] + [ids[0]] * 3) * 3
    assert len(ids[0]) == 8 and all(i.startswith("train-") for i in ids[0])
    a, b, c = [r for r in records if r.get("kind") == "admit"]
    assert c["parent_id"] == a["candidate_id"] and c["donor_id"] == b["candidate_id"]
    assert c["candidate_id"] == summary["snapshot_id"] == batches[-1]["snapshot_id"]
    assert summary["test_score"] == 1 and records[-2]["rollouts"] == 102 + retry
    assert len(records[-2]["archive"]) == 2
    assert (
        Snapshot.load(directory / "snapshots" / (summary["snapshot_id"] + ".json"))
        .files[PATH]
        .content
        == b"AB"
    )


def test_lucky_challenger_cannot_displace_champion(monkeypatch):
    a, _, _ = search(
        monkeypatch,
        design("A") + design("B", "retrieval"),
        {"A": 0.8, "B": [1, 0.8, 1]},
        candidates=2,
    )
    assert asyncio.run(a.evolve()).files[PATH].content == b"A"
    assert len(a.bank) == 2  # Still a useful donor against the seed.


def test_wrong_version_fails_closed(monkeypatch):
    a, _, _ = search(monkeypatch, [], {})
    original = a.target.rollout

    async def stale(*args, **kwargs):
        rows = await original(*args, **kwargs)
        return tuple(
            replace(r, messages=({"type": "RunConfig", "snapshot_id": "stale"},))
            for r in rows
        )

    monkeypatch.setattr(a.target, "rollout", stale)
    with pytest.raises(ValueError, match="wrong snapshot"):
        asyncio.run(a.evolve())
    assert not a.bank


@pytest.mark.parametrize(
    "path,component", [("tools/shell.py", "tool"), ("runtime/agent.py", "code")]
)
def test_untrusted_runtime_edits_rejected_before_dispatch(monkeypatch, path, component):
    a, calls, prompts = search(monkeypatch, design("patched", path=path), {})

    best = asyncio.run(a.evolve())
    assert len(calls) == 2 and len(prompts) == 1
    assert not a.bank and best == a.seed.snapshot and component not in a.evolve_scope


def test_exhausted_baseline_and_train_alias(monkeypatch):
    a, calls, prompts = search(monkeypatch, [], {"seed": [None, 1, None, None]})
    with pytest.raises(RuntimeError, match="incomplete"):
        asyncio.run(a.evolve())
    assert len(calls) == a.spent == 4 and prompts == []
    b = Scores()
    splits = b.load()
    splits["train"] = (b.train[0], replace(b.train[0], task_id="alias"))
    with pytest.raises(ValueError, match="distinct"):
        search(monkeypatch, [], {}, benchmark=b)


def test_screen_never_counts_as_confirmation(monkeypatch):
    a, calls, _ = search(monkeypatch, design("A"), {"seed": 1, "A": [0, 1, 1]})
    root = a.target.snapshot
    assert asyncio.run(a.evolve()) == root
    assert len(calls) == 3 and not a.bank


def test_hidden_system_context_and_stale_prefix(monkeypatch):
    a, _, prompts = search(monkeypatch, design("A"), {})

    async def run(self, prompt, working_dir=None):
        changed = self.snapshot.files[PATH].content == b"A"
        return Trajectory(
            output=str(int(changed)),
            messages=(
                {
                    "role": "system",
                    "content": "A\nprivate skill"
                    if changed
                    else self.system_instruction(self.snapshot),
                },
            ),
        )

    monkeypatch.setattr(MiniAgent, "_run", run)
    asyncio.run(a.evolve())
    assert not a.bank
    assert all("private skill" not in p for p in prompts)


def test_sealed_properties_and_invalid_order(monkeypatch):
    class Sealed(Scores):
        @property
        def test(self):
            raise AssertionError("held-out access")

        @property
        def dev(self):
            raise AssertionError("dev access")

    a, _, _ = search(monkeypatch, design("A"), {"A": 1}, benchmark=Sealed())
    assert asyncio.run(a.evolve()).files[PATH].content == b"A"
    b, _, _ = search(monkeypatch, [], {}, benchmark=Sealed())
    original = b.target.rollout

    async def reversed_rows(*args, **kwargs):
        return (await original(*args, **kwargs))[::-1]

    monkeypatch.setattr(b.target, "rollout", reversed_rows)
    with pytest.raises(ValueError, match="order"):
        asyncio.run(b.evolve())


@pytest.mark.parametrize("ending", ["\r", "\r\n", "\n"])
@pytest.mark.parametrize("changed", [False, True])
def test_native_instruction_identity(monkeypatch, tmp_path, ending, changed):
    from types import SimpleNamespace

    from flashrsi.agents.miniagent.runtime import agent

    received = []
    proposal = "ONE" + ending + "TWO"
    a, _, _ = search(monkeypatch, design(proposal), {})

    async def chat(messages, **kwargs):
        received.append(messages[0]["content"])
        return SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(content="0" if len(received) <= 2 else "1"),
                    finish_reason="stop",
                )
            ]
        )

    async def run(self, prompt, working_dir=None):
        result = await agent.run(
            question=prompt,
            workspace_dir=self.files_dir,
            working_dir=tmp_path,
            runs_root=tmp_path,
            llm_config={"model_name": "offline"},
            max_turns=1,
        )
        return Trajectory(output=result["answer"], messages=tuple(result["messages"]))

    monkeypatch.setattr(agent.llm, "chat", chat)
    monkeypatch.setattr(MiniAgent, "_run", run)
    a.target.set_scope({"prompt": "rw", "skill": "rw"})
    root = a._candidate(
        a.target.snapshot,
        {
            PATH: "OLD" if changed else "ONE\nTWO  \n",
            "skills/catalog/SKILL.md": "---\r\ndescription: example\r\n---\r\nbody",
        },
    )
    a.target.update(root)
    a.target.set_scope({"prompt": "rw"})
    final = asyncio.run(a.evolve())
    assert (final.id != root.id) == changed
    assert len(received) == (5 if changed else 2)
    assert len(set(received)) == 1 + changed
    assert (
        "## Available skill: catalog" in received[-1]
        and "## Skill: main" in received[-1]
    )


@pytest.mark.parametrize(
    "mode", ["forged", "event", "missing", "conflict", "duplicate"]
)
def test_incomplete_or_conflicting_activation(monkeypatch, mode):
    a, _, _ = search(monkeypatch, design("A"), {})

    async def run(self, prompt, working_dir=None):
        changed = self.snapshot.files[PATH].content == b"A"
        system = (
            self.snapshot.files[PATH].content.decode().rstrip()
            + "\n\n## Skill: main\n\n"
            + self.snapshot.files["skills/main.md"].content.decode()
        )
        messages = [dict(role="system", content=system)]
        if changed and prompt == "train-1":
            if mode == "forged":
                messages = [dict(role="system", content="A\n\n## Skill: fake")]
            elif mode == "event":
                messages = [
                    dict(role="system", content="OLD"),
                    dict(
                        type="ResourceActivated",
                        path=PATH,
                        snapshot_id=self.snapshot.id,
                    ),
                ]
            elif mode == "missing":
                messages = []
            elif mode == "conflict":
                messages.append(dict(role="system", content="OLD"))
            else:
                messages *= 2
        return Trajectory(output=str(int(changed)), messages=tuple(messages))

    monkeypatch.setattr(MiniAgent, "_run", run)
    asyncio.run(a.evolve())
    assert not a.bank


def test_sparse_evidence_cannot_claim_inactive_gains(monkeypatch):
    a, _, _ = search(monkeypatch, design("A"), {}, confirm_samples=2)
    measurements = []
    a._record = lambda label, record: (
        measurements.append(record) if label == "measurement" else None
    )

    async def run(self, prompt, working_dir=None):
        changed = self.snapshot.files[PATH].content == b"A"
        inactive = changed and prompt == "train-1"
        return Trajectory(
            output=str(int(inactive)),
            messages=()
            if inactive
            else (dict(role="system", content=self.system_instruction(self.snapshot)),),
        )

    monkeypatch.setattr(MiniAgent, "_run", run)
    assert asyncio.run(a.evolve()) == a.seed.snapshot
    assert measurements[-1]["coverage"] == measurements[-1]["version_score"] == 0.5
    assert not measurements[-1]["eligible"] and not a.bank


def test_donor_order_and_predeclared_cutoff(monkeypatch):
    replies = (
        design("A")
        + design("B", "retrieval")
        + design("C", "format")
        + [dict(content="D")]
    )
    a, _, prompts = search(
        monkeypatch,
        replies,
        {"A": 0.9, "B": 0.7, "C": 0.6, "D": 0.8},
        max_steps=2,
        candidates=3,
        max_rollouts=14,
    )
    asyncio.run(a.evolve())
    assert prompts[-1].endswith("Donor file:\nB")
    assert a.bank["prompt", "retrieval"].score == 0.8
    assert a.cutoff == pytest.approx(2.63826, abs=0.0001)


@pytest.mark.parametrize("name", ["./main", "MAIN", "probe"])
def test_skill_alias_matches_native(monkeypatch, name):
    from flashrsi.agents.miniagent.runtime import workspace

    a, _, _ = search(monkeypatch, [], {})
    a.target.set_scope({"config": "rw", "skill": "rw"})
    snap = a._candidate(
        a.target.snapshot,
        {
            "agent.yaml": yaml.safe_dump({"skills": [name]}),
            "skills/probe.MD": "probe\r\nbody",
        },
    )
    with snap._export(full=True) as root:
        if (root / "skills" / f"{name}.md").exists():
            assert (
                a.target.system_instruction(snap) == workspace.load(root).system_prompt
            )
        else:
            with pytest.raises(ValueError, match="skill"):
                a.target.system_instruction(snap)


@pytest.mark.parametrize("flat", ["probe.md", "PROBE.md", "probe.MD"])
def test_snapshot_shadow_check_matches_volume(monkeypatch, flat):
    a, _, _ = search(monkeypatch, [], {})
    a.target.set_scope({"skill": "rw"})
    snap = a._candidate(
        a.target.snapshot,
        {
            f"skills/{flat}": "flat",
            "skills/probe/SKILL.md": "---\ndescription: example\n---\nbody",
        },
    )
    with snap._export(full=True) as root:
        if (root / "skills/probe.md").exists():
            with pytest.raises(ValueError, match="shadows"):
                a.target.system_instruction(snap)
        else:
            assert "Available skill: probe" in a.target.system_instruction(snap)


@pytest.mark.parametrize(
    "skills",
    [
        ["../prompts/system"],
        ["/outside"],
        [None],
        ["missing"],
        "main",
        ["x/../main"],
        ["C:outside"],
    ],
)
def test_bad_skill_config_aborts_before_dispatch(monkeypatch, skills):
    a, calls, prompts = search(monkeypatch, [], {})
    a.target.set_scope({"config": "rw"})
    a.target.update(
        a._candidate(
            a.target.snapshot, {"agent.yaml": yaml.safe_dump({"skills": skills})}
        )
    )
    a.target.set_scope({"prompt": "rw"})
    with pytest.raises(ValueError, match="skill"):
        asyncio.run(a.evolve())
    assert not calls and not prompts and a.spent == 0


def test_system_instruction_matches_native_editor_and_null_yaml(monkeypatch, tmp_path):
    from flashrsi.agents.miniagent.runtime import editor, workspace

    a, _, _ = search(monkeypatch, [], {})
    snap = a.target.snapshot
    with snap._export(full=True) as root:
        bundle = workspace.load(root)
        assert a.target.system_instruction(snap, editing=False) == bundle.system_prompt
        editor.attach(bundle, tmp_path)
        assert a.target.system_instruction(snap, editing=True) == bundle.system_prompt

    a.target.set_scope({"config": "rw"})
    null_snap = a._candidate(
        a.target.snapshot,
        {"agent.yaml": yaml.safe_dump({"prompts": None, "skills": None})},
    )
    with null_snap._export(full=True) as root:
        assert (
            a.target.system_instruction(null_snap, editing=False)
            == workspace.load(root).system_prompt
        )


def test_worker_json_object_parser_handles_fences_and_prose():
    from flashrsi.algorithms.harnessbank import _object

    assert _object('```json\n{"content": "ok"}\n```') == {"content": "ok"}
    assert _object(
        'Here is the result:\n{"why": "planning", "path": "a"}\nThanks!'
    ) == {
        "why": "planning",
        "path": "a",
    }
    assert _object('[{"why": "planning"}]') == {}
    assert _object("not json at all") == {}
