"""Island populations: parent sampling, inspirations, migration, bounded archive.

Ports the paper's population mechanics (arXiv 2509.19349 §3) onto plain member
dicts. A member is one evaluated Snapshot plus its search metadata; islands hold
references to members, so an offspring count follows its member across a move.
"""

from __future__ import annotations

import math
import random
from statistics import median


def weighted_choice(rng: random.Random, weights: list[float]) -> int:
    total = sum(weights)
    if total <= 0:
        return rng.randrange(len(weights))
    point = rng.random() * total
    cumulative = 0.0
    for i, weight in enumerate(weights):
        cumulative += weight
        if point < cumulative:
            return i
    return len(weights) - 1


def seed_member(snapshot_id: str, score: float, per_task: dict, samples: int) -> dict:
    return {
        "snapshot_id": snapshot_id,
        "parent_id": None,
        "donor_id": None,
        "account": "seed harness",
        "per_task": per_task,
        "score": score,
        "samples": samples,
        "island": 0,
        "generation": 0,
        "operator": None,
        "offspring": 0,
        "max_similarity": None,
    }


def _sigmoid(x: float) -> float:
    if x >= 0:
        return 1.0 / (1.0 + math.exp(-x))
    exp_x = math.exp(x)
    return exp_x / (1.0 + exp_x)


def sample_parent(
    members: list[dict],
    policy: str,
    rng: random.Random,
    *,
    lam: float,
    alpha: float,
) -> dict:
    """One parent from an island, under the configured sampling policy."""
    if policy == "uniform":
        return rng.choice(members)
    if policy == "best":
        return max(members, key=lambda m: m["score"])
    if policy == "power_law":
        ranked = sorted(members, key=lambda m: -m["score"])
        weights = [(i + 1) ** (-alpha) for i in range(len(ranked))]
        return ranked[weighted_choice(rng, weights)]
    scores = [m["score"] for m in members]
    center = median(scores)
    scale = max(median([abs(s - center) for s in scores]), 1e-6)
    weights = [
        _sigmoid(lam * (m["score"] - center) / scale) / (1 + m["offspring"])
        for m in members
    ]
    return members[weighted_choice(rng, weights)]


def inspirations(
    members: list[dict],
    parent: dict,
    rng: random.Random,
    top_k: int,
    archive_n: int,
) -> list[dict]:
    """Top-K plus random island members, excluding the parent, without repeats."""
    pool = [m for m in members if m["snapshot_id"] != parent["snapshot_id"]]
    ranked = sorted(pool, key=lambda m: -m["score"])
    top = ranked[:top_k]
    rest = ranked[top_k:]
    picked = rng.sample(rest, min(archive_n, len(rest))) if archive_n else []
    return top + picked


def migrate(
    islands: list[list[dict]],
    rng: random.Random,
    rate: float,
    elitism: bool,
) -> list[dict]:
    """Move sampled members between islands; every move is planned before any.

    Generation-0 seeds never migrate. With elitism the island's best evaluated
    member stays home. A member already planned from another island is skipped,
    so one member moves at most once per round.
    """
    if len(islands) < 2 or rate <= 0:
        return []
    planned, taken = [], set()
    for source, island in enumerate(islands):
        if len(island) <= 1:
            continue
        eligible = [m for m in island if m["generation"] > 0]
        if elitism and eligible:
            elite = max(eligible, key=lambda m: m["score"])
            eligible = [m for m in eligible if m is not elite]
        count = min(max(1, int(len(island) * rate)), len(eligible))
        for member in rng.sample(eligible, count) if count else []:
            if member["snapshot_id"] in taken:
                continue
            taken.add(member["snapshot_id"])
            planned.append((member, source))
    moves = []
    for member, source in planned:
        dest = rng.choice([i for i in range(len(islands)) if i != source])
        islands[source] = [m for m in islands[source] if m is not member]
        islands[dest].append(member)
        member["island"] = dest
        moves.append(
            {
                "snapshot_id": member["snapshot_id"],
                "source": source,
                "dest": dest,
                "score": member["score"],
            }
        )
    return moves


def archive_add(archive: list[dict], member: dict, capacity: int) -> bool:
    """Admit a member; a full archive yields its worst seat only to a better one."""
    if len(archive) < capacity:
        archive.append(member)
        return True
    worst = min(archive, key=lambda m: m["score"])
    if member["score"] <= worst["score"]:
        return False
    for i, seated in enumerate(archive):
        if seated is worst:
            archive[i] = member
            break
    return True


__all__ = [
    "archive_add",
    "inspirations",
    "migrate",
    "sample_parent",
    "seed_member",
    "weighted_choice",
]