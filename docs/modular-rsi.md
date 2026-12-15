# ModularRSI

**English** · [简体中文](./modular-rsi.zh-CN.md)

[All algorithms](./integrations/algorithms.md) · [MiniAgent configuration](../examples/modular_rsi.yaml) · [Claude Code configuration](../examples/modular_rsi_claude_code.yaml)

ModularRSI evolves independent module branches from one seed, then combines and refines them. Repeated executions of the same train task supply successful and failed traces for diagnosis. File checks, diff review, and execution gates decide whether a branch advances; there is no train/dev score-improvement gate or best-score archive. A candidate can replace its parent despite equal or lower task scores if it passes those checks.

## Requirements

Train must be non-empty, its task IDs unique and disjoint from dev/test IDs. Dev is not used for diagnosis, candidate selection, or Worker prompts. The runner evaluates the final selected Snapshot on test. The algorithm uses the current `benchmark.train`; an independent external evolution dataset is optional.

The Worker must be a separate Agent instance with `algorithm.worker.type: agent`. It keeps its own harness resources, model, and connection settings while editing Target checkouts. Target and Worker may use different harnesses. The Target's active Snapshot changes only at final promotion, so a broken candidate does not replace the Worker's execution resources.

`algorithm.modules` must name either all five runtime modules or the extension modules below. Every module needs a non-empty list of existing Target Snapshot files. `evolve_scope = {"*"}` permits Target components generally, while module file lists further restrict each edit.

## Module boundaries

For MiniAgent, the five functional modules can map to native files as follows:

```yaml
modules:
  agent_loop: [runtime/agent.py]
  tool_use: [runtime/agent.py, tools/shell.py]
  observation_management: [runtime/agent.py, runtime/tool_result.py]
  context_management: [runtime/agent.py]
  task_completion_detection: [runtime/agent.py]
```

Multiple modules may share a file. The framework enforces **file boundaries**; functional boundaries within those files are instructions checked by the Worker review, not AST isolation or function-level permissions. `file.py::function` is not accepted. Changes may add or remove functions, signatures, or decorators inside allowed files; new file paths must already exist in the initial resource mapping to be eligible.

Analysis, editing and review prompts divide responsibility for shared methods. `agent_loop` coordinates steps and loop state, `tool_use` dispatches tools and handles errors, `observation_management` processes individual results, `context_management` retains and compacts history across steps, and `task_completion_detection` decides when and how to finish. Integration prompts prioritize small runnable changes that preserve shared interfaces and reserve time to check helper definitions, call signatures and state initialization.

Claude Code exposes native extension resources instead of its closed runtime source. Its four-module configuration is:

```yaml
modules:
  prompt: [CLAUDE.md]
  skill: [skills/workflow/SKILL.md]
  hook: [hooks/hooks.json]
  tool: [.mcp.json]
```

The `tool` branch edits native MCP server registration in `.mcp.json`, including server names, endpoints, and launch arguments. The example starts with an empty `mcpServers` object. Supply the available services and their prerequisites before asking the Worker to configure them. Claude Code loads the selected Snapshot's registration through its SDK. Credentials belong in the runtime environment. Benchmark task tools, environments, and graders remain under their benchmark integrations.

The example grants this branch access to `.mcp.json`. To evolve a local MCP server implementation as well, declare its files as Target resources and explicitly include their existing paths in `modules.tool`. Registering a service requires its dependencies and connectivity wherever the Target runs, including task containers.

MCP changes have an additional acceptance gate. A changed `.mcp.json` must be valid JSON with an `mcpServers` mapping. Compared with the initial Snapshot, each added or reconfigured server must be connected and expose tools in every sampled execution, and at least one of its discovered tools must have a completed, non-error call across the sampled tasks. Changes to other declared `modules.tool` files require this evidence for all currently registered servers. Removed servers must no longer be loaded. The initial merge and subsequent integration candidates use the same sampled checks. Only the last attempt for each task counts. Unchanged MCP resources add no such requirement.

Claude Code records native SDK discovery and matched tool requests/results in an `MCPStatus` trajectory message, excluding server configs and credentials. Missing evidence, pending/failed/auth-required connections, empty tool discovery, or no successful call reject the candidate. Other adapters must provide equivalent `MCPStatus` evidence for this gate; missing evidence is not treated as success. The gate reads actual execution traces and does not invoke arbitrary tools itself. Use training tasks that exercise the affected tools and a sufficient `validation_samples` budget; an unrelated sampled task can leave a useful change unverified and therefore rejected. A successful protocol-level tool result does not prove its content is correct or the change improves benchmark scores.

