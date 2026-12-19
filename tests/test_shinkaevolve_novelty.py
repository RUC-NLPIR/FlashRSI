"""Counterexamples to concatenation, prefix verdicts and unbounded Judge input."""

import asyncio

import pytest
from test_shinkaevolve import Scores, attach, decisions, setup

from flashrsi.algorithms.shinkaevolve import _novelty, _prompts
from flashrsi.core.snapshot import SnapshotFile

PROMPT = "prompts/system.md"
SKILL = "skills/extra.md"
OLD = "plan check constraints summarize conclusions"
NEW = "sample hypotheses independently compute compare rank verify"


@pytest.mark.parametrize("copies", [0, 120, 1200])
def test_n1_long_inherited_file_cannot_drown_out_a_new_prompt(monkeypatch, copies):
    edits = [OLD]
    if copies:
        edits.append(
            {SKILL: "lookup cached formulas and algebraic identities\n" * copies}
        )
    edits.append(NEW)
    # Make both intermediate parents strictly better than their predecessors.
    algo, calls = setup(monkeypatch, edits, {OLD: {"t0": 1, "t1": [0, 1]}})
    asyncio.run(algo.evolve())
    assert len(calls) == 3 * (1 + len(edits))
    last = algo._members[-1]
    if copies:
        assert last["parent_id"] == algo._members[-2]["snapshot_id"]
        assert (
            algo._snapshots[last["snapshot_id"]][0].files[SKILL].content
            == edits[1][SKILL].encode()
        )
        assert last["nearest_id"] == algo._members[-2]["snapshot_id"]
    assert last["max_similarity"] == (0.5 if copies else 0)
    assert not algo.worker.asks


def test_n2_file_order_and_whitespace(monkeypatch):
    def combine(pairs):
        algo, calls = setup(
            monkeypatch,
            [
                OLD,
                {PROMPT: NEW, SKILL: "lookup table"},
                dict(pairs),
                {PROMPT: OLD + "  ", SKILL: "lookup table"},
            ],
            {OLD: {"t0": 1}},
        )
        asyncio.run(algo.evolve())
        assert len(calls) == 12
        assert algo._declined[0]["max_similarity"] == 1
        return algo._members[-1]["max_similarity"]

    changes = [(PROMPT, OLD), (SKILL, "lookup table")]
    assert combine(changes) == combine(reversed(changes)) == 0.5


@pytest.mark.parametrize(
    "a,b",
    [
        ("验证方案是否可行", "验证方案是否可靠"),
        ("return κόσμος", "return χρόνος"),
        ("if a <= b", "if a >= b"),
        ("total += amount", "total -= amount"),
    ],
)
def test_n3_unicode_and_operators(a, b):
    assert 0 < _novelty.similarity(a, b) < 1
    assert _novelty.similarity(a, a) == 1
    assert _novelty.similarity(a + " a " * 500, b + " a " * 500) > 0.95


def test_n3_file_state_distinguishes_missing_empty_binary_mode_and_component():
    data = [
        None,
        SnapshotFile(b"", "a"),
        SnapshotFile(b"\xff", "a"),
        SnapshotFile(b"\xfe", "a"),
        SnapshotFile(b"", "a", True),
        SnapshotFile(b"", "b"),
        SnapshotFile(b"text", "a"),
    ]
    for i, item in enumerate(data):
        assert _novelty.file_scores(item, data) == [
            float(i == j) for j in range(len(data))
        ]


@pytest.mark.parametrize(
    "reply,verdict",
    [
        (" NOVEL it adds a new mechanism. \n", "NOVEL"),
        ("NOT NOVEL cosmetic rename.", "NOT NOVEL"),
        ("Novelty: No.", "invalid"),
        ("NOVELTY", "invalid"),
        ("NOVEL but NOT NOVEL", "invalid"),
        ("NOVEL no.", "invalid"),
        ("NOVEL cosmetic rename.", "invalid"),
        ("NOVEL essentially the same program.", "invalid"),
        ('"NOVEL"', "invalid"),
        ("NOVEL\nNOT NOVEL", "invalid"),
        ("", "invalid"),
    ],
)
def test_n4_only_an_unambiguous_verdict_overrides_the_gate(monkeypatch, reply, verdict):
    algo, calls = setup(
        monkeypatch, ["GOOD", "good"], {}, novelty_judge=True, replies=[reply]
    )
    asyncio.run(algo.evolve())
    accepted = verdict == "NOVEL"
    assert len(calls) == (9 if accepted else 6)
    assert len(algo.worker.asks) == 1
    record = algo._members[-1] if accepted else algo._declined[0]
    assert record["judge_called"] and record["judge_verdict"] == verdict
    if not accepted:
        assert record["problem"]


