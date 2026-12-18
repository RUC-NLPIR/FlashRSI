"""Offline island evolution: bandit credit, novelty gates, migration, promotion."""

import asyncio
import json
import random
from collections import Counter
from dataclasses import replace

import pytest
from algorithm_helpers import PATHS, MemoryBenchmark

from flashrsi.agents import LLM, ClaudeCode, MiniAgent
from flashrsi.algorithms import ShinkaEvolve
from flashrsi.algorithms.shinkaevolve._bandit import OperatorBandit
from flashrsi.algorithms.shinkaevolve._novelty import max_similarity, similarity
from flashrsi.algorithms.shinkaevolve._population import (
    archive_add,
    inspirations,
    migrate,
    sample_parent,
    seed_member,
)
from flashrsi.core import Agent, Task, Trajectory


class Scores(MemoryBenchmark):
    def load(self):
        if self._splits is None:
            self._splits = {
                "train": tuple(Task(f"t{i}", f"t{i}") for i in range(3)),
                "dev": (Task("dev-only", "dev-only"),),
                "test": (Task("test-only", "test-only"),),
            }
        return self._splits

    def grade(self, results):
        return tuple(replace(r, metrics={"accuracy": float(r.output)}) for r in results)


class Worker(Agent):
    name = "offline_editor"
    description = "Edits real checkouts and answers scripted judge/scratchpad asks."

    def __init__(self, edits, path, replies=()):
        super().__init__({"type": "agent", "llm": {"model_name": "offline-worker"}})
        self.edits = iter(edits)
        self.replies = iter(replies)
        self.path = path
        self.prompts, self.asks, self.checkouts, self.references = [], [], [], []

    async def _run(self, prompt, working_dir=None):
        if working_dir is None:
            self.asks.append(prompt)
            return Trajectory(output=next(self.replies))
        self.prompts.append(prompt)
        if prompt.startswith("[ShinkaEvolve: cross]"):
            refs = json.loads(
                prompt.split("CROSSOVER INPUT (empty unless the operator is cross):\n")[
                    1
                ].split("\nThe relative paths")[0]
            )
            self.references.append(
                {
                    r["role"]: {
                        "snapshot_id": r["snapshot_id"],
                        "text": (working_dir / r["directory"] / self.path).read_text(),
                    }
                    for r in refs
                }
            )
        file = working_dir / self.path
        self.checkouts.append(file.read_text() if file.exists() else "")
        changes = next(self.edits)
        if isinstance(changes, str):
            changes = {self.path: changes}
        for name, content in changes.items():
            destination = working_dir / name
            destination.parent.mkdir(parents=True, exist_ok=True)
            if content is None:
                destination.unlink()
            else:
                destination.write_text(content, newline="\n")
        return Trajectory(output=f"<DESIGN>edit {len(self.prompts)}</DESIGN>")


def setup(monkeypatch, edits, scores, *, cls=MiniAgent, benchmark=None, replies=(),
          **config):
    counts, calls = Counter(), []

    async def run(self, prompt, working_dir=None):
        entry = self.snapshot.files.get(PATHS[cls])
        text = entry.content.decode() if entry else ""
        marker = text if text in scores else "SEED"
        values = scores.get(marker, {}).get(prompt, 0.0)
        if isinstance(values, list):
            value = values[counts[marker, prompt] % len(values)]
        else:
            value = values
        counts[marker, prompt] += 1
        calls.append((marker, prompt, self.snapshot.id))
        return Trajectory(
            output=str(value), messages=({"type": "Trace", "marker": marker},)
        )

    monkeypatch.setattr(cls, "_run", run)
    target = cls({"llm": {"model_name": "offline-target"}})
    worker = Worker(edits, PATHS[cls], replies)
    algorithm = ShinkaEvolve(
        {
            "max_steps": len(edits) or 1,
            "num_islands": 1,
            "parent_sampling": "best",
            "migration_interval": 0,
            **config,
        },
        target=target,
        worker=worker,
        benchmark=benchmark or Scores(),
    )
    return algorithm, calls


