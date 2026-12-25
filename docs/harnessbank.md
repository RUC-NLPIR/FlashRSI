# HarnessBank

[中文](harnessbank.zh-CN.md) · [SearchQA configuration](../examples/quickstarts/harnessbank.yaml) · [Implementation](../flashrsi/algorithms/harnessbank/__init__.py)

HarnessBank searches **only MiniAgent’s system instruction**. In this adaptation of [Gated Semantic MAP-Elites, v1, Algorithm 1](https://arxiv.org/html/2607.13683v1), **where** is fixed to the prompt component. Only **why**, the diagnosed failure category, varies across cells. The Worker can combine different versions of the same instruction. The Target model stays frozen.

## Run a small experiment

Follow [installation](guide/installation.md), start Docker with a Linux daemon and copy the YAML alongside the original. Set the model, endpoint and API key separately for the MiniAgent Target and text Worker. SearchQA requires a Target endpoint reachable from the container. Use disjoint benchmark splits with at least two distinct train questions. Check initialization before spending inference budget.

```bash
flashrsi run --config examples/quickstarts/harnessbank.local.yaml --check-only
flashrsi run --config examples/quickstarts/harnessbank.local.yaml
```

Keep `instructions_only: true`. Skill names must resolve inside the exported skill directory. The native loader and evidence renderer check shadowing on the actual checkout volume. Prefer exact spelling for portability across filesystems. The adapter has no trusted per-attempt signal for tool or runtime edits, so these proposals are rejected before candidate execution. Use a trusted seed harness and isolated Target. The Worker proposes text only.

## Search and evidence

1. Score the original Snapshot on all train tasks for K attempts (`confirm_samples`, default 3). Fix the task order, per-task averages and anchor set once. Prefer scores closest to 0.5, breaking ties in train order. The one-pass screen on up to `screen_size` anchors rejects scores below their baseline mean minus 1.5 times the estimated standard error. For m anchors the estimate is `sqrt(sum(max(0, p*(1-p)))) / m`. This Bernoulli heuristic targets pass rates. For other metrics, including signed scores, use caution interpreting the screen.
2. Each round starts from the same champion for all its proposals. The Worker diagnoses low-scoring train traces, bounded by `max_evidence_chars`, then receives the diagnosed file and proposes its replacement. The allowed causes are planning, retrieval, tool_use, verification and format. The actual changed file binds the component. Invalid diagnoses, unexpected diffs and repeated trees consume a slot. Worker claims never supply scores.
3. The first slot can combine the champion instruction with another cell’s version of that instruction. Sort eligible donors by descending score with stable ties. Start with the highest. Index each round's updated list by the number of previous combination attempts modulo its length, including rejected attempts. Changing membership can repeat or skip donors. The child competes in the donor cell. Combination does not guarantee preservation of both behaviors.
4. Discard screen scores. Run K fresh full train passes including anchors. Require one matching RunConfig per finished row. Use the same instruction rendering for duplicate detection and trace matching. MiniAgent normalizes CRLF and CR to LF and strips trailing whitespace before appending configured flat skills and the directory catalog. Without skill blocks it retains trailing whitespace. Require exactly one complete matching system message, including the native workspace suffix when present. The first baseline pass fixes workspace mode per task. ResourceActivated events are unsupported and invalidate confirmation evidence.
5. Record the version score over all tasks and attempts, the active task IDs per attempt and coverage separately. Require 100% coverage on both sides before computing gain. An incomplete baseline aborts. A missing or conflicting instruction trace rejects the candidate even if all its gains came from other rows. This verifies the recorded instruction under the trusted adapter and grader contract. It cannot prove causal use or detect a dishonest backend.
6. For each task subtract the reference K-attempt mean from the candidate mean. Require positive mean gain at least the cutoff times the sample standard error across tasks. Constant positive differences pass. Ties retain the earlier version. Admission requires beating the seed and the cell incumbent. Champion selection also requires beating the current champion. Other specialists remain available as donors. The runner alone evaluates test once. Search never reads dev or test.

### Multiple comparisons

Before observing scores, fix M to `max_steps * candidates`. The cutoff is the larger of 1.96 and the standard normal quantile at `1 - 0.025 / M` (about 2.498 for four slots). This Bonferroni adjustment across candidate slots adds no rollouts. Rejected slots do not reduce M. The tail allocation targets false promotion against the seed under valid one-sided normal tests. It does not separately correct all adaptive cell and champion comparisons. Small task sets, correlated differences, reuse of training feedback and an estimated standard error can invalidate calibration. Treat gains as exploratory. In one synthetic zero-effect simulation with 12 tasks, K=2 and four proposals, 142 of 3,000 searches still changed the seed. This rate is specific to that simulation.

### Interpreting offline checks

In a scripted ten-seed comparison, both diagnosis cells and cells assigned by proposal position selected the same combined instruction (AB) every time. Each run used 132 training task executions, seven Worker calls and one combination opportunity. Both averaged 0.598371 on synthetic held-out tasks. This control shows no extra benefit from semantic labels in that setting. Token counts were not matched.

In a separate weak-signal simulation, adjusting the cutoff reduced selection of the useful combination from 2,349 to 1,304 of 3,000 searches. These observations establish neither performance on real models nor an error-rate guarantee.

## Cost and recovery

For N train tasks, reserve KN Target task executions for baseline and up to `min(screen_size, N) + KN` per candidate before retries. `max_rollouts` caps training dispatches including retries. Only failed rows are retried, up to `retries` (0–2). An incomplete baseline aborts search. An incomplete candidate cannot enter the bank. Exceptions propagate. A crash can leave an unfinished batch reserved, so reservations bound dispatches and do not measure tokens or provider bills. Worker calls are bounded by twice `max_steps * candidates`. Held-out evaluation has its own cost. Search stops after the round cap, `patience` consecutive rounds without admission, or insufficient remaining budget.

Inspect reservation, measurement, anchor and decision records in [run outputs](running-experiments.md). The ordered train IDs index score and difference vectors. Parent, donor, incumbent and champion IDs refer to immutable Snapshots. Changes to MiniAgent runtime files change the seed Snapshot root, even when the rendered instruction stays identical. Keep the original seed source tree and configure `agent.source_dir` to point to that version when loading a saved Snapshot. Different roots are rejected. There is no automatic migration. For search replay, start a fresh run with the same seed tree, split order, configuration and recorded role responses. There is no in-place retry or cross-process search resume. Real model responses may vary.

## Scope of the adaptation

V1 separates navigation from credited gains. Here the paired gate also protects cell and champion changes. The reference scores are cached, pairing is by task rather than provider random seed, and repeated comparisons can still admit noise. The small fixed taxonomy, deterministic anchor order, one-file proposals, Snapshot history, activation messages and rejection of unresolved errors replace open diagnoses, stochastic probes, Git branches, environment toggles, infrastructure repair and fallback zeros. There is no external preflight or retention estimator. [V2](https://arxiv.org/html/2607.13683v2) introduces Gated Harness Screening with significance and parent-gain checks on the subset before full evaluation. This port follows v1's full-set verification order.

Run `python -m pytest tests/test_harnessbank.py` for scripted offline checks, including runner-level SearchQA with a simulated container. These checks establish state transitions and data boundaries. They provide no model benchmark result.