The [Claude Code example](../examples/modular_rsi_claude_code.yaml) supplies these files and native plugin resources through `source_dir`, and uses a separate editing Worker. Claude Code retains its native execution loop. Existing three-module configurations with prompt, skill, and hook remain supported. File lists are exact paths, not directory globs. Changing harnesses requires a matching resource directory and module mapping; neither is inferred from the harness name.

## Run a small example

Follow [Installation](./guide/installation.md) and configure the Target and Worker separately in [examples/modular_rsi.yaml](../examples/modular_rsi.yaml). Its Target and module mapping use MiniAgent. To use the bundled local SearchQA tasks instead of the example's Terminal-Bench tasks, run from the repository root:

```bash
flashrsi run --config examples/modular_rsi.yaml \
  --benchmark searchqa \
  --benchmark.data_path ./examples/data/quickstart.jsonl \
  --algorithm.num_epochs 1 \
  --algorithm.integration_epochs 1 \
  --algorithm.batch_size 1 \
  --algorithm.num_rollouts 2 \
  --algorithm.validation_samples 1
```

The example's `split_counts: {train: 1, dev: 1, test: 1}` remains in effect. This still evolves five branches and performs integration, so one epoch is not one Worker edit. Append `--check-only` for initialization without model calls or remote authentication validation. For native Terminal-Bench or SWE tasks, configure the corresponding dataset and execution environment; see [Terminal configuration](../examples/modular_rsi.yaml) and [SWE configuration](../examples/quickstarts/modular_rsi_swe_bench.yaml).

## Branch evolution and admission

1. Start each module branch from the same initial Snapshot and evolve them sequentially in configuration order. Branches do not inherit other modules' intermediate edits or success memories. One seeded random generator is shared across shuffles and execution-gate sampling.
2. Shuffle train each epoch and divide it into batches. Execute the current branch on each batch `num_rollouts` times. A trajectory is successful only if its status is `finished` and its primary metric reaches `success_threshold`.
3. Group evidence by task: mixed success/failure is `contrastive`, all successes is `positive`, and no success is `negative`. Negative tasks may receive the most recently stored successful trajectory from an earlier visit in this branch. Prompts ask for same-task contrasts, failure diagnosis, or efficiency improvements as appropriate.
4. Ask the Worker for findings. Merge findings aimed at the same file, count distinct supporting task IDs, sort by that count, and keep up to `edit_budget` file targets. Equal counts preserve first appearance in the reply. An empty findings list skips editing for that batch.
5. Make one directory-editing call for the selected findings. Check the actual changed paths, compile changed surviving `.py` files, and reject empty edits. Review the complete diff, including executable-bit changes. When it exceeds the review limit, record its size and the limit, then decline the edit.
6. If the Worker accepts the diff, sample up to `validation_samples` distinct random tasks from this batch. Both normal completion and confirmed turn exhaustion pass the execution check. No correct answer or score improvement is required.
7. Advance to the candidate only if these checks pass; otherwise keep the previous branch version. Accepted module edits enter that branch's history. Continue through all batches and epochs, then retain the last accepted version of each branch.

There is no score tie breaker: an equally scoring candidate can advance, and a lower-scoring candidate can also advance. `success_threshold` controls evidence grouping, not admission. The primary metric is not required to lie in `[0, 1]`; choose the threshold in that metric's units.

## Review sources and evidence

Each review receives two read-only source trees in a separate temporary workspace. The diff's `before/` paths refer to the actual parent of this edit and its `after/` paths refer to the committed candidate. The prompt identifies both Snapshots by ID and relative directory. The algorithm passes the workspace via `worker.edit` so directory-restricted tools can read both trees. The Worker keeps its own runtime version. The framework removes file write permissions and verifies the contents and executable bits on return. Tampering aborts the run. The workspace is cleaned up even if the call fails.

Branch reviews use the module responsibility and prioritized findings. The initial merge review checks compatibility against module histories and file boundaries before any combined execution evidence exists. Each refinement review receives the integration goal, module histories and the same batch of parent execution evidence used for editing. History and contrast evidence each have their own `max_evidence_chars` allowance. This requires no extra analysis call.

