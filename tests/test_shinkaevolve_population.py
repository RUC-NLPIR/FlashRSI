"""Island-local admission, migration and scratchpad cadence under scripted edits."""

import asyncio
import json
import random
from types import SimpleNamespace

import pytest
from test_shinkaevolve import Scores, attach, decisions, setup

from flashrsi.algorithms import shinkaevolve
from flashrsi.algorithms.shinkaevolve._population import (
    archive_add,
    inspirations,
    sample_parent,
    seed_member,
)


def schedule(monkeypatch, islands):
    """Control only island selection, leaving the sampler and bandit active."""
    steps = iter(islands)

    class Scheduled(random.Random):
        def randrange(self, stop):
            island = next(steps)
            assert 0 <= island < stop
            return island

    monkeypatch.setattr(shinkaevolve, "random", SimpleNamespace(Random=Scheduled))


@pytest.mark.parametrize("policy", ["weighted", "power_law", "uniform", "best"])
def test_a1_shared_seed_id_does_not_restore_a_lost_seat(policy):
    first = seed_member("shared", 0.1, {}, 1)
    second = {**first, "island": 1}
    child = {**seed_member("child", 0.9, {}, 1), "generation": 1}
    archive = [first, second]
    assert archive_add(archive, child, 2)
    assert any(m is second for m in archive)
    assert all(m is not first for m in archive)
    rng = random.Random(1)
    if policy == "weighted":
        rng.random = lambda: 0.0  # first slot, even when its weight is very small
    elif policy == "power_law":
        rng.random = lambda: 0.999  # last rank
    assert (
        sample_parent([first, child], policy, rng, lam=1, alpha=1, archive=archive)
        is child
    )
    # The best policy also needs a tie to expose the wrong inclusion.
    if policy == "best":
        tied = {**child, "score": first["score"]}
        assert (
            sample_parent(
                [first, tied], policy, rng, lam=1, alpha=1, archive=[second, tied]
            )
            is tied
        )


def test_a2_fallback_ignores_foreign_seed_and_equal_but_distinct_records():
    foreign = seed_member("shared", 0.1, {}, 1)
    home = {**foreign, "island": 1}
    child = {**seed_member("child", 0.05, {}, 1), "island": 1, "generation": 1}
    for archived in (foreign, home.copy()):
        # With no actual local seat, uniform reaches the second local record.
        assert (
            sample_parent(
                [home, child],
                "uniform",
                random.Random(0),
                lam=1,
                alpha=1,
                archive=[archived],
            )
            is child
        )


def test_a2_one_seat_three_islands_and_unarchived_evidence(monkeypatch, tmp_path):
    schedule(monkeypatch, [1, 1, 1])
    algo, _ = setup(
        monkeypatch,
        ["first", "second", "third"],
        {"third": {"t0": 1}},
        num_islands=3,
        archive_size=1,
        scratchpad_every=2,
        replies=["<SCRATCHPAD>local-note</SCRATCHPAD>"],
    )
    attach(algo, tmp_path)
    final = asyncio.run(algo.evolve())
    assert len(algo._archive) == 1 and algo._archive[0]["snapshot_id"] == final.id
    assert [island[0]["offspring"] for island in algo._islands] == [0, 3, 0]
    assert all("MOST RECENT FIRST:\n[]" in prompt for prompt in algo.worker.prompts)
    assert "local-note" in algo.worker.prompts[2]
    summary = algo.worker.asks[0]
    assert summary.index("edit 2") < summary.index("edit 1")
    assert "seed harness" not in summary
    evaluated = [r for r in decisions(tmp_path) if r["kind"] == "evaluate"]
    assert [r["archived"] for r in evaluated] == [False, False, True]


def test_a2_newest_admission_reaches_both_prompts_first(monkeypatch):
    algo, _ = setup(
        monkeypatch,
        ["first", "second", "third"],
        {"first": {"t0": 1}, "second": {"t1": 1}},
        archive_size=2,
        scratchpad_every=2,
        replies=["<SCRATCHPAD>recent</SCRATCHPAD>"],
    )
    asyncio.run(algo.evolve())
    for prompt in (algo.worker.asks[0], algo.worker.prompts[2]):
        evidence = prompt.split("MOST RECENT FIRST:\n")[1]
        assert evidence.index("edit 2") < evidence.index("edit 1")


def test_a3_moves_keep_seats_and_offspring_but_not_summary_history(
    monkeypatch, tmp_path
):
    schedule(monkeypatch, [0, 0, 0, 1, 0, 1])
    edits = ["fox", "elite", "owl", "blue", "red", "green"]
    scores = {"fox": {"t0": 1}, "elite": {"t0": 1, "t1": 1}}
    algo, _ = setup(
        monkeypatch,
        edits,
        scores,
        num_islands=2,
        archive_size=2,
        migration_interval=3,
        migration_rate=1.0,
        scratchpad_every=2,
        replies=[f"<SCRATCHPAD>memo-{i}</SCRATCHPAD>" for i in range(1, 4)],
    )
    attach(algo, tmp_path)
    final = asyncio.run(algo.evolve())
    seed_a, seed_b, fox, elite, owl, blue, red, green = algo._members
    assert final.id == elite["snapshot_id"]
    assert algo._islands[0] == [seed_a, elite, red]
    assert algo._islands[1][0] is seed_b
    assert {m["snapshot_id"] for m in algo._islands[1][1:]} == {
        m["snapshot_id"] for m in (fox, owl, blue, green)
    }
    assert fox["island"] == owl["island"] == 1
    assert fox["offspring"] == 3  # elite before migration, blue and green afterwards
    assert len(algo._archive) == 2 and algo._archive[0] is fox
    assert algo._island_archive(0) == [elite] and algo._island_archive(1) == [fox]
    assert inspirations(
        algo._archive, blue, random.Random(0), 1, 1, 0.3, best=elite
    ) == [fox]
    (path,) = (tmp_path / "trajectories").glob("*-migration.json")
    moves = json.loads(path.read_text(encoding="utf-8"))["moves"]
    assert len(moves) == 2
    assert {(m["snapshot_id"], m["source"], m["dest"]) for m in moves} == {
        (fox["snapshot_id"], 0, 1),
        (owl["snapshot_id"], 0, 1),
    }
    assert "memo-1" not in algo.worker.prompts[3] and "memo-1" in algo.worker.prompts[4]
    assert [
        (s["island"], s["step"]) for s in decisions(tmp_path)[-1]["scratchpads"]
    ] == [(0, 1), (0, 4), (1, 5)]
    assert "edit 1" not in algo.worker.asks[1] and "edit 2" not in algo.worker.asks[2]