def attach(algo, path):
    algo._run_dir = path
    for name in ("snapshots", "trajectories", "working"):
        (path / name).mkdir(exist_ok=True)


def decisions(tmp_path):
    return [
        json.loads(p.read_text())
        for p in sorted((tmp_path / "trajectories").glob("*-decision.json"))
    ]


@pytest.mark.parametrize("cls", [MiniAgent, ClaudeCode])
def test_improving_candidate_promoted_on_both_harnesses(monkeypatch, tmp_path, cls):
    algo, calls = setup(monkeypatch, ["GOOD"], {"GOOD": {"t0": 1}}, cls=cls)
    attach(algo, tmp_path)
    original = algo.target.snapshot
    final = asyncio.run(algo.evolve())
    assert final.id != original.id
    assert final.files[PATHS[cls]].content == b"GOOD"
    assert algo._archive[1]["score"] == 1 / 3
    assert algo._archive[1]["generation"] == 1
    assert len(calls) == 6  # seed 3 + candidate 3, train only
    assert {task for _, task, _ in calls} == {"t0", "t1", "t2"}
    assert all(
        "test-only" not in p and "dev-only" not in p for p in algo.worker.prompts
    )
    assert "RunConfig" not in algo.worker.prompts[0]
    assert not list((tmp_path / "working").iterdir())
    records = decisions(tmp_path)
    promotes = [r for r in records if r["kind"] == "promote"]
    assert len(promotes) == 1 and promotes[0]["accepted"]
    assert promotes[0]["candidate_id"] == final.id
    assert records[0]["kind"] == "evaluate" and records[0]["operator"] in (
        "diff", "full", "cross",
    )


def test_regressing_candidate_keeps_the_seed(monkeypatch, tmp_path):
    algo, _ = setup(
        monkeypatch, ["BAD"], {"SEED": {"t0": 1}, "BAD": {}}
    )
    attach(algo, tmp_path)
    original = algo.target.snapshot
    assert asyncio.run(algo.evolve()).id == original.id
    assert len(algo._archive) == 2
    promotes = [r for r in decisions(tmp_path) if r["kind"] == "promote"]
    assert len(promotes) == 1 and not promotes[0]["accepted"]


def test_repeat_scores_are_means_instead_of_best_of_k(monkeypatch):
    algo, _ = setup(
        monkeypatch, ["NOISY"], {"NOISY": {"t0": [1, 1, 0]}}, eval_samples=3
    )
    asyncio.run(algo.evolve())
    assert algo._archive[1]["per_task"]["t0"] == pytest.approx(2 / 3)
    assert algo._archive[1]["samples"] == 3
    assert algo._archive[1]["score"] == pytest.approx(2 / 9)


@pytest.mark.parametrize(
    "edit,problem",
    [({}, "unchanged"), ({"outside.txt": "oops"}, "exactly one component")],
)
def test_declined_edit_costs_a_step_and_search_continues(monkeypatch, edit, problem):
    algo, _ = setup(monkeypatch, [edit, "GOOD"], {"GOOD": {"t0": 1}})
    final = asyncio.run(algo.evolve())
    assert final.files[PATHS[MiniAgent]].content == b"GOOD"
    assert len(algo._archive) == 2
    assert algo._declined[0]["kind"] == "decline"
    assert problem in algo._declined[0]["problem"]


def test_duplicate_files_are_declined_despite_different_snapshot_ids(monkeypatch):
    algo, _ = setup(
        monkeypatch,
        ["GOOD", "BAD", "GOOD"],
        {"GOOD": {"t0": 1}, "BAD": {"t0": 1, "t1": 1}},
    )
    asyncio.run(algo.evolve())
    assert len(algo._archive) == 3
    assert len(algo._declined) == 1
    assert "duplicate" in algo._declined[0]["problem"]


