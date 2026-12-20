# AIDE²

**English** · [简体中文](./aide2.zh-CN.md) · [All algorithms](./integrations/algorithms.md)

AIDE² searches at two levels. The **Target** uses public feedback to choose one solution for each task. A fixed **Worker** rewrites the Target's search code. Only the submitted solution receives a private grade, and the mean dev grade determines which version of the code becomes the next parent.

FlashRSI's `aide2` adapts the outer loop of [AIDE², Algorithm 1](https://arxiv.org/html/2609.26457v1#S2.SS1) from the paper. The [offline example](../examples/aide2_minimal.py) demonstrates both levels. The [MiniAgent + SWE-bench Verified configuration](../examples/quickstarts/aide2_swe_bench.yaml) is a template. Its model cost, isolation and repair performance have yet to be validated in a live run.

## Try both levels offline

Get the example from a matching source checkout. The wheel contains the algorithm and **does not include the example scripts**. From the repository root with FlashRSI installed, run the following command. The example uses local data, a scripted Worker and temporary directories. It needs no API key, network access or Docker.

```bash
python examples/aide2_minimal.py
```

A solution is a job ordering rule. Assign each job to the less busy of two machines, choosing the first on ties. Efficiency is total duration divided by twice the larger load. On the public jobs `[1, 1, 2]`, FIFO scores 2/3. Longest processing time first (LPT) and Reverse both score 1.

The Target tries FIFO, then the first variant. Only a strict improvement over FIFO opens the other branch. Otherwise the Target submits early. The fixed evaluator rejects a fourth public trial before running it. The Worker edits only the order and tie rule in `policy.txt`.

| Version | Parent | Variant order | Public tie | Submission | Private score | Decision |
| --- | --- | --- | --- | --- | --- | --- |
| a0 | Seed | LPT, Reverse | First | LPT | 6/7 | Baseline |
| a1 | a0 | LPT, Reverse | Last | Reverse | 1 | Accept |
| a2 | a1 | Reverse, LPT | Last | LPT | 6/7 | Keep a1 |

The JSON shows the Snapshot lineage, public nodes and loads, submissions and grades. Expect **9 public evaluations, 3 private grades, 2 edits and a1 selected**. This calls `evolve()` only. The [tests](../tests/test_aide2_minimal.py) change public jobs to exercise early stopping, then change private jobs while holding the Snapshot fixed. The latter changes grades without changing that version's submission. A fresh outer search can therefore select a different parent. Both datasets are visible in the example source. This checks information flow under a restricted interpreter.

## How the outer search works

1. Score the seed on a nonempty, fixed dev set. Dev IDs must be unique and disjoint from test. Train is unused.
2. Give the same independent file-editing Worker a detached checkout of the current best Snapshot, its aggregate score and a bounded history of proposals, diffs and decisions. The algorithm excludes raw private labels, verifier logs and test data from the prompt.
3. Commit one edit against that parent. Only the declared `code` component is writable. Unchanged, invalid or out-of-scope edits consume an attempt without a comparable grade.
4. For each valid version run the full dev set once per repeat. Average all task grades over all repeats with equal weight. Reuse the incumbent's score. Only a strict gain changes the parent. A tie keeps the earlier best.
5. Promote the best Snapshot once. The runner evaluates that version on sealed test once after search, independent of the repeat count.

A confirmed solver turn limit keeps the benchmark's grade and error status. A crash attributable to an edited line discards the whole candidate's score, including completed repeats. The next edit starts from the previous best. A failed baseline, Worker failure, infrastructure error, inconsistent limit evidence or incomplete grade stops the search. See [selection](../flashrsi/algorithms/aide2/__init__.py) and [error attribution](../flashrsi/algorithms/aide2/_execution.py).

| Algorithm field | Default | Unit |
| --- | ---: | --- |
| `max_steps` | 2 | Worker edit attempts P, excluding the seed |
| `num_rollouts` | 2 | Full dev repeats R per version, including the seed |
| `max_evidence_chars` | 16000 | Character limit on serialized proposal history, newest first |

All three values are positive integers. The Target owns the inner search. Registration alone cannot guarantee that a harness iterates or that a benchmark keeps private grading separate.

## Configure MiniAgent and SWE-bench Verified

Use [installation with the all extra](./guide/installation.md), Git, Docker CLI and a reachable Linux daemon. Use Linux or WSL for the MiniAgent Worker's shell. The host checks the [pinned SWE-bench evaluator](../flashrsi/integrations/_swe_grade.py). Allow for dataset access, image pulls and dependency setup. The Target needs a model endpoint reachable from the task environment.

