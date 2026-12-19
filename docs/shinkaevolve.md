# ShinkaEvolve

**English** · [简体中文](./shinkaevolve.zh-CN.md) · [Algorithm overview](./integrations/algorithms.md) · [SearchQA configuration](../examples/quickstarts/shinkaevolve.yaml)

ShinkaEvolve searches several populations of harness versions called islands. The algorithm samples an island, a parent and an edit operator. The Worker applies the requested edit to the parent. Before spending train evaluations, the algorithm checks for exact duplicates across all islands and screens for similar work within the selected island. Islands periodically exchange members.

**Evaluation, archive admission and final selection are separate decisions.** Every evaluated version stays eligible for the final choice. The archive limits which members normally supply parents and examples for the next edit. After search, the version with the highest saved mean train score wins. The earliest version wins ties.

## Requirements

- Train must be nonempty with unique `task_id` values. Each per-task primary metric must lie in `[0, 1]`. Search uses neither dev nor test. The runner scores the selected Snapshot on one full test batch after selection. Train scores reflect search on those same tasks.
- Set `algorithm.worker.type: agent` and select a [harness](./integrations/harnesses.md) that can edit files. The Worker sees and can edit all components the Target declares. A Target must expose its runtime as a component to allow changes to that code.
- The [SearchQA template](../examples/quickstarts/shinkaevolve.yaml) uses MiniAgent for both roles. Follow the [installation guide](./guide/installation.md), use Linux or WSL for the Worker's shell and provide Docker CLI with a reachable Linux daemon.

## Check the SearchQA example

Work from the source repository root. Inspect the plan and create a private copy beside the template.

```bash
python scripts/run_experiment.py --config examples/quickstarts/shinkaevolve.yaml --plan
cp examples/quickstarts/shinkaevolve.yaml examples/quickstarts/shinkaevolve.local.yaml
```

The launcher checks the Worker type and reports prerequisites. `--plan` returns before model settings and host readiness are validated. Set `model_name`, `api_key` and `base_url` independently under `agent.llm` and `algorithm.worker.llm` in the private copy. **SearchQA requires an explicit `agent.llm.base_url` reachable from the Target container.** Keep `algorithm.worker.name: miniagent` for this example.

The [launcher](./experiment-launcher.zh-CN.md) accepts `FLASHRSI_AGENT_*` and `FLASHRSI_WORKER_*` overrides. The direct CLI reads YAML and [command-line overrides](./guide/configuration.md) such as dotted options and `--set`. Supply its role settings separately.

Use the bundled 12 local questions to check initialization without downloading SearchQA. The following command requests a 6/3/3 split.

```bash
flashrsi run --config examples/quickstarts/shinkaevolve.local.yaml \
  --benchmark.data_path examples/data/quickstart.jsonl \
  --benchmark.split '{train: 0.5, dev: 0.25, test: 0.25}' \
  --benchmark.limit 12 --check-only
```

`--check-only` initializes the combination without running tasks or checking remote authentication. Removing this flag starts an experiment and can incur charges. The template on its own uses the native SearchQA split and a limit of 30. Preparing that source can require a full download even when evaluating a subset.

## Search and selection

1. **Measure the seed.** Evaluate the initial Snapshot on all train tasks `eval_samples` times. For every version, compute one mean over all raw task scores across repetitions. This avoids rounding each batch before comparing versions. Parent selection, archive admission, rewards and final selection use that same score. Keep the per-task means and individual runs for inspection. Each island starts with a separate generation-zero member sharing the same Snapshot and scores. Its island identity and offspring count are independent.
2. **Maintain one bounded archive.** Seeds enter in island order under the same rule as new members. Admit while space remains. Once full, replace a lowest-scoring member only for a strictly higher score. Append new admissions so each island sees its most recent admission first. With three islands and one seat, only the first seed enters initially. All three islands can still evolve.
3. **Migrate before sampling.** Steps start at zero. Before each positive multiple of `migration_interval`, plan all moves, then move each chosen member once to a uniformly random other island. The example checks for moves before attempt four of six. A positive rate allows up to `max(1, int(island_size * migration_rate))` eligible migrants. Seeds stay home. With `island_elitism`, the best non-seed member also stays. A member retains its offspring count and archive status. Its new island sees it immediately. Past evaluation counts and summaries stay on the island that generated them.
4. **Sample a parent.** Choose an island uniformly. Use its archived members if available, otherwise its entire population. Membership follows the individual member record. A seat held by another island's seed cannot qualify this island's seed.
5. **Collect inspirations.** Exclude the parent and duplicates. When archive slots are requested, consider the global best if it belongs to this island, then up to `int(num_archive_inspirations * elite_selection_ratio)` local archive leaders. Fill remaining slots randomly from the local archive. Add the best `num_top_k_inspirations` remaining local archive members. Show them from lowest to highest score.
6. **Edit and screen.** The Worker gets the parent checkout, train trajectories, inspirations, local archive, latest local summary and component rules. It edits once and reports its design. For `cross`, choose a donor uniformly from the inspirations. The prompt asks the Worker to treat the temporary donor checkout as read-only. Filesystem permissions do not enforce this request. The checkout is removed before creating the candidate Snapshot. Apply the duplicate and novelty checks below.
7. **Measure surviving candidates.** Repeat the same train evaluation as for the seed. Append each scored candidate to its island and the complete history, increment the parent's offspring count, then decide archive admission. Each candidate is one generation beyond its parent.
8. **Update the island summary.** With `scratchpad_every = T > 0`, the Worker writes a meta-scratchpad at each positive multiple of T completed local candidates. All repetitions must finish. Ties, regressions and candidates outside the archive count. Seeds, declined edits, incomplete evaluations and arrivals through migration do not. Summarize the island's archive or, if empty, its T most recent completed candidates. The next edit on that island reads the new summary.
9. **Select once.** Compare the saved scores of the seed and every evaluated candidate, including evicted members. Promote the earliest maximum without re-evaluating it.