def test_every_attempt_credits_the_bandit_exactly_once(monkeypatch, tmp_path):
    algo, _ = setup(
        monkeypatch, [{}, "GOOD", "GOOD"], {"GOOD": {"t0": 1}}
    )
    attach(algo, tmp_path)
    asyncio.run(algo.evolve())
    promote = [r for r in decisions(tmp_path) if r["kind"] == "promote"][0]
    assert sum(promote["bandit"]["pulls"].values()) == 3
    assert len(algo._declined) == 2


@pytest.mark.parametrize("threshold,evaluated", [(0.95, False), (1.0, True)])
def test_lexical_tie_at_the_threshold_is_accepted(monkeypatch, threshold, evaluated):
    # "good" tokenizes exactly like "GOOD" (similarity 1.0) but differs in bytes,
    # so it passes the duplicate gate and reaches the lexical novelty gate.
    algo, calls = setup(
        monkeypatch,
        ["GOOD", "good"],
        {"GOOD": {"t0": 1}, "good": {"t1": 1}},
        novelty_threshold=threshold,
    )
    asyncio.run(algo.evolve())
    assert len(algo._archive) == (3 if evaluated else 2)
    assert len(calls) == (9 if evaluated else 6)
    if not evaluated:
        assert algo._declined[0]["kind"] == "novelty_reject"
        assert algo._declined[0]["max_similarity"] == 1.0


def test_near_duplicate_is_rejected_before_any_evaluation(monkeypatch):
    algo, calls = setup(
        monkeypatch,
        ["ALPHA BETA GAMMA", "ALPHA BETA GAMMA DELTA"],
        {"ALPHA BETA GAMMA": {"t0": 1}},
        novelty_threshold=0.5,
    )
    asyncio.run(algo.evolve())
    assert len(calls) == 6  # the near-duplicate never reached the benchmark
    assert len(algo._archive) == 2
    rejected = algo._declined[0]
    assert rejected["kind"] == "novelty_reject"
    assert 0.5 < rejected["max_similarity"] < 1.0


@pytest.mark.parametrize(
    "reply,evaluated",
    [("NOVEL it adds a new mechanism.", True), ("NOT NOVEL cosmetic rename.", False)],
)
def test_novelty_judge_can_override_the_lexical_gate(monkeypatch, reply, evaluated):
    algo, calls = setup(
        monkeypatch,
        ["GOOD", "good"],
        {"GOOD": {"t0": 1}, "good": {"t1": 1}},
        novelty_threshold=0.95,
        novelty_judge=True,
        replies=[reply],
    )
    asyncio.run(algo.evolve())
    assert len(algo.worker.asks) == 1
    assert "EXISTING MEMBER:" in algo.worker.asks[0]
    assert len(calls) == (9 if evaluated else 6)
    assert len(algo._archive) == (3 if evaluated else 2)


def test_crossover_reads_a_real_donor_checkout(monkeypatch, tmp_path):
    algo, _ = setup(monkeypatch, ["CROSS"], {})
    attach(algo, tmp_path)
    seed = algo.target.snapshot
    path = PATHS[MiniAgent]
    made = []
    for text in ("A", "B"):
        with seed.check_out() as directory:
            (directory / path).write_text(text, newline="\n")
            made.append(algo._commit(seed, directory))
    algo._snapshots = {seed.id: (seed, []), **{s.id: (s, []) for s in made}}
    algo._archive = [seed_member(seed.id, 0.0, {}, 1)]
    parent = seed_member(made[0].id, 0.5, {}, 1)
    donor = seed_member(made[1].id, 0.25, {}, 1)
    candidate, account, problem = asyncio.run(
        algo._propose(parent, donor, [donor], "cross", 0, "")
    )
    assert problem is None and account == "edit 1"
    assert algo.worker.prompts[0].startswith("[ShinkaEvolve: cross]")
    assert algo.worker.references[0]["donor"]["text"] == "B"
    assert algo.worker.references[0]["donor"]["snapshot_id"] == made[1].id
    assert algo.worker.checkouts[0] == "A"
    assert candidate.parent_id == made[0].id
    assert candidate.files[path].content == b"CROSS"
    assert not any(p.startswith("checkout-") for p in candidate.files)
    assert not list((tmp_path / "working").iterdir())