@pytest.mark.parametrize(
    "reply",
    [
        "NOVEL NOT_NOVEL",
        "NOVEL ___",
        "NOVEL false",
        "NOVEL I cannot tell.",
        "NOVEL nothing changed.",
        "NOVEL 123",
        "NOVEL it adds a new mechanism. Except it does not.",
    ],
)
def test_invalid_judge_reply_never_admits_a_higher_scoring_edit(
    monkeypatch, tmp_path, reply
):
    benchmark = Scores()
    splits = benchmark.load()
    splits["train"] = splits["train"][:2]
    algo, calls = setup(
        monkeypatch,
        ["oak", "OAK"],
        {"oak": {"t0": 1}, "OAK": {"t0": 1, "t1": 1}},
        benchmark=benchmark,
        novelty_judge=True,
        replies=[reply],
    )
    attach(algo, tmp_path)
    winner = asyncio.run(algo.evolve())
    assert len(algo.worker.asks) == 1
    assert [marker for marker, _, _ in calls] == ["SEED", "SEED", "oak", "oak"]
    first, rejected, promotion = decisions(tmp_path)
    assert first["score"] == 0.5
    assert rejected["kind"] == "novelty_reject" and "score" not in rejected
    assert rejected["max_similarity"] == 1 and rejected["judge_called"]
    assert rejected["judge_verdict"] == "invalid"
    assert rejected["problem"] == "invalid judge reply"
    assert promotion["kind"] == "promote" and promotion["island_evaluations"] == [1]
    assert promotion["candidate_id"] == winner.id == first["snapshot_id"]
    assert [row["snapshot_id"] for row in promotion["archive"]] == [
        first["parent_id"],
        winner.id,
    ]


@pytest.mark.parametrize(
    "reply, expected",
    [
        ("  novel\n", "NOVEL"),
        ("Novel it adds a new mechanism", "NOVEL"),
        ("not novel", "NOT NOVEL"),
        ("NOT NOVEL cosmetic rename", "NOT NOVEL"),
        ("NOVEL it adds a new mechanism..", "invalid"),
        ("NOVEL arbitrary free text", "invalid"),
    ],
)
def test_judge_accepts_only_the_declared_forms(reply, expected):
    assert _prompts.verdict(reply) == expected


@pytest.mark.parametrize("judge", [False, True])
def test_n4_cross_island_duplicate_never_calls_judge_or_target(monkeypatch, judge):
    algo, calls = setup(
        monkeypatch, ["EXACT", "EXACT"], {}, num_islands=2, novelty_judge=judge
    )
    script = iter([0, 1])
    monkeypatch.setattr("random.Random.randrange", lambda self, stop: next(script))
    asyncio.run(algo.evolve())
    assert len(calls) == 6 and not algo.worker.asks
    assert algo._members[-1]["island"] == 0
    assert algo._declined[0]["island"] == 1
    assert "duplicate" in algo._declined[0]["problem"]


def test_n4_judge_enabled_still_skips_a_lexical_tie(monkeypatch):
    algo, calls = setup(
        monkeypatch, ["GOOD", "good"], {}, novelty_threshold=1, novelty_judge=True
    )
    asyncio.run(algo.evolve())
    assert len(calls) == 9 and not algo.worker.asks


@pytest.mark.parametrize("limit", [1, 192])
def test_n5_evidence_is_one_shared_budget_around_the_change(monkeypatch, limit):
    prefix = "inherited shared context " * 1000
    algo, calls = setup(
        monkeypatch,
        [prefix + "OLD_END", prefix + "NEW_END"],
        {},
        novelty_judge=True,
        replies=["NOT NOVEL"],
        max_evidence_chars=limit,
    )
    asyncio.run(algo.evolve())
    assert len(calls) == 6
    row = algo._declined[-1]
    if limit == 1:
        assert not algo.worker.asks and not row["judge_called"]
        assert row["problem"] == "insufficient evidence"
        return
    (prompt,) = algo.worker.asks
    assert "OLD_END" in prompt and "NEW_END" in prompt and PROMPT in prompt
    assert prompt.count("…") >= 2
    assert (
        len(prompt) - len(_prompts.JUDGE.format(evidence=""))
        == row["evidence_chars"]
        <= limit
    )
    assert "NOT NOVEL" in prompt and "EXISTING MEMBER:" in prompt


def test_judge_execution_failure_is_not_a_verdict(monkeypatch):
    algo, calls = setup(monkeypatch, ["GOOD", "good"], {}, novelty_judge=True)

    async def broken(prompt):
        raise RuntimeError("judge unavailable")

    monkeypatch.setattr(algo.worker, "ask", broken)
    with pytest.raises(RuntimeError, match="judge unavailable"):
        asyncio.run(algo.evolve())
    assert len(calls) == 6 and not algo._declined


def test_judge_skips_binary_data_and_credentials(monkeypatch):
    algo, _ = setup(monkeypatch, [], {})
    seed = algo.target.snapshot
    with seed.check_out() as directory:
        (directory / PROMPT).write_text("synthetic-private-value")
        (directory / SKILL).parent.mkdir(exist_ok=True)
        (directory / SKILL).write_bytes(b"\xffBINARY_SENTINEL")
        changed = seed.commit(directory)
    assert (
        _novelty.judge_evidence(seed, changed, 2000, ["synthetic-private-value"]) == ""
    )
    assert "BINARY_SENTINEL" not in _novelty.judge_evidence(seed, changed, 2000, [])


def test_n2_exact_copy_of_the_donor_is_declined_before_judging(monkeypatch):
    donor = {PROMPT: NEW, SKILL: "lookup"}
    algo, calls = setup(
        monkeypatch,
        [OLD, donor, donor],
        {OLD: {"t0": 1, "t1": 1}, NEW: {"t0": 1}},
        novelty_judge=True,
        operator_sampling="bandit",
        num_archive_inspirations=0,
    )
    operators = iter(["diff", "diff", "cross"])
    monkeypatch.setattr(
        "flashrsi.algorithms.shinkaevolve.OperatorBandit.select",
        lambda self, available: next(operators),
    )
    asyncio.run(algo.evolve())
    assert algo.worker.references[-1]["donor"]["text"] == NEW
    assert "duplicate" in algo._declined[-1]["problem"]
    assert not algo.worker.asks and len(calls) == 9
