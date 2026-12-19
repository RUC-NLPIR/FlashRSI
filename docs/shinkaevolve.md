# ShinkaEvolve

**English** · [简体中文](./shinkaevolve.zh-CN.md)

[Algorithm overview](./integrations/algorithms.md) · [Example configuration](../examples/quickstarts/shinkaevolve.yaml)

ShinkaEvolve evolves harness versions in island subpopulations. Edit operators
follow the paper's fixed AIME probabilities by default (`operator_sampling:
bandit` opts into a UCB1 operator bandit), a cosine novelty gate rejects
near-duplicate proposals before any evaluation is spent on them, and islands
periodically exchange members. Every evaluated candidate joins its island and a
bounded archive; parents and inspirations are drawn from the island's archived
members. The final choice is the best saved train score over every evaluated
version, including the initial one. Dev is never used.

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
   its own copy of this initial program (generation 0), as upstream copies the
   seed into each island; each copy carries its island's metadata and enters
   the archive. The seed is the fallback final choice.
2. At the start of an attempt whose index is a positive multiple of
   `migration_interval`, islands exchange members. Each island of size above 1
   plans `max(1, int(size * migration_rate))` migrants, capped by the eligible
   count. Generation-0 seeds never migrate; with `island_elitism` the island's
   best evaluated member stays home. All moves are planned before any member
   moves, a member moves at most once per round, and each destination is a
   uniformly random other island. `migration_interval: 0` disables migration.
3. Sample one island uniformly, then one parent from it under
   `parent_sampling`. As upstream, the sampling pool is the island's members
   that sit in the archive; an island with no archived member falls back to
   its whole population. An evicted member stops being a possible parent.
   - `weighted` (default): with median fitness `m` and scale
     `max(median(|F - m|), 1e-6)`, weight
     `sigmoid(lambda * (F - m) / scale) / (1 + offspring_count)`. Fitness is
     rewarded, overused parents are penalized.
   - `power_law`: rank members best-first (ties keep the earlier member) and
     sample proportionally to `rank ** (-exploitation_alpha)`; `0` is uniform.
   - `uniform`: every member equally likely.
   - `best`: the highest score; ties keep the earlier member.
4. Choose an edit operator among `diff`, `full` and `cross`. By default
   (`operator_sampling: fixed`) the paper's Appendix B.2 (AIME) probabilities
   apply: 0.6/0.3/0.1, renormalized over the available operators.
   `operator_sampling: bandit` opts into the UCB1 operator bandit (next
   section). `cross` is available only when the parent has inspirations.
   Inspirations are island-local, as upstream with island separation: the
   global best member when it sits on the parent's island, then
   `int(num_archive_inspirations * elite_selection_ratio)` elites of the
   island's archive, then random island-archive members up to
   `num_archive_inspirations`, plus the top `num_top_k_inspirations` remaining
   island-archive members — excluding the parent, without repeats, ordered
   worst-first so the strongest examples land last in the prompt. The
   crossover donor is a uniformly random inspiration.
5. The Worker receives the parent checkout, its trajectories, the inspiration
   rows, this island's archive view (most recent first), the island's
   meta-scratchpad and the component rules. For `cross`, a temporary read-only
   donor checkout is placed inside the working directory and removed before
   commit. The reply's `<DESIGN>` account is saved.
6. Clean runtime artifacts and commit. Unchanged edits, illegal resource
   changes, and file states duplicate of any evaluated version are declined
   without evaluation. Every attempt, including declined ones, consumes one
   `max_steps` budget and, in bandit mode, credits the chosen arm once.
7. Screen the proposal for novelty against its island (next section). Rejected
   proposals are not evaluated; they still consume the attempt and, in bandit
   mode, credit the bandit with reward zero.
8. Evaluate accepted proposals on the full train split `eval_samples` times.
   The candidate joins its island (generation = parent + 1) and the archive.
   The parent's offspring count grows by one. In bandit mode the reward is
   `exp(max(score - max(parent_score, seed_score), 0)) - 1`, so regressions
   earn zero rather than negative credit.
9. If `scratchpad_every` is positive, every that many evaluated steps the
   Worker summarizes this island's archive view into a meta-scratchpad that
   later edit prompts on the same island read verbatim. `0` disables it.
10. Select the highest saved train score over every evaluated member,
    including the seed; exact ties keep the earlier member. Old scores are
    never refreshed. The Target's active version switches only at this single
    final promotion.

## Operator selection

With one Worker model per experiment, the default `operator_sampling: fixed`
uses the paper's Appendix B.2 (AIME) patch-type probabilities —
`diff` 0.6, `full` 0.3, `cross` 0.1 — renormalized when `cross` has no donor,
exactly as upstream's prompt sampler does for a single model.

`operator_sampling: bandit` opts into a UCB1 bandit whose arms are the edit
operators (an extension; the paper bandit-selects among LLM samplers). Unseen
arms are tried first (uniformly). Once every available arm has been tried,
each arm scores

```text
normalized_mean = mean_reward / max_reward_seen   (raw mean when none seen)
score = normalized_mean + bandit_c * sqrt(2 * ln(max(t, 2)) / n_arm)
```

where `t` is the total number of pulls. Selection is epsilon-greedy over these
scores: with probability `bandit_epsilon` a non-winning arm is chosen uniformly,
otherwise a highest-scoring arm is chosen uniformly. Rewards are normalized by
the largest reward observed, so the scale adapts to the benchmark.

## Novelty gate

Upstream embeds each whole program with an embedding model and rejects a
proposal whose cosine similarity to its island exceeds a threshold. FlashRSI
ships no embedding model and adds no dependency for one, so this port embeds
text as TF-IDF weighted token unigram+bigram vectors and applies the same
cosine rule — a disclosed lexical approximation, not semantic similarity.

The comparison paths are the union of paths where the candidate differs from
*any* island member, so a crossover's parent-derived and donor-derived files
are both visible; scaffolding shared by the whole island is not compared at
all. Each text is the content of those paths (with path headers). The
candidate and the island members form one corpus:

```text
idf(term) = ln((1 + n_docs) / (1 + df(term))) + 1
vector    = L2-normalized tf * idf over token unigrams + adjacent bigrams
sim(member) = cosine(candidate vector, member vector), clamped to [0, 1]
max_sim     = max over island members
```

Identical feature multisets score exactly `1.0`; disjoint features score `0`;
empty token streams score `0`. idf downweights tokens every member shares.
The proposal is rejected when `max_sim > novelty_threshold`, so a tie at the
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
| `operator_sampling` | `fixed` | `fixed` uses the paper's AIME edit probabilities; `bandit` opts into the UCB1 operator bandit. |
| `num_top_k_inspirations` | `1` | Best remaining island-archive members shown as inspirations; integer, at least 0. |
| `num_archive_inspirations` | `1` | Island-archive inspiration slots (global best if same island, elites, random fill); integer, at least 0. |
| `elite_selection_ratio` | `0.3` | Elite share of the archive inspiration slots; number in `[0, 1]`. |
| `migration_interval` | `10` | Migrate every this many attempts; integer, at least 0. `0` disables migration. |
| `migration_rate` | `0.1` | Fraction of an island planned as migrants; number in `[0, 1]`. |
| `island_elitism` | `true` | Protect each island's best evaluated member from migration. |
| `novelty_threshold` | `0.95` | Reject when cosine similarity exceeds this; number, at least 0. Values at or above 1 accept every tie. |
| `novelty_judge` | `false` | Let the Worker override high-similarity rejections. |
| `bandit_epsilon` | `0.2` | Bandit mode: epsilon-greedy exploration probability; number in `[0, 1]`. |
| `bandit_c` | `1.0` | Bandit mode: UCB1 confidence coefficient; number, at least 0. |
| `eval_samples` | `1` | Repeated evaluations per version (avg@k); integer, at least 1. |
| `scratchpad_every` | `0` | Summarize the island's archive every this many evaluated steps; integer, at least 0. `0` disables. |
| `seed` | `42` | Integer seed for island, parent, operator, inspiration, migration and bandit sampling; does not control model sampling. |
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
island. `scratchpad` records save each summary with its island.

The single final `promote` record saves the selected Snapshot id, the archive,
the island memberships, `operator_sampling`, the bandit's per-arm pulls and
mean rewards (`null` in fixed mode), the scratchpads and the declined designs.
Archive scores are saved measurements; they are never re-measured at selection
time.

## Source and adaptation

The [implementation](../flashrsi/algorithms/shinkaevolve/__init__.py) pins
[SakanaAI/ShinkaEvolve](https://github.com/SakanaAI/ShinkaEvolve/tree/ac57460c52b1a8311c818b87c7ab41d9e5b62d31)
at revision `ac57460c52b1a8311c818b87c7ab41d9e5b62d31` (Apache-2.0), primarily
`database/parents.py`, `database/islands.py`, `database/inspirations.py`,
`core/sampler.py`, `core/novelty_judge.py` and `llm/prioritization.py`. Paper:
[arXiv 2509.19349](https://arxiv.org/abs/2509.19349). This is a mechanism port,
not a reproduction of the upstream experiment pipeline.

- FlashRSI Snapshot/Worker/Benchmark interfaces replace the SQLite program
  database, embedding service and campaign driver; there is no cross-process
  resume.
- One Worker model runs per experiment, so the default operator choice follows
  the paper's Appendix B.2 (AIME) fixed patch-type probabilities
  (0.6/0.3/0.1), renormalized when `cross` has no donor — the paper's
  single-model setting. `operator_sampling: bandit` is an opt-in extension
  that bandit-selects edit operators (`diff`/`full`/`cross`), not an ensemble
  of LLM samplers as upstream does.
- Novelty is cosine similarity over TF-IDF lexical feature vectors
  (unigrams+bigrams), a documented approximation of upstream's embedding
  cosine; no embedding model or new dependency is added. Comparison covers
  every path where the candidate differs from any island member, so
  crossover's parent- and donor-derived files are both visible while shared
  scaffolding is excluded. Lexical similarity is not semantic similarity; the
  optional LLM judge is the only semantic check, and it is a prompt
  constraint, not an independent verifier.
- Rejection sampling happens across attempts (each rejection consumes a step
  and, in bandit mode, credits zero reward), not as upstream's bounded
  within-step retry loop.
- The opt-in bandit keeps the paper's asymmetric exponential reward and
  adaptive normalization in linear space. Post-paper upstream additions —
  cost-aware selection, reliability weighting, decay, log-space accumulation
  and failure memory — are omitted.
- Parents and inspirations respect archive membership and island separation,
  as upstream with `enforce_island_separation`: the seed is copied into every
  island as its own row, each island keeps its own archive view and
  meta-scratchpad, and the global best inspires only its own island.
  Inspirations follow upstream's composition (global best if same island,
  `int(n * elite_ratio)` elites, random fill, top-K, worst-first) but are
  drawn from the bounded archive rather than the full program database.
- `migration_rate` defaults to the paper's 0.1 rather than the reference
  code's 0.0. Migration moves members (as upstream) and protects generation-0
  seeds and, with elitism, each island's best evaluated member.
- The meta-scratchpad is optional and off by default; upstream refreshes it
  every T generations.
- No teacher model, independent anti-cheat verifier, held-out admission gate
  or cluster scheduling. Final selection uses saved train scores only; the
  runner's single test evaluation after promotion is the held-out measurement.