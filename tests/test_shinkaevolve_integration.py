"""ShinkaEvolve's SearchQA quickstart, with local questions and scripted roles."""

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import yaml

from flashrsi import _launch, _startup, cli, runner
from flashrsi.agents import MiniAgent
from flashrsi.algorithms import ShinkaEvolve
from flashrsi.config import load_config
from flashrsi.core import Trajectory
from flashrsi.integrations import supplied_context

TEMPLATE = (
    Path(__file__).resolve().parents[1] / "examples/quickstarts/shinkaevolve.yaml"
)


@pytest.fixture
def local_config(tmp_path, monkeypatch):
    values = yaml.safe_load(TEMPLATE.read_text(encoding="utf-8"))
    values["run"]["output_dir"] = str(tmp_path / "runs")
    paths = {}
    for role, count in (("train", 2), ("dev", 1), ("test", 2)):
        rows = [
            {
                "id": f"{role}-{i}",
                "question": f"Colour {role}-{i}?",
                "context": "The colour is red.",
                "answer": "red",
            }
            for i in range(count)
        ]
        path = tmp_path / f"{role}.json"
        path.write_text(json.dumps(rows), encoding="utf-8")
        paths[role] = str(path)
    values["benchmark"]["data_path"] = paths
    values["agent"]["llm"].update(model_name="local-target", api_key="target-secret")
    values["algorithm"]["worker"]["llm"].update(
        model_name="local-worker",
        api_key="worker-secret",
        base_url="https://worker.invalid/v1",
    )
    config = tmp_path / "shinkaevolve.local.yaml"
    config.write_text(yaml.safe_dump(values), encoding="utf-8")
    monkeypatch.setattr(_startup.shutil, "which", lambda name: name)
    docker = AsyncMock(return_value=SimpleNamespace(returncode=0, stdout="linux"))
    monkeypatch.setattr(_startup, "_docker", docker)
    return config


def test_searchqa_check_only_requires_target_endpoint(
    local_config, tmp_path, monkeypatch, capsys
):
    blocked = AsyncMock(
        side_effect=AssertionError("startup must not run a model or task")
    )
    monkeypatch.setattr(MiniAgent, "_run", blocked)
    monkeypatch.setattr(MiniAgent, "rollout", blocked)
    monkeypatch.setattr(ShinkaEvolve, "evolve", blocked)
    original = runner._prepare

    async def inspect(config):
        algorithm = await original(config)
        assert isinstance(algorithm, ShinkaEvolve)
        assert algorithm.target._env_runner is supplied_context._solve
        assert algorithm.worker._env_runner is None
        assert algorithm.target.config.llm.base_url == "https://target.invalid/v1"
        assert algorithm.worker.config.llm.base_url == "https://worker.invalid/v1"
        return algorithm

    monkeypatch.setattr(runner, "_prepare", inspect)
    args = ["run", "--config", str(local_config), "--check-only"]
    with pytest.raises(SystemExit) as exc:
        cli.main(args)
    assert exc.value.code == 2
    assert "explicit agent.llm.base_url" in capsys.readouterr().err
    assert cli.main(args + ["--agent.llm.base_url", "https://target.invalid/v1"]) == 0
    assert "train=2, dev=1, test=2" in capsys.readouterr().out
    blocked.assert_not_called()
    assert not (tmp_path / "runs").exists()


def test_template_role_overrides_and_saved_config(
    local_config, tmp_path, monkeypatch, capsys
):
    template = yaml.safe_load(TEMPLATE.read_text(encoding="utf-8"))
    for section in (template["agent"], template["algorithm"]["worker"]):
        assert section["llm"]["base_url"] is None
        assert section["llm"]["api_key"] is None
    for role in ("AGENT", "WORKER"):
        monkeypatch.setenv(f"FLASHRSI_{role}_MODEL", f"env-{role}")
        monkeypatch.setenv(f"FLASHRSI_{role}_API_KEY", f"env-{role}-secret")
        monkeypatch.setenv(
            f"FLASHRSI_{role}_BASE_URL", f"https://{role.lower()}.invalid/env"
        )
    config = _launch._load(local_config)
    for role, section in (("AGENT", config.agent), ("WORKER", config.algorithm.worker)):
        assert section.llm.model_name == f"env-{role}"
        assert section.llm.api_key == f"env-{role}-secret"
        assert section.llm.base_url == f"https://{role.lower()}.invalid/env"

    args = [
        "run",
        "--config",
        str(local_config),
        "--prepare-only",
        "--agent.llm.base_url=https://target.invalid/cli",
        "--set",
        "algorithm.worker.llm.model_name=cli-worker",
    ]
    assert cli.main(args) == 0
    (path,) = (tmp_path / "runs").glob("*/config.yaml")
    raw = path.read_text(encoding="utf-8")
    assert "secret" not in raw + capsys.readouterr().out
    saved = load_config(path)
    assert saved.agent.llm.model_name == "local-target"
    assert saved.agent.llm.base_url == "https://target.invalid/cli"
    assert saved.algorithm.worker.llm.model_name == "cli-worker"
    assert saved.algorithm.worker.llm.base_url == "https://worker.invalid/v1"
    assert saved.agent.llm.api_key is saved.algorithm.worker.llm.api_key is None


def test_runner_keeps_first_train_winner_and_only_then_tests(local_config, monkeypatch):
    prompts = ("compare alternate hypotheses", "read and verify evidence")
    edits = iter(prompts)

    async def edit(self, prompt, working_dir=None):
        (working_dir / self.instruction_file).write_text(next(edits), encoding="utf-8")
        return Trajectory(output="updated")

    async def solve(agent, task):
        # Both new versions tie, strictly above the unmodified seed.
        prompt = agent.snapshot.files[agent.instruction_file].content.decode()
        return Trajectory(output="red" if prompt in prompts else "blue")

    monkeypatch.setattr(MiniAgent, "_run", edit)
    monkeypatch.setattr(supplied_context, "_solve", solve)
    config = load_config(
        local_config,
        overrides={
            "agent": {"llm": {"base_url": "https://target.invalid/v1"}},
            "algorithm": {"max_steps": 2, "eval_samples": 2},
        },
    )
    directory, summary = asyncio.run(runner._run(config))
    records = [
        json.loads(path.read_text(encoding="utf-8"))
        for path in sorted((directory / "trajectories").glob("*.json"))
    ]
    first, second = [r for r in records if r.get("kind") == "evaluate"]
    assert first["snapshot_id"] != second["snapshot_id"]
    assert first["score"] == second["score"] == 1
    (promotion,) = [r for r in records if r.get("kind") == "promote"]
    assert promotion["candidate_id"] == first["snapshot_id"] == summary["snapshot_id"]
    assert records[-2] == promotion
    assert records[-1]["snapshot_id"] == promotion["candidate_id"]
    batches = [r for r in records if "trajectories" in r]
    versions = [promotion["parent_id"], first["snapshot_id"], second["snapshot_id"]]
    assert [batch["snapshot_id"] for batch in batches[:-1]] == [
        version for version in versions for _ in range(2)
    ]
    task_ids = [
        sorted(t["task"]["task_id"] for t in batch["trajectories"]) for batch in batches
    ]
    assert task_ids == [["train-0", "train-1"]] * 6 + [["test-0", "test-1"]]
    assert summary["test_tasks"] == 2 and summary["test_score"] == 1