def test_first_proposal_has_no_donor_and_no_cross_arm(monkeypatch):
    algo, _ = setup(monkeypatch, ["A", "B"], {"A": {"t0": 1}})
    asyncio.run(algo.evolve())
    assert not algo.worker.prompts[0].startswith("[ShinkaEvolve: cross]")
    assert "CROSSOVER INPUT (empty unless the operator is cross):\n[]" in (
        algo.worker.prompts[0]
    )


def test_migration_moves_members_between_islands(monkeypatch, tmp_path):
    algo, _ = setup(
        monkeypatch,
        ["A", "B", "C"],
        {"A": {"t0": 1}, "B": {"t1": 1}, "C": {"t2": 1}},
        num_islands=2,
        parent_sampling="uniform",
        migration_interval=1,
        migration_rate=1.0,
        island_elitism=False,
        seed=7,
    )
    attach(algo, tmp_path)
    asyncio.run(algo.evolve())
    migrations = [
        json.loads(p.read_text())
        for p in sorted((tmp_path / "trajectories").glob("*-migration.json"))
    ]
    assert migrations and all(
        m["source"] != m["dest"] for r in migrations for m in r["moves"]
    )
    promote = [r for r in decisions(tmp_path) if r["kind"] == "promote"][0]
    seed_id = algo._members[0]["snapshot_id"]
    assert all(seed_id in island for island in promote["islands"])
    moved = [m for m in algo._members[1:]]
    seats = [
        m["snapshot_id"]
        for island in algo._islands
        for m in island
        if m["generation"] > 0
    ]
    assert sorted(seats) == sorted(m["snapshot_id"] for m in moved)
    assert all(
        m["island"] == next(i for i, isl in enumerate(algo._islands) if m in isl)
        for m in moved
    )


def test_scratchpad_summaries_reach_later_prompts(monkeypatch, tmp_path):
    algo, _ = setup(
        monkeypatch,
        ["A", "B"],
        {"A": {"t0": 1}, "B": {"t1": 1}},
        scratchpad_every=1,
        replies=[
            "<SCRATCHPAD>prefer guarded fallbacks</SCRATCHPAD>",
            "<SCRATCHPAD>keep exploring</SCRATCHPAD>",
        ],
    )
    attach(algo, tmp_path)
    asyncio.run(algo.evolve())
    assert len(algo.worker.asks) == 2
    assert "prefer guarded fallbacks" in algo.worker.prompts[1]
    assert "keep exploring" not in algo.worker.prompts[1]
    promote = [r for r in decisions(tmp_path) if r["kind"] == "promote"][0]
    assert [s["step"] for s in promote["scratchpads"]] == [0, 1]
    assert promote["scratchpads"][0]["scratchpad"] == "prefer guarded fallbacks"


def test_seeded_runs_reproduce_the_same_search(monkeypatch):
    config = dict(
        num_islands=2, parent_sampling="weighted", migration_interval=1,
        migration_rate=0.5, seed=11,
    )
    edits = ["A", "B", "C", "D"]
    scores = {"A": {"t0": 1}, "B": {"t1": 1}, "C": {"t2": 1}, "D": {"t0": 1, "t1": 1}}
    runs = []
    for _ in range(2):
        algo, _ = setup(monkeypatch, list(edits), scores, **config)
        final = asyncio.run(algo.evolve())
        runs.append(
            (
                final.id,
                [(m["snapshot_id"], m["score"], m["island"]) for m in algo._members],
                algo._declined,
            )
        )
    assert runs[0] == runs[1]