For changed Python files, the reviewer receives a list of direct `self.method()` calls in top-level classes that newly lack a matching local method. This includes calls left behind after a method was removed. Inherited methods and callable attributes may be valid, so the list alone never vetoes a change. The check cannot establish that every path runs successfully.

## Integration and final selection

After independent branch evolution, the Worker edits a fresh seed checkout while reading temporary checkouts of all final module branches and their accepted-edit histories. It combines changes in shared files through ordinary file editing; the framework does not splice functions or mechanically overwrite one branch with another. Reference directories are removed before committing.

The initial merge goes through the same file, compilation, and diff review checks. Only a reviewed candidate that differs from the seed gets an execution check on up to `validation_samples` random train tasks. If there is no such candidate, refinement starts from the seed without checking it again.

The independent Worker can attempt repairs even if the merged version failed its sample. Refinement traverses train for `integration_epochs`, gathering contrastive evidence and requesting an edit directly in each batch without a separate findings call. The Worker can read the original branch checkouts and edit the union of declared module files. Each new version must pass review and an execution check sampled from its current batch.

Select the last accepted integration refinement. If no refinement passed, keep the initial merge if it passed its sample, otherwise return the seed. Neither merging nor final selection triggers a full-train acceptance run. Train traversal during refinement supplies evolution evidence. Selection does not rank candidates by train or dev scores.

## Evidence, reply formats, and failures

Findings must be a JSON array. Each item has exactly `target`, `task_ids`, `rationale`, and `change`; the target must be a declared module file, cited IDs must belong to the current batch, and rationale/change must be non-empty strings. The review must be exactly a JSON object with boolean `accept` and non-empty string `reason`. An outer Markdown JSON fence is tolerated by the parser, but prompts request plain JSON. Invalid JSON or schema errors abort the run rather than silently discarding findings.

Full contrast trajectories remain in experiment records and branch memory. When prompt evidence is too long, the algorithm retains each task's group, counts, and one recent example of each available polarity, plus historical success, then shortens text fields. If even that structure cannot fit, it raises an error. Normal history and findings blocks use the shared character limit. Integration receives module histories; it does not append integration edits to those module histories.

File or syntax errors, oversized diffs, and rejected reviews stop that edit. Worker failures propagate. Contrast evaluation records common code and protocol exceptions such as `NameError`, `ImportError`, and `KeyError` as batch-level failures without attributing them to a specific task. Later batches can try another edit.

Sampled checks use the termination reason of each task.

- A `finished` trajectory or confirmed turn exhaustion such as the host's `TURN_LIMIT_EXCEEDED` passes the execution check. Turn exhaustion keeps its original `error` status and grade and counts as a failure in contrast evidence. A bare `MAX_ITERATIONS_REACHED` or a traceback quoting a turn limit is insufficient.
- Code errors, protocol errors, unrecognized trajectory errors, and missing required MCP evidence decline the candidate. Unhandled exceptions can still propagate.
- If only recognized timeouts, rate limits, or environment failures remain, retry the affected tasks once. A batch-level `TimeoutError` or `ConnectionError` without per-task results retries the entire pending sample. Unresolved infrastructure failures give an `inconclusive` result and prevent admission.

## Parameters and cost

Implementation defaults belong under `algorithm`.

| Field | Default | Meaning |
| --- | --- | --- |
| `modules` | `{}` | Required five-runtime-module or three/four-extension-module mapping to existing files; the empty default cannot run. |
| `num_epochs` | `3` | Epochs per independent module; integer, at least 1. |
| `batch_size` | `10` | Train tasks per batch; integer, at least 1. |
| `num_rollouts` | `3` | Repeated executions per task for contrast evidence; integer, at least 2. |
| `integration_epochs` | `1` | Combined-harness refinement epochs; integer, at least 1. |
| `validation_samples` | `2` | Positive cap on distinct tasks sampled per check. The initial merge samples from train. Branch edits and refinements sample from the current batch. |
| `edit_budget` | `1` | Maximum prioritized file targets after finding consolidation; integer, at least 1. Not the number of edit attempts or a hard changed-file cap within the module. |
| `success_threshold` | `1.0` | Primary-metric threshold for successful contrast evidence. |
| `seed` | `42` | Integer seed for train shuffling and gate-task sampling, not model sampling. |
| `max_evidence_chars` | `60000` | Positive character limit for each evidence block, including trajectories, history and findings. |
| `max_review_diff_chars` | `null` | Optional positive character limit for the complete JSON-encoded diff in branch and integration reviews. Defaults to `max_evidence_chars`. It does not change the limit for other evidence or model output. |

