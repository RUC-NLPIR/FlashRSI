# ShinkaEvolve

**English** · [简体中文](./shinkaevolve.zh-CN.md)

[Algorithm overview](./integrations/algorithms.md) · [Example configuration](../examples/quickstarts/shinkaevolve.yaml)

ShinkaEvolve evolves harness versions in island subpopulations. A bandit chooses
which edit operator the Worker applies, a lexical novelty gate rejects
near-duplicate proposals before any evaluation is spent on them, and islands
periodically exchange members. Every evaluated candidate joins its island and a
bounded archive; the final choice is the best saved train score over every
evaluated version, including the initial one. Dev is never used.

## Requirements

Train must be non-empty with unique `task_id` values. Every per-task primary
metric returned by an evaluation must lie in `[0, 1]`; the algorithm checks this
as results arrive. Dev is not required. Train is used for search evidence and
final selection, so its score is not independent generalization evidence. The
runner grades test once on the selected Snapshot after the search ends.

The Worker must be a file-editing Agent (`algorithm.worker.type: agent`), with
its own model and connection. `evolve_scope = {"*"}` allows editing every
component the Target declares. Editing runtime code requires the Target to
expose it; closed harness internals are never opened. See
[Harness integrations](./integrations/harnesses.md).

## Run a small example

Prepare the environment as in the [installation guide](./guide/installation.md),
configure Target and Worker connections in
[examples/quickstart.yaml](../examples/quickstart.yaml), then from the repository
root run:

```bash
flashrsi run --config examples/quickstart.yaml \
  --algorithm shinkaevolve \
  --algorithm.worker.type agent \
  --algorithm.worker.name miniagent \
  --algorithm.worker.max_turns 30 \
  --algorithm.max_steps 1 \
  --algorithm.num_islands 1 \
  --algorithm.migration_interval 0 \
  --algorithm.eval_samples 1
```

This requests one edit attempt on a single island without migration. Adding
`--check-only` checks initialization without calling models or verifying remote
credentials. The dedicated [ShinkaEvolve configuration](../examples/quickstarts/shinkaevolve.yaml)
enables two islands and periodic migration. Migration requires
`max_steps > migration_interval`, i.e. a positive multiple of the interval must
fall within the run. See [Configuration & CLI](./guide/configuration.md) for
overrides.

## Search and selection

1. Evaluate the initial version on the full train split `eval_samples` times;
   save the mean total score and per-task means. Every island is seeded with
   this same initial program (generation 0). The seed is always a possible
   parent and the fallback final choice.
2. At the start of an attempt whose index is a positive multiple of
   `migration_interval`, islands exchange members. Each island of size above 1
   plans `max(1, int(size * migration_rate))` migrants, capped by the eligible
   count. Generation-0 seeds never migrate; with `island_elitism` the island's
   best evaluated member stays home. All moves are planned before any member
   moves, a member moves at most once per round, and each destination is a
   uniformly random other island. `migration_interval: 0` disables migration.
3. Sample one island uniformly, then one parent from it under
   `parent_sampling`:
   - `weighted` (default): with median fitness `m` and scale
     `max(median(|F - m|), 1e-6)`, weight
     `sigmoid(lambda * (F - m) / scale) / (1 + offspring_count)`. Fitness is
     rewarded, overused parents are penalized.
   - `power_law`: rank members best-first (ties keep the earlier member) and
     sample proportionally to `rank ** (-exploitation_alpha)`; `0` is uniform.
   - `uniform`: every member equally likely.
   - `best`: the highest score; ties keep the earlier member.
4. The bandit selects an edit operator among `diff`, `full` and `cross`.
   `cross` is available only when the parent has inspirations: the top
   `num_top_k_inspirations` members plus `num_archive_inspirations` random
   members of the same island, excluding the parent, without repeats. The
   first inspiration is the crossover donor.
5. The Worker receives the parent checkout, its trajectories, the inspiration
   rows, the archive, the meta-scratchpad and the component rules. For `cross`,
   a temporary read-only donor checkout is placed inside the working directory
   and removed before commit. The reply's `<DESIGN>` account is saved.