def test_scope_declaration_covers_every_target_component(monkeypatch):
    algo, _ = setup(monkeypatch, [], {})
    assert ShinkaEvolve.evolve_scope == {"*"}
    assert ShinkaEvolve.observation_scope == {"*"}
    declared = frozenset(algo.target.component_rules)
    assert algo._evolve == declared and algo._observe == declared


@pytest.mark.parametrize(
    "config,field",
    [
        ({"max_steps": 0}, "max_steps"),
        ({"num_islands": 0}, "num_islands"),
        ({"archive_size": 0}, "archive_size"),
        ({"parent_sampling": "bogus"}, "parent_sampling"),
        ({"parent_selection_lambda": -1}, "parent_selection_lambda"),
        ({"parent_selection_lambda": 0}, "parent_selection_lambda"),
        ({"exploitation_alpha": -1}, "exploitation_alpha"),
        ({"num_top_k_inspirations": -1}, "num_top_k_inspirations"),
        ({"num_archive_inspirations": -1}, "num_archive_inspirations"),
        ({"migration_interval": -1}, "migration_interval"),
        ({"migration_rate": -1}, "migration_rate"),
        ({"migration_rate": 1.1}, "migration_rate"),
        ({"island_elitism": "yes"}, "island_elitism"),
        ({"novelty_threshold": -1}, "novelty_threshold"),
        ({"novelty_judge": 1}, "novelty_judge"),
        ({"bandit_epsilon": -1}, "bandit_epsilon"),
        ({"bandit_epsilon": 1.1}, "bandit_epsilon"),
        ({"bandit_c": -1}, "bandit_c"),
        ({"eval_samples": 0}, "eval_samples"),
        ({"eval_samples": True}, "eval_samples"),
        ({"scratchpad_every": -1}, "scratchpad_every"),
        ({"seed": False}, "seed"),
        ({"max_evidence_chars": 0}, "max_evidence_chars"),
    ],
)
def test_invalid_parameters_fail_at_startup(monkeypatch, config, field):
    with pytest.raises(ValueError, match=field):
        setup(monkeypatch, [], {}, **config)


@pytest.mark.parametrize(
    "tasks,problem",
    [
        ((), "non-empty train"),
        ((Task("same", "one"), Task("same", "two")), "unique train task_id"),
    ],
)
def test_train_prerequisites(monkeypatch, tasks, problem):
    benchmark = Scores()
    benchmark._splits = {"train": tasks, "dev": (), "test": ()}
    with pytest.raises(ValueError, match=problem):
        setup(monkeypatch, [], {}, benchmark=benchmark)


@pytest.mark.parametrize("role", [None, "llm", "agent"])
def test_text_worker_is_refused_before_any_evaluation(monkeypatch, role):
    algo, calls = setup(monkeypatch, [], {})
    config = {"llm": {"model_name": "offline-worker"}}
    if role is not None:
        config["type"] = role
    with pytest.raises(ValueError, match="worker.type"):
        ShinkaEvolve(
            {},
            target=algo.target,
            benchmark=Scores(),
            worker=LLM(config),
        )
    assert calls == []


def test_out_of_range_primary_scores_fail_explicitly(monkeypatch):
    algo, _ = setup(monkeypatch, [], {"SEED": {"t0": 2}})
    with pytest.raises(ValueError, match=r"scores in \[0, 1\]"):
        asyncio.run(algo.evolve())


def test_novelty_similarity_semantics():
    text = "def solve(x): return x + 1"
    assert similarity(text, text) == 1.0
    assert similarity("alpha beta gamma", "delta epsilon zeta") == 0.0
    assert similarity("", "anything") == 0.0
    assert similarity("anything", "") == 0.0
    assert 0.0 < similarity(text, "def solve(x): return x + 2") < 1.0
    value, index = max_similarity("a b c", ["x y z", "a b c", "a b d"])
    assert value == 1.0 and index == 1
    assert max_similarity("a b c", []) == (0.0, None)