Let M be the module count (3, 4, or 5), N the train size, B = `ceil(N / batch_size)`, E = `num_epochs`, I = `integration_epochs`, R = `num_rollouts`, and V = `min(validation_samples, batch_size)`.

| Work | Target task executions / Worker calls |
| --- | --- |
| Contrast evaluation across all branches and integration | `(M * E + I) * N * R` Target executions on a completed run |
| Branch and refinement samples | At most `(M * E + I) * B * V` additional Target executions before retries |
| Initial merge and final selection | At most `min(N, validation_samples)` additional Target executions before retries for the merge and zero for final selection |
| Independent module batches | One analysis call each; at most one edit and one review call each |
| Initial combination | One edit call and, if file checks pass, one review call |
| Integration refinement batches | At most one edit and one review call each; no separate analysis call |

The last batch may contain fewer than V tasks. Each sampled task can incur at most one additional execution for infrastructure failures per check. Empty findings and rejected edits reduce the gate and review counts. Final test, native model/tool turns, backend retries, and environment setup are additional. `edit_budget` only truncates prioritized findings; increasing it does not create multiple editing attempts per batch.

## Evolution data

The default uses the configured dataset's train split and does not require `metadata.evolution_source`. Tasks with different IDs may share policy text or environment directories. Benchmark loaders retain their own data checks; the algorithm itself enforces train-ID uniqueness and separation from dev/test IDs.

TerminalBench and SWEBench optionally accept `benchmark.evolution_data_path` and `evolution_limit`. These replace train with an external task collection while preserving the configured downstream dev/test splits. TerminalBench expects native Harbor tasks; SWEBench expects SWE records with its required task image, baseline commit, and scoring fields, not a Harbor directory. Both reuse native loading, execution, and grading.

Explicit external mode adds overlap checks for IDs, task text, and checksums; SWEBench also rejects shared task images. `evolution_limit` limits the external pool independently of the downstream `limit`. The examples use absolute dataset paths; when using relative paths, follow [Configuration & CLI](./guide/configuration.md) and the selected benchmark's path rules. No external source is needed for the local example above.

## Inspect an experiment

`contrast` records keep individual repeated evaluations. `contrast_groups` records task group labels, and `contrast_error` records a batch-level protocol failure. `review` records `parent_id`, `candidate_id`, `self_calls_to_verify`, the verdict and its reason. `execution_gate` stores sampled trajectories. `gate` records the task IDs and per-task results or batch exception for each attempt, plus the final outcome of `passed`, `failed`, or `inconclusive`.

Final `promote` records the selected candidate and a `modules` mapping from each module name to its final branch Snapshot ID. The selected integrated Snapshot may differ from every independent branch. Temporary reference directories are excluded from candidate resources.

## Source and adaptation

The [implementation](../flashrsi/algorithms/modular_rsi/__init__.py) pins [IQuestLab/ModularRSI](https://github.com/IQuestLab/ModularRSI/tree/b5c72c36b0d08ff93f00ee202a8fbdebe849dfb9) commit `b5c72c36b0d08ff93f00ee202a8fbdebe849dfb9`, referencing `src/harbor/agents/terminus_2_modular/self_evo/`. The local code and prompts are independently written around FlashRSI interfaces.

- Native harness files replace upstream's discoverable function library and task-aware runtime Function Composer. There is no function-level permission system, discovery-contract enforcement, or full self-attribute audit.
- Extension mode evolves prompt, skill, hook, and optionally MCP tool registration resources while Claude Code manages its native execution loop.
- Branches run sequentially. Integration uses Worker file editing and review, including shared-file conflict resolution and possible removal of redundant functions; there is no separate Function Merge stage.
- The default permits same-source train/dev/test partitions instead of requiring upstream's independent evolution pool. Optional external data can be configured explicitly.
- Python checks compile changed source without importing it into the host. Diff review is a model judgment, not an independent anti-cheat proof. Execution and final selection follow the local gates above rather than dev-score optimization.