6. Clean runtime artifacts and commit. Unchanged edits, illegal resource
   changes, and file states duplicate of any evaluated version are declined
   without evaluation. Every attempt, including declined ones, consumes one
   `max_steps` budget and credits the chosen bandit arm once.
7. Screen the proposal for novelty against its island (next section). Rejected
   proposals are not evaluated; they still consume the attempt and credit the
   bandit with reward zero.
8. Evaluate accepted proposals on the full train split `eval_samples` times.
   The candidate joins its island (generation = parent + 1) and the archive.
   The parent's offspring count grows by one. The bandit reward is
   `exp(max(score - max(parent_score, seed_score), 0)) - 1`, so regressions
   earn zero rather than negative credit.
9. If `scratchpad_every` is positive, every that many evaluated steps the
   Worker summarizes the archive into a meta-scratchpad that later edit
   prompts read verbatim. `0` disables it.
10. Select the highest saved train score over every evaluated member,
    including the seed; exact ties keep the earlier member. Old scores are
    never refreshed. The Target's active version switches only at this single
    final promotion.

## Bandit selection

The bandit is UCB1 over the edit operators. Unseen arms are tried first
(uniformly). Once every available arm has been tried, each arm scores

```text
normalized_mean = mean_reward / max_reward_seen   (raw mean when none seen)
score = normalized_mean + bandit_c * sqrt(2 * ln(max(t, 2)) / n_arm)
```

where `t` is the total number of pulls. Selection is epsilon-greedy over these
scores: with probability `bandit_epsilon` a non-winning arm is chosen uniformly,
otherwise a highest-scoring arm is chosen uniformly. Rewards are normalized by
the largest reward observed, so the scale adapts to the benchmark.

## Novelty gate

FlashRSI ships no embedding model, so novelty is lexical. The proposal's text
is the content of the files it changed relative to its parent; each island
member contributes its content at those same paths. Similarity is
self-normalized BM25Plus (with `delta = 0`, whose idf is always positive):

```text
sim(member) = BM25Plus(query = proposal tokens, doc = member tokens)
              / BM25Plus(query = proposal tokens, doc = proposal tokens)
max_sim = max over island members, clamped to [0, 1]
```

Identical token streams score exactly `1.0`; disjoint tokens score `0`. The
proposal is rejected when `max_sim > novelty_threshold`, so a tie at the
threshold is accepted. With `novelty_judge: true`, a high-similarity proposal
is additionally shown to the Worker (`worker.ask`) against the most similar
member; a reply starting with `NOVEL` overrides the rejection. Rejection
happens before any benchmark evaluation. Unlike upstream's within-step retry
loop, each rejected proposal consumes one attempt; rejection sampling is
realized across attempts.

## Parameters and cost

Implementation defaults live under `algorithm`.

| Field | Default | Meaning |
| --- | --- | --- |
| `max_steps` | `10` | Edit attempts; integer, at least 1. Declined and novelty-rejected proposals count. |
| `num_islands` | `2` | Island subpopulations; integer, at least 1. All seeded with the initial version. |
| `archive_size` | `40` | Bounded archive capacity; integer, at least 1. A full archive yields its worst seat only to a strictly better member. |
| `parent_sampling` | `weighted` | One of `weighted`, `power_law`, `uniform`, `best`. |
| `parent_selection_lambda` | `10.0` | Weighted-sampling sigmoid sharpness; number, greater than 0. |
| `exploitation_alpha` | `1.0` | Power-law rank exponent; number, at least 0. `0` is uniform. |
| `num_top_k_inspirations` | `1` | Best island members shown as inspirations; integer, at least 0. |
| `num_archive_inspirations` | `1` | Random island members shown as inspirations; integer, at least 0. |
| `migration_interval` | `10` | Migrate every this many attempts; integer, at least 0. `0` disables migration. |
| `migration_rate` | `0.1` | Fraction of an island planned as migrants; number in `[0, 1]`. |
| `island_elitism` | `true` | Protect each island's best evaluated member from migration. |
| `novelty_threshold` | `0.95` | Reject when lexical similarity exceeds this; number, at least 0. Values at or above 1 accept every tie. |
| `novelty_judge` | `false` | Let the Worker override high-similarity rejections. |
| `bandit_epsilon` | `0.2` | Epsilon-greedy exploration probability; number in `[0, 1]`. |
| `bandit_c` | `1.0` | UCB1 confidence coefficient; number, at least 0. |
| `eval_samples` | `1` | Repeated evaluations per version (avg@k); integer, at least 1. |
| `scratchpad_every` | `0` | Summarize the archive every this many evaluated steps; integer, at least 0. `0` disables. |
| `seed` | `42` | Integer seed for island, parent, inspiration, migration and bandit sampling; does not control model sampling. |
| `max_evidence_chars` | `24000` | Character budget per serialized evidence block; integer, at least 1. |

