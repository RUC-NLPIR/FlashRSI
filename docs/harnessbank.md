# HarnessBank

[中文](harnessbank.zh-CN.md) · [SearchQA configuration](../examples/quickstarts/harnessbank.yaml) · [Implementation](../flashrsi/algorithms/harnessbank/__init__.py)

This is an independent adaptation of [Gated Semantic MAP-Elites, v1, Algorithm 1](https://arxiv.org/html/2607.13683v1). The Target model stays frozen. Two repairs can tie on average while solving different failures. A separate elite for each combination of **where** the edit lands and **why** it was proposed lets both repairs participate in a later edit.

## Run a small experiment

Follow [installation](guide/installation.md), start Docker with a Linux daemon and copy the YAML alongside the original. Set the model, endpoint and API key separately for the MiniAgent Target and text Worker. SearchQA requires a Target endpoint reachable from the container. Use disjoint benchmark splits with at least two distinct train questions. Check initialization before spending inference budget.

```bash
flashrsi run --config examples/quickstarts/harnessbank.local.yaml --check-only
flashrsi run --config examples/quickstarts/harnessbank.local.yaml
```

The example restricts edits to the declared instruction file (`instructions_only: true`). Otherwise, HarnessBank uses the intersection of the Target's declared components with `prompt`, `tool` and `code`. The Worker can replace one existing UTF-8 file per proposal. Snapshot checkout and commit enforce scope. Hidden files stay in the executable tree. Run generated code only in an appropriately isolated Target.

## Search and evidence

1. Score the original Snapshot on all train tasks for K attempts (`confirm_samples`, default 3). Fix the task order, per-task averages and anchor set once. Prefer scores closest to 0.5, breaking ties in train order. The one-pass screen on up to `screen_size` anchors rejects scores below their baseline mean minus 1.5 times the estimated standard error. For m anchors the estimate is `sqrt(sum(max(0, p*(1-p)))) / m`. This Bernoulli heuristic targets pass rates. For other metrics, including signed scores, use caution interpreting the screen.
2. Each round starts from the same champion for all its proposals. The Worker diagnoses low-scoring train traces, bounded by `max_evidence_chars`, then receives the diagnosed file and proposes its replacement. The allowed causes are planning, retrieval, tool_use, verification and format. The actual changed file binds the component. Invalid diagnoses, unexpected diffs and repeated trees consume a slot. Worker claims never supply scores.
3. When a different cell has a distinct donor file, the first slot asks the Worker to combine it with the champion's version of that file. Donors rotate in descending score order with stable ties. The child competes in the donor's cell. Every child passes the same checks.
4. Discard screen measurements. Run K fresh full train passes, including the anchors. Only finished trajectories pinned by a matching `RunConfig.snapshot_id` count. At least one confirmation trace must show activation. For instructions, the system message must match the edited text, allowing a trailing skill catalog. Other edits require a Target message with `type: ResourceActivated`, `path` and `snapshot_id`. This is an adapter contract for instrumented Targets. Uninstrumented tools and code cannot earn admission. A trace is evidence of use, not an independent anti-cheating verifier.
5. For each task subtract the reference K-attempt mean from the candidate mean. Require positive mean gain at least 1.96 times the sample standard error across tasks. Constant positive differences pass. Ties retain the earlier version. Admission requires beating both the seed and the cell incumbent. Replacing the champion also requires passing against that champion. A specialist may remain available even when this last comparison fails. Only the final champion is promoted. The runner alone evaluates test once. Search never reads dev or test.

## Cost and recovery

For N train tasks, reserve KN Target task executions for baseline and up to `min(screen_size, N) + KN` per candidate before retries. `max_rollouts` caps training dispatches including retries. Only failed rows are retried, up to `retries` (0–2). An incomplete baseline aborts search. An incomplete candidate cannot enter the bank. Exceptions propagate. A crash can leave an unfinished batch reserved, so reservations bound dispatches and do not measure tokens or provider bills. Worker calls are bounded by twice `max_steps * candidates`. Held-out evaluation has its own cost. Search stops after the round cap, `patience` consecutive rounds without admission, or insufficient remaining budget.

Inspect reservation, measurement, anchor and decision records in [run outputs](running-experiments.md). The ordered train IDs index score and difference vectors. Parent, donor, incumbent and champion IDs refer to immutable Snapshots. Reload a saved Snapshot for evaluation. For search replay, start a fresh run with the same seed tree, split order, configuration and recorded role responses. There is no in-place retry or cross-process search resume. Real model responses may vary.

## Scope of the adaptation

V1 separates navigation from credited gains. Here the paired gate also protects cell and champion changes. The reference scores are cached, pairing is by task rather than provider random seed, and repeated comparisons can still admit noise. The small fixed taxonomy, deterministic anchor order, one-file proposals, Snapshot history, activation messages and rejection of unresolved errors replace open diagnoses, stochastic probes, Git branches, environment toggles, infrastructure repair and fallback zeros. There is no external preflight or retention estimator. [V2](https://arxiv.org/html/2607.13683v2) introduces Gated Harness Screening with significance and parent-gain checks on the subset before full evaluation. This port follows v1's full-set verification order.

Run `python -m pytest tests/test_harnessbank.py` for scripted offline checks, including runner-level SearchQA with a simulated container. These checks establish state transitions and data boundaries. They provide no model benchmark result.