def test_bandit_reward_is_asymmetric_and_exponential():
    bandit = OperatorBandit(("diff", "full"), random.Random(0), epsilon=0.0, c=1.0)
    assert bandit.update("diff", 0.2, 0.5) == 0.0  # regression earns zero
    assert bandit.update("diff", 0.5, 0.5) == 0.0  # tie earns zero
    value = bandit.update("full", 1.5, 0.5)
    assert value == pytest.approx(1.718281828459045)  # exp(1) - 1
    state = bandit.state()
    assert state["pulls"] == {"diff": 2, "full": 1}
    assert state["mean_reward"]["diff"] == 0.0
    assert state["mean_reward"]["full"] == pytest.approx(value)
    assert state["max_reward"] == pytest.approx(value)


def test_bandit_tries_unseen_arms_first_then_exploits():
    rng = random.Random(3)
    bandit = OperatorBandit(("diff", "full", "cross"), rng, epsilon=0.0, c=1.0)
    first = [bandit.select(["diff", "full", "cross"]) for _ in range(3)]
    assert sorted(first) == ["cross", "diff", "full"]
    # With c=0 the confidence bonus vanishes and selection is pure greedy.
    greedy = OperatorBandit(("diff", "full", "cross"), rng, epsilon=0.0, c=0.0)
    for arm, reward in (("diff", 0.5), ("full", 1.0), ("cross", 0.0)):
        bandit.update(arm, reward, 0.0)
        greedy.update(arm, reward, 0.0)
    for _ in range(3):
        greedy.select(["diff", "full", "cross"])
    assert all(greedy.select(["diff", "full", "cross"]) == "full" for _ in range(20))
    # An unavailable arm is never selected, even when it has the best mean.
    assert all(greedy.select(["diff", "cross"]) == "diff" for _ in range(20))
    # UCB1's bonus keeps less-pulled arms in the rotation.
    picks = Counter(bandit.select(["diff", "full", "cross"]) for _ in range(60))
    assert set(picks) == {"diff", "full", "cross"}


def test_bandit_epsilon_one_only_explores_non_winners():
    bandit = OperatorBandit(
        ("diff", "full", "cross"), random.Random(5), epsilon=1.0, c=1.0
    )
    for _ in range(3):
        bandit.select(["diff", "full", "cross"])
    bandit.update("diff", 1.0, 0.0)
    bandit.update("full", 0.0, 0.0)
    bandit.update("cross", 0.0, 0.0)
    picks = Counter(bandit.select(["diff", "full", "cross"]) for _ in range(200))
    assert "diff" not in picks
    assert set(picks) == {"full", "cross"}
    assert all(count > 60 for count in picks.values())


def test_parent_sampling_policies():
    members = [
        {**seed_member("low", 0.1, {}, 1), "offspring": 0},
        {**seed_member("high", 0.9, {}, 1), "offspring": 0},
    ]
    rng = random.Random(0)
    assert sample_parent(members, "best", rng, lam=10.0, alpha=1.0)["snapshot_id"] == (
        "high"
    )
    tied = [seed_member("first", 0.5, {}, 1), seed_member("second", 0.5, {}, 1)]
    assert sample_parent(tied, "best", rng, lam=10.0, alpha=1.0)["snapshot_id"] == (
        "first"
    )
    uniform = Counter(
        sample_parent(members, "uniform", rng, lam=10.0, alpha=1.0)["snapshot_id"]
        for _ in range(200)
    )
    assert set(uniform) == {"low", "high"}
    power = Counter(
        sample_parent(members, "power_law", rng, lam=10.0, alpha=10.0)["snapshot_id"]
        for _ in range(200)
    )
    assert power["high"] > 180
    flat = Counter(
        sample_parent(members, "power_law", rng, lam=10.0, alpha=0.0)["snapshot_id"]
        for _ in range(200)
    )
    assert all(count > 60 for count in flat.values())
    weighted = Counter(
        sample_parent(members, "weighted", rng, lam=10.0, alpha=1.0)["snapshot_id"]
        for _ in range(200)
    )
    assert weighted["high"] > 180


