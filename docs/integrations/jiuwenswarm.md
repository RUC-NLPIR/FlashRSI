# JiuwenSwarm

JiuwenSwarm runs a single Target or Worker agent through its native Process SDK. FlashRSI starts a fresh process for each invocation, loads that agent's selected Snapshot, and records the native output, events and usage. Choose `agent.work.normal` (default) or `agent.code.normal`. Configure the Worker independently under `algorithm.worker`.

| Component | Snapshot files |
| --- | --- |
| `prompt` | `prompts/system.md`, supplied as agent instructions in the native system prompt in both modes |
| `code` | JiuwenSwarm’s `prompt_builder.py`, openJiuwen’s `react_agent.py`, and Python helpers they import from `runtime/jiuwen_extensions/` |
| `skill` | `skills/**` |
| `tool` | `tools/<name>/tool.json` and `run.py`, plus any accompanying files |
| `config` | `config.yaml` |

Each task loads these two modules from its selected Snapshot. The pinned wheels supply their supporting packages and native Process CLI (JiuwenSwarm 0.2.8 and openJiuwen Agent Core 0.1.20). The adapter supplies the model connection at run time. [Pinned source revisions](../../flashrsi/agents/jiuwenswarm/upstream.json)

### Algorithm edit scopes

| Algorithms | What the Worker can change |
| --- | --- |
| OPRO, GEPA, EvoPrompt, ACE | The Target instruction file, `prompts/system.md`. |
| SkillOpt, SkillAdam, Evo-Harness | Native skills under `skills/<name>/SKILL.md`. SkillAdam needs an existing Markdown skill. Evo-Harness can also read the configuration. |
| AHE, ADAS, Arbor, DarwinX, Meta-Harness, RRSI, ShinkaEvolve | All five declared components. For example, a candidate can change when the ReAct loop stops, import its own Python helper, or update the native configuration. |
| ModularRSI | The existing files listed under each branch in `algorithm.modules`. |

By default each run selects the skill directories present in its Snapshot. Set `agent.skills` to a list when you want a fixed selection. For SkillAdam with the example seed below, use `algorithm.skill_path: skills/qa/SKILL.md`.

For ModularRSI, replace the module map in the [five-branch example](../../examples/modular_rsi.yaml) with this map under `algorithm`. The native ReAct implementation keeps the loop, tool dispatch, observation handling, context construction and completion checks in one file. Branches can therefore edit the same file before integration. If you seed a custom tool, you can also list its script under `tool_use`.

```yaml
modules:
  agent_loop: [&loop runtime/openjiuwen/core/single_agent/agents/react_agent.py]
  tool_use: [*loop]
  observation_management: [*loop]
  context_management: [*loop, prompts/system.md]
  task_completion_detection: [*loop]
```

The native Process SDK exposes each Snapshot tool to the model and routes calls to its script in the current task workspace. A Worker with write access to the `tool` component can add one by creating its two files in the candidate checkout. Saving or restoring the Snapshot preserves the tool set. [Tool authoring example](../../flashrsi/agents/jiuwenswarm/tools/README.md)

## Configure a Docker-backed Target

From the repository root, install FlashRSI with the [installation guide](../guide/installation.md). Build the seven native wheels once for a Linux x86-64 Docker environment with BuildKit. The build needs access to the pinned GitHub and GitCode sources.

```bash
docker buildx build --platform linux/amd64 --output type=local,dest=.cache/jiuwenswarm/wheels - < flashrsi/agents/jiuwenswarm/wheels.Dockerfile
```

To start SkillOpt with an editable QA skill, create the initial source directory. The command expects a new output path.

```bash
uv run python -m scripts.prepare_jiuwenswarm_example --output .cache/jiuwenswarm/seed
```

Copy [the existing SearchQA quickstart](../../examples/quickstart_launch.yaml) next to the original so its data path still resolves. Replace the `agent` section with the following, using absolute paths to the directories you prepared.

```yaml
agent:
  name: jiuwenswarm
  mode: agent.work.normal
  source_dir: /absolute/path/to/.cache/jiuwenswarm/seed
  container_wheels: /absolute/path/to/.cache/jiuwenswarm/wheels
  llm:
    model_name: YOUR_MODEL
    base_url: https://your-provider.example/v1
    api_key: null
```

Set the Target key with `FLASHRSI_AGENT_API_KEY`. Configure the Worker's model, base URL and key independently in the quickstart or with `FLASHRSI_WORKER_MODEL`, `FLASHRSI_WORKER_BASE_URL` and `FLASHRSI_WORKER_API_KEY`. Run the launcher with the path to your copy.

```bash
python scripts/run_experiment.py --config examples/jiuwenswarm.local.yaml
```

The launcher prepares the benchmark. Each SearchQA Target container installs the native wheels and their dependencies, then runs the selected skills and code with access to the configured model endpoint. For a host-executed Target, `agent.python` selects the Python interpreter with those dependencies installed.

## Configure a Worker

Both the standard `flashrsi run --config ...` CLI and the experiment launcher accept `algorithm.worker.type: agent` with `name: jiuwenswarm`. The Worker runs on the host, including when the Target runs in a benchmark container. Install the native wheels and their dependencies in a separate Python 3.12 environment on a compatible host; `agent.container_wheels` only prepares Target containers.

For Linux x86-64, reuse the wheels built above:

```bash
python3.12 -m venv .venv-jiuwen-worker
.venv-jiuwen-worker/bin/python -m pip install .cache/jiuwenswarm/wheels/*.whl
```

Keep the algorithm's existing settings and replace its `worker` block:

```yaml
algorithm:
  name: skillopt
  worker:
    type: agent
    name: jiuwenswarm
    python: /absolute/path/to/.venv-jiuwen-worker/bin/python
    mode: agent.work.normal
    max_turns: 10
    timeout: 300
    llm:
      model_name: YOUR_WORKER_MODEL
      base_url: https://your-provider.example/v1
      api_key: YOUR_WORKER_API_KEY
```

For the experiment launcher, use `api_key: null` and supply `FLASHRSI_WORKER_API_KEY` instead. The direct CLI needs credentials in its configuration or CLI overrides. Target credentials are not inherited. An optional `algorithm.worker.source_dir` selects the Worker's own prompt, skills, tools and runtime; it is distinct from the Target's candidate directory.

For `ask`, Jiuwen returns analysis or candidate text (for example, SkillOpt applies the returned skill patch). For `edit`, the algorithm's candidate checkout becomes Jiuwen's native working/project directory, and file changes are captured by the algorithm after the call. The framework appends the corresponding Worker instructions to the native agent instructions for that call only, without writing them into either Snapshot. Native tool policies still apply; a candidate edit must be performed in the supplied directory. This instruction scope is not an operating-system sandbox.