## Parent and operator selection

The default `weighted` policy uses the [pinned implementation's median and median absolute deviation (MAD)](https://github.com/SakanaAI/ShinkaEvolve/blob/ac57460c52b1a8311c818b87c7ab41d9e5b62d31/shinka/database/parents.py#L359-L381). Section 3.1 of the paper centers the scores at the median. The code also divides the difference by a robust scale.

```text
m = median(scores in the parent pool)
scale = max(median(abs(score - m)), 1e-6)
weight = sigmoid(parent_selection_lambda * (score - m) / scale) / (1 + offspring)
```

`power_law` samples by `rank ** (-exploitation_alpha)` with rank 1 for the best. `uniform` gives each member the same probability. `best` takes the first highest-scoring member in pool order.

By default the algorithm selects a focused edit (`diff`), a rewrite (`full`) or a recombination (`cross`) with probabilities **0.6, 0.3 and 0.1**. Without a donor, only `diff` and `full` are available, with probabilities 2/3 and 1/3.

`operator_sampling: bandit` enables an optional UCB1 policy over edit operators. It tries unseen available operators uniformly first. Each completed attempt counts once. Declines and novelty rejections earn zero. A measured edit earns `exp(max(score - max(parent_score, seed_score), 0)) - 1`.

```text
normalized_mean = mean_reward / largest_observed_reward   (use the mean if all rewards are zero)
ucb = normalized_mean + bandit_c * sqrt(2 * ln(max(total_pulls, 2)) / operator_pulls)
```

The policy picks uniformly among UCB winners, with probability `bandit_epsilon` reserved for other available operators. If all scores tie, selection is uniform.

## Novelty gate

**Exact file checks come first.** Reject unchanged or illegal edits and exact matches to any evaluated version across all islands before calling the judge or evaluating the candidate. Snapshot comparisons include paths, file bytes, component assignments and executable flags.

For the [lexical check](../flashrsi/algorithms/shinkaevolve/_novelty.py), take the sorted union of paths where the candidate differs from at least one current island member. This includes files inherited from either side of a crossover. A long shared skill and a short rewritten prompt each contribute one path when both vary across the island.

- For each text path, the corpus consists of the candidate and the island's text files at that path with matching component and executable flag. Lowercase the text, then tokenize Unicode words, individual Han characters, operators and punctuation. Use token counts and adjacent token-pair counts, multiply by `ln((1 + document_count) / (1 + document_frequency)) + 1`, then compute cosine similarity between normalized vectors.
- Identical file states, including two absent files, score 1. A difference in presence, component or executable flag scores 0, as do distinct binary contents. For text, two empty token streams score 1 and one empty stream scores 0.
- Average path scores with equal weight for each member. Take the highest mean as `max_similarity`. Break ties by island order. An exact match with no changed paths has already been rejected.

Only `max_similarity > novelty_threshold` triggers the high-similarity rule. A tie passes this gate. At threshold 1 the exact duplicate check still applies. By default a high-similarity proposal is rejected. With `novelty_judge: true`, the Worker may override this decision.

The judge sees a difference between the nearest member and the candidate with surrounding context. Both sides, path names, labels and truncation markers share `max_evidence_chars`. Fixed instructions are separate. If the budget cannot show a useful difference, the algorithm records a rejection without asking. The judge skips binary files (invalid UTF-8 or NUL bytes) and excludes paths containing known runtime secrets in their names or contents.

The judge should return only `NOVEL` or `NOT NOVEL` on one line. Use `NOT NOVEL` when uncertain. The [parser](../flashrsi/algorithms/shinkaevolve/_prompts.py) ignores case and surrounding whitespace. For compatibility it also recognizes exactly two earlier examples, `NOVEL it adds a new mechanism.` and `NOT NOVEL cosmetic rename.`, with or without the final period. Only a positive verdict admits the candidate. Other replies, including free-form explanations, are recorded as invalid and rejected without a retry or a Target evaluation. Worker execution errors propagate.

## Parameters and cost

Defaults live under `algorithm`. The [SearchQA example](../examples/quickstarts/shinkaevolve.yaml) overrides `max_steps` to 6 and `migration_interval` to 3.

| Field | Default | Meaning |
| --- | --- | --- |
| `max_steps` | `10` | Positive integer edit budget, including rejections. |
| `num_islands` | `2` | Positive integer number of populations. |
| `archive_size` | `40` | Global member capacity, a positive integer that may be less than the island count. |
| `parent_sampling` | `weighted` | `weighted`, `power_law`, `uniform` or `best`. |
| `parent_selection_lambda` | `10.0` | Positive sigmoid slope. |
| `exploitation_alpha` | `1.0` | Nonnegative rank exponent. Zero gives uniform sampling. |
| `operator_sampling` | `fixed` | Fixed probabilities or optional `bandit`. |
| `num_top_k_inspirations` | `1` | Nonnegative count of additional top members. |
| `num_archive_inspirations` | `1` | Nonnegative number of inspiration slots. |
| `elite_selection_ratio` | `0.3` | Elite fraction in `[0, 1]`. |
| `migration_interval` | `10` | Attempts between migration rounds. Zero disables migration. |
| `migration_rate` | `0.1` | Migration fraction in `[0, 1]`. Zero disables moves. |
| `island_elitism` | `true` | Keep the best non-seed member on its island. |
| `novelty_threshold` | `0.95` | Nonnegative cutoff for high similarity. |
| `novelty_judge` | `false` | Ask the Worker to review high similarity when evidence fits. |
| `bandit_epsilon` | `0.2` | Exploration probability in `[0, 1]`. |
| `bandit_c` | `1.0` | Nonnegative UCB exploration coefficient. |
| `eval_samples` | `1` | Positive number of full train repetitions per version. |
| `scratchpad_every` | `0` | Completed candidates per island per summary. Zero disables summaries. |
| `seed` | `42` | Integer seed for algorithm sampling. Model sampling is independent. |
| `max_evidence_chars` | `24000` | Positive character budget shared by both sides of a judge comparison. Other serialized evidence blocks use separate limits. |

For a completed run without retries, N train tasks, C evaluated candidates and k repetitions give **`(1 + C) × N × k` Target task executions** during search. Add one test batch after selection. Count one `worker.edit` per attempt, one `worker.ask` per actual judge call and one `worker.ask` per summary. Track model requests, tool calls and cost separately.

For example, with two train tasks, three repetitions and `scratchpad_every: 2`, suppose A and B each evaluate one candidate. A then rejects an edit and evaluates one more. Four edits yield three evaluated candidates, 24 Target task executions and one summary on A after the fourth edit. With the judge disabled, that summary is the only `worker.ask`.

## Inspect an experiment

Read `trajectories/` alongside `snapshots/`. Each `decision` with `kind: evaluate` includes the parent, donor, operator, island, generation, sample count, per-task means, score and `archived` status at admission. `decline` records invalid or duplicate proposals. Inspect `max_similarity`, `nearest_id`, `judge_called`, `judge_verdict` and `evidence_chars` on evaluated proposals and `novelty_reject` records. Rejections include a `problem`. Migration records identify the source and destination. Summary records include the island and its completed candidate count (`island_evaluations`).

The single `promote` decision carries the selected Snapshot ID, archive, island memberships, per-island evaluation counts, summaries, declined designs and operator policy. Bandit statistics are `null` in fixed mode. Recompute the selection from baseline and candidate train scores, then confirm there is one test batch after promotion.

## Source and adaptation

The [FlashRSI implementation](../flashrsi/algorithms/shinkaevolve/__init__.py) follows [SakanaAI/ShinkaEvolve](https://github.com/SakanaAI/ShinkaEvolve/tree/ac57460c52b1a8311c818b87c7ab41d9e5b62d31) at `ac57460c52b1a8311c818b87c7ab41d9e5b62d31` (Apache-2.0). It uses FlashRSI Snapshots, Worker calls and Benchmark rollouts. The adaptation does not include the upstream campaign driver, resumable database or independent anti-cheat checks.

- [Table 2 in Appendix B.2 of the ICLR 2026 paper](https://proceedings.iclr.cc/paper_files/paper/2026/file/7886b9bafe76c52fd568db10ff9772df-Paper-Conference.pdf#page=18) lists Gemini 2.5 Pro, Claude Sonnet 4 and o4-mini as proposal models for AIME, with dynamic model selection disabled. The 0.6/0.3/0.1 probabilities refer to **edit types**. FlashRSI uses one Worker. Its optional bandit selects edit operators. The paper's general bandit selects LLMs.
- The [upstream novelty check](https://github.com/SakanaAI/ShinkaEvolve/blob/ac57460c52b1a8311c818b87c7ab41d9e5b62d31/shinka/core/novelty_judge.py#L110-L141) uses program embeddings. The local TF-IDF cosine measures lexical overlap. Semantic novelty remains uncertain. Each rejection spends one edit attempt with no automatic resampling inside that attempt.
- The paper updates its meta-scratchpad every T generations. FlashRSI counts completed candidates per island. The AIME study evaluated each version three times on AIME 2024 and assessed generalization on other years. FlashRSI uses the configured train split for search and selection, then the configured test split for evaluation.

The example illustrates the integration. Real model cost, performance gains and a complete SearchQA run require separate evidence.
