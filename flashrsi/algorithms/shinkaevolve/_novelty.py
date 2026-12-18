"""Lexical novelty gate: self-normalized BM25Plus similarity against an island.

ShinkaEvolve rejects a proposal whose embedding cosine similarity to its island
exceeds a threshold, before any evaluation is spent on it. FlashRSI ships no
embedding model, so this port compares token statistics instead: the candidate
is the query, each island member a document, and the score is normalized by the
candidate's score against itself. BM25Plus is used because its idf is always
positive, so the ratio stays meaningful on the tiny corpora an island holds.
"""

from __future__ import annotations

import re
from collections.abc import Iterable

from rank_bm25 import BM25Plus


def tokens(text: str) -> list[str]:
    return re.findall(r"[a-z0-9_]+", text.lower())


def similarity(candidate: str, member: str) -> float:
    """One member's share of the candidate's own BM25Plus mass, in [0, 1].

    An identical member scores exactly 1.0; a member with no shared tokens
    scores 0. Empty token streams carry no evidence either way and score 0.
    """
    query, document = tokens(candidate), tokens(member)
    if not query or not document:
        return 0.0
    # delta=0 drops BM25Plus's per-term floor, so a member sharing no tokens
    # scores 0 instead of a constant share of the candidate's own mass.
    scores = BM25Plus([document, query], delta=0.0).get_scores(query)
    if scores[1] <= 0:
        return 0.0
    return float(max(0.0, min(1.0, scores[0] / scores[1])))


def max_similarity(
    candidate: str, members: Iterable[str]
) -> tuple[float, int | None]:
    """The highest member similarity and that member's index, or (0.0, None)."""
    best, index = 0.0, None
    for i, member in enumerate(members):
        value = similarity(candidate, member)
        if value > best:
            best, index = value, i
    return best, index


__all__ = ["max_similarity", "similarity", "tokens"]