With N train tasks and k = `eval_samples`:

| Stage | Target task executions |
| --- | --- |
| Initial version | `N * k` |
| Each evaluated candidate | `N * k` |
| Declined / novelty-rejected proposal | `0` |

Each attempt calls `worker.edit` once. With `novelty_judge`, each
high-similarity proposal adds one `worker.ask`. With `scratchpad_every`, every
that many evaluated steps adds one `worker.ask`. These counts exclude the final
test, native model/tool turns and backend retries; they count task executions,
not API requests. Worker failures and evaluation errors propagate; there is no
algorithm-level repair loop.

## Inspect an experiment

`kind: evaluate` records every evaluated candidate with `per_task`, `score`,
`samples`, `island`, `generation`, `operator`, `parent_id`, `donor_id` and
`max_similarity`. `kind: decline` records unevaluated illegal or duplicate
edits; `kind: novelty_reject` records proposals the gate refused, with their
`max_similarity`. `migration` records list each move's source and destination
island. `scratchpad` records save each summary.

The single final `promote` record saves the selected Snapshot id, the archive,
the island memberships, the bandit's per-arm pulls and mean rewards, the
scratchpads and the declined designs. Archive scores are saved measurements;
they are never re-measured at selection time.

## Source and adaptation

The [implementation](../flashrsi/algorithms/shinkaevolve/__init__.py) pins
[SakanaAI/ShinkaEvolve](https://github.com/SakanaAI/ShinkaEvolve/tree/ac57460c52b1a8311c818b87c7ab41d9e5b62d31)
at revision `ac57460c52b1a8311c818b87c7ab41d9e5b62d31` (Apache-2.0), primarily
`database/parents.py`, `database/islands.py`, `database/inspirations.py`,
`core/novelty_judge.py` and `llm/prioritization.py`. Paper:
[arXiv 2509.19349](https://arxiv.org/abs/2509.19349). This is a mechanism port,
not a reproduction of the upstream experiment pipeline.

- FlashRSI Snapshot/Worker/Benchmark interfaces replace the SQLite program
  database, embedding service and campaign driver; there is no cross-process
  resume.
- One Worker model runs per experiment, so the bandit selects edit operators
  (`diff`/`full`/`cross`) instead of an ensemble of LLM samplers. The upstream
  fixed patch-type probabilities (0.6/0.3/0.1) are replaced by bandit choice;
  `cross` is filtered out when no donor inspiration exists.
- Novelty is self-normalized BM25Plus lexical similarity over the edited files,
  not embedding cosine over the whole program. Whole-directory comparison
  would be dominated by fixed harness scaffolding. Lexical similarity is not
  semantic similarity; the optional LLM judge is the only semantic check, and
  it is a prompt constraint, not an independent verifier.
- Rejection sampling happens across attempts (each rejection consumes a step
  and credits the bandit zero reward), not as upstream's bounded within-step
  retry loop.
- The bandit keeps the paper's asymmetric exponential reward and adaptive
  normalization in linear space. Post-paper upstream additions — cost-aware
  selection, reliability weighting, decay, log-space accumulation and failure
  memory — are omitted.
- Inspirations are top-K plus random island members; the upstream elite-ratio
  and global-fallback selection are simplified away.
- `migration_rate` defaults to the paper's 0.1 rather than the reference
  code's 0.0. Migration moves members (as upstream) and protects generation-0
  seeds and, with elitism, each island's best evaluated member.
- The meta-scratchpad is optional and off by default; upstream refreshes it
  every T generations.
- No teacher model, independent anti-cheat verifier, held-out admission gate
  or cluster scheduling. Final selection uses saved train scores only; the
  runner's single test evaluation after promotion is the held-out measurement.