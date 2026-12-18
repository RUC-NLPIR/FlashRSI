"""CLI argument parsing and configuration overrides."""

import pytest

from flashrsi import cli


def test_explicit_role_names_map_to_configuration_paths():
    args = cli._parser().parse_args(
        [
            "run",
            "--algorithm",
            "skillopt",
            "--benchmark",
            "searchqa",
            "--agent-harness",
            "miniagent",
            "--model",
            "target-model",
            "--worker-model",
            "worker-model",
        ]
    )

    overrides = cli._overrides(args)
    assert overrides["algorithm"]["name"] == "skillopt"
    assert overrides["benchmark"]["name"] == "searchqa"
    assert overrides["agent"]["name"] == "miniagent"
    assert overrides["agent"]["llm"]["model_name"] == "target-model"
    assert overrides["algorithm"]["worker"]["llm"]["model_name"] == "worker-model"


def test_short_algorithm_and_legacy_agent_aliases_remain_supported():
    args = cli._parser().parse_args(
        ["run", "--algo", "opro", "--agent", "codex"]
    )

    overrides = cli._overrides(args)
    assert overrides["algorithm"]["name"] == "opro"
    assert overrides["agent"]["name"] == "codex"


@pytest.mark.parametrize(
    "command",
    [["run"], ["evaluate", "--snapshot", "sample.json"]],
    ids=["run", "evaluate"],
)
@pytest.mark.parametrize("value", ["null", "false", "123", "[]", "invalid"])
def test_non_mapping_run_override_reports_usage_error(command, value, capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main([*command, "--check-only", "--set", f"run={value}"])

    assert exc.value.code == 2
    stderr = capsys.readouterr().err
    assert "Cannot set run.mode: run is not a mapping" in stderr
    assert "Traceback" not in stderr


def test_run_overrides_preserve_mapping_fields():
    args = cli._parser().parse_args(
        ["run", "--set", "run={}", "--set", "run.output_dir=./runs"]
    )
    assert cli._overrides(args)["run"] == {"mode": "run", "output_dir": "./runs"}