def test_weighted_sampling_penalizes_overused_parents():
    fresh = {**seed_member("fresh", 0.5, {}, 1), "offspring": 0}
    used = {**seed_member("used", 0.5, {}, 1), "offspring": 50}
    rng = random.Random(1)
    picks = Counter(
        sample_parent([used, fresh], "weighted", rng, lam=10.0, alpha=1.0)[
            "snapshot_id"
        ]
        for _ in range(200)
    )
    assert picks["fresh"] > 180


def test_inspirations_exclude_the_parent_and_repeat_no_member():
    members = [seed_member(name, score, {}, 1) for name, score in
               (("seed", 0.0), ("a", 0.8), ("b", 0.4), ("c", 0.6))]
    rng = random.Random(2)
    picked = inspirations(members, members[1], rng, top_k=2, archive_n=2)
    ids = [m["snapshot_id"] for m in picked]
    assert "a" not in ids and len(ids) == len(set(ids)) == 3
    assert ids[0] == "c"  # top-K comes first, best first
    assert inspirations(members, members[1], rng, top_k=0, archive_n=0) == []
    only_parent = inspirations(members[:1], members[0], rng, top_k=1, archive_n=1)
    assert only_parent == []


def test_migration_protects_seeds_and_elites_and_plans_before_moving():
    def member(name, island, generation, score):
        return {**seed_member(name, score, {}, 1),
                "island": island, "generation": generation}

    seed0, seed1 = member("s0", 0, 0, 0.0), member("s1", 1, 0, 0.0)
    elite = member("elite", 0, 1, 0.9)
    plain = member("plain", 0, 1, 0.2)
    other = member("other", 1, 1, 0.5)
    other2 = member("other2", 1, 1, 0.3)
    islands = [[seed0, elite, plain], [seed1, other, other2]]
    moves = migrate(islands, random.Random(4), rate=1.0, elitism=True)
    moved_ids = {m["snapshot_id"] for m in moves}
    assert "s0" not in moved_ids and "s1" not in moved_ids
    assert "elite" not in moved_ids and "other" not in moved_ids
    assert moved_ids == {"plain", "other2"}
    assert all(m["source"] != m["dest"] for m in moves)
    assert elite in islands[0] and other in islands[1]
    assert plain in islands[1] and other2 in islands[0]
    assert plain["island"] == 1 and other2["island"] == 0
    assert migrate(islands, random.Random(4), rate=0.0, elitism=True) == []
    assert migrate([islands[0]], random.Random(4), rate=1.0, elitism=True) == []


def test_migration_without_elitism_can_move_the_only_child():
    seed = seed_member("seed", 0.0, {}, 1)
    child = {**seed_member("child", 0.4, {}, 1), "generation": 1}
    islands = [[seed, child], [seed_member("seed2", 0.0, {}, 1)]]
    moves = migrate(islands, random.Random(0), rate=1.0, elitism=False)
    assert [m["snapshot_id"] for m in moves] == ["child"]
    assert islands[0] == [seed] and child in islands[1]


def test_archive_yields_the_worst_seat_only_to_a_strictly_better_member():
    archive = [seed_member("seed", 0.0, {}, 1)]
    assert archive_add(archive, seed_member("a", 0.5, {}, 1), capacity=2)
    assert [m["snapshot_id"] for m in archive] == ["seed", "a"]
    assert not archive_add(archive, seed_member("tie", 0.0, {}, 1), capacity=2)
    assert archive_add(archive, seed_member("mid", 0.25, {}, 1), capacity=2)
    assert [m["snapshot_id"] for m in archive] == ["mid", "a"]
    assert not archive_add(archive, seed_member("worse", 0.1, {}, 1), capacity=2)
    assert archive_add(archive, seed_member("top", 0.75, {}, 1), capacity=2)
    assert [m["snapshot_id"] for m in archive] == ["top", "a"]