def test_a3_final_choice_reads_evaluated_members_independently_of_archive(monkeypatch):
    # Withhold a seat to distinguish selection over all evaluations from max(archive).
    def only_seeds(archive, member, capacity):
        return member["generation"] == 0 and archive_add(archive, member, capacity)

    monkeypatch.setattr(shinkaevolve, "archive_add", only_seeds)
    algo, _ = setup(monkeypatch, ["winner"], {"winner": {"t0": 1}})
    final = asyncio.run(algo.evolve())
    assert algo._archive[0]["score"] == 0
    assert (
        final.id == algo._members[-1]["snapshot_id"] != algo._archive[0]["snapshot_id"]
    )


@pytest.mark.parametrize(
    "islands,edits,samples,expected",
    [
        pytest.param([0, 0], ["alpha", "beta"], 1, [(0, 1)], id="S1"),
        pytest.param([0, 0, 0], ["alpha", {}, "beta"], 1, [(0, 2)], id="S2"),
        pytest.param([0, 0], [{}, "alpha"], 1, [], id="S3"),
        pytest.param(
            [0, 0, 0, 0],
            ["alpha", "beta", "gamma", "delta"],
            1,
            [(0, 1), (0, 3)],
            id="S4",
        ),
        pytest.param([0, 1], ["alpha", "beta"], 1, [], id="S5"),
        pytest.param(
            [0, 1, 0, 0], ["alpha", "beta", {}, "gamma"], 3, [(0, 3)], id="S6"
        ),
    ],
)
def test_scratchpad_counts_completed_local_candidates(
    monkeypatch, tmp_path, islands, edits, samples, expected
):
    schedule(monkeypatch, islands)
    benchmark = Scores()
    splits = benchmark.load()
    splits["train"] = splits["train"][:2]
    algo, calls = setup(
        monkeypatch,
        edits,
        {},
        benchmark=benchmark,
        num_islands=max(islands) + 1,
        operator_sampling="bandit",
        eval_samples=samples,
        scratchpad_every=2,
        replies=[f"<SCRATCHPAD>summary-{i}</SCRATCHPAD>" for i in range(len(edits))],
    )
    attach(algo, tmp_path)
    initial = algo.target.snapshot.id
    assert asyncio.run(algo.evolve()).id == initial  # every candidate ties the seed
    rows = decisions(tmp_path)
    assert [r["island"] for r in rows[:-1]] == islands
    valid = sum(bool(edit) for edit in edits)
    assert sum(r["kind"] == "evaluate" for r in rows) == valid
    assert len(calls) == (1 + valid) * 2 * samples
    assert {task for _, task, _ in calls} == {"t0", "t1"}
    assert (
        len(list((tmp_path / "trajectories").glob("*-candidate.json")))
        == valid * samples
    )
    (promotion,) = [r for r in rows if r["kind"] == "promote"]
    assert (
        len(algo.worker.prompts)
        == sum(promotion["bandit"]["pulls"].values())
        == len(edits)
    )
    assert promotion["bandit"]["max_reward"] == 0
    assert len(algo.worker.asks) == len(expected)
    assert [(r["island"], r["step"]) for r in promotion["scratchpads"]] == expected
    assert all(
        r["island_evaluations"] == (i + 1) * 2
        for i, r in enumerate(promotion["scratchpads"])
    )
    if len(expected) == 2:
        assert (
            "summary-0" in algo.worker.prompts[2] and "summary-0" in algo.worker.asks[1]
        )


def test_disabled_scratchpad_ignores_duplicate_and_novelty_rejection(
    monkeypatch, tmp_path
):
    algo, calls = setup(
        monkeypatch,
        ["alpha", "beta", "alpha", "ALPHA"],
        {},
        scratchpad_every=0,
        operator_sampling="bandit",
    )
    attach(algo, tmp_path)
    asyncio.run(algo.evolve())
    assert not algo.worker.asks
    assert [r["kind"] for r in algo._declined] == ["decline", "novelty_reject"]
    assert len(calls) == 9
    promotion = decisions(tmp_path)[-1]
    assert sum(promotion["bandit"]["pulls"].values()) == 4
    assert promotion["island_evaluations"] == [2]


def test_incomplete_repeat_does_not_trigger_a_summary(monkeypatch, tmp_path):
    algo, _ = setup(
        monkeypatch,
        ["alpha", "beta"],
        {"beta": {"t0": [0, 2]}},
        eval_samples=2,
        scratchpad_every=2,
    )
    attach(algo, tmp_path)
    with pytest.raises(ValueError, match="scores in"):
        asyncio.run(algo.evolve())
    assert not algo.worker.asks and len(algo._members) == 2
    assert [r["account"] for r in decisions(tmp_path)] == ["edit 1"]
    assert algo._islands[0][0]["offspring"] == 1