From the source root, first inspect what the unfilled template saves. This creates a run directory with redacted settings and performs no startup checks.

```bash
flashrsi run --config examples/quickstarts/aide2_swe_bench.yaml --prepare-only
```

Copy the YAML beside the original as `aide2_swe_bench.local.yaml`. Keep it private. Set `model_name`, `api_key` and `base_url` separately in `agent.llm` and `algorithm.worker.llm`. The Target URL is mandatory. Keep `algorithm.worker.type: agent` and `algorithm.worker.name: miniagent`. The direct CLI reads the file and CLI overrides. The separate [experiment launcher](./experiment-launcher.zh-CN.md) also accepts `FLASHRSI_AGENT_*` and `FLASHRSI_WORKER_*` overrides.

```bash
flashrsi run --config examples/quickstarts/aide2_swe_bench.local.yaml --check-only
```

This checks prerequisites and initializes the roles, benchmark and algorithm. It can download the pinned dataset unless a local source or cache is available. It runs no tasks and does not validate remote credentials, model availability or task execution. **Removing `--check-only` starts the experiment and can incur charges.**

### Task split and execution budget

[Verified](../flashrsi/benchmarks/swe_bench/__init__.py) publishes one test collection. The template uses seed 42 to create custom partitions of 1 train, 2 dev and 1 test task. The seed controls the data split. These results cannot be reported as official leaderboard scores.

With T dev tasks the upper bound is `(P + 1) × T × R`. The example permits **12 dev task executions** (3 versions × 2 tasks × 2 repeats), **2 Worker edits** and **1 final test task**. Invalid proposals or early failures can reduce these counts. Model requests, public test commands and completed verifier runs have separate counts.

| Role | Configured limits | Enforcement |
| --- | --- | --- |
| Target | 60 turns, 1,800 s, default 4,096 output tokens per main request | The editable MiniAgent loop counts turns. The SWE host bounds the execution phase at the configured timeout plus a 30 s default cleanup allowance. |
| Worker | 30 turns, 600 s, default 4,096 output tokens per main request | The local MiniAgent adapter times out the edit process. |
| SWE verifier | 900 s per evaluation | The host runs a separate evaluation phase. Setup and cleanup have their own deadlines. |

The [MiniAgent manifest](../flashrsi/agents/miniagent/components.yaml) puts `runtime/**`, `middleware/**` and `sub_agents/**` in `code`. Other declared components are readable. The Worker runs locally with shell access. Its detached directory does not restrict arbitrary host access. Use a trusted Worker or independently restrict files, credentials and tools. During solving the [SWE integration](../flashrsi/integrations/swe_bench.py) restricts model traffic to configured origins. Review the actual mounts, network access and logs before relying on isolation.

## Audit a run

- In `trajectories/`, match each dev record to its Snapshot and repeat. Check the Worker's editing base, `decision` records, changed paths and the single final promotion against `snapshots/`. Recompute grades from each task's `resolved` metric. Count test records only after promotion.
- Inspect a Target trace for an edit, public local test output, another edit responding to that output and one final `SWEBenchPatch`. For a finished solve, match its task, checksum, Snapshot and image to the separate `SWEBenchVerifier` and check `resolved`. Error trajectories can receive zero without a completed verifier. Check that private tests and verdicts never return to solving or the next edit.
- Use `config.yaml`, `result.json` or `error.json`, and `end-summary.json` to reconcile settings, outcomes and usage. Keep internal traces private. A grade record has `cost_verified: false`. Treat missing usage as unknown. Equal-cost claims require independent measurement and enforcement of both model and solution execution costs.

## What the comparison can show

The paper's main experiment keeps the outer optimizer fixed. Here a fixed editing Worker replaces AIDE-human, a fixed dev split replaces the selection suite, and MiniAgent uses ReAct with local test feedback in place of the paper's initial AIDE₀ tree search. The template uses small development budgets. It does not reproduce the paper's models, cost controls, selection results or outer-optimizer promotion experiment.

Compare the unchanged Target, [Meta-Harness](./meta-harness.md) and AIDE² using the same starting Snapshot, task IDs, images, model settings per role, per-task limits and total resource ceiling. Meta-Harness starts edits from the seed with access to historical source and full traces. Report differences in editable scope, evidence and repeats, plus independent run counts, dev and test scores, tokens by role, evaluation counts, costs, failures and unscored proposals. To isolate the parent-selection effect, vary only that rule in a separate comparison. A tiny dev gain alone cannot establish generalization.
