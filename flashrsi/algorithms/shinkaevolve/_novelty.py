"""Cosine novelty gate over lexical feature vectors, before any evaluation.

ShinkaEvolve embeds each program with an embedding model (the paper uses
text-embedding-3-small) and rejects a proposal whose cosine similarity to its
island exceeds a threshold. FlashRSI ships no embedding model and adds no
dependency for one, so this port embeds text as TF-IDF weighted token
unigram+bigram vectors and applies the same cosine rule: the candidate and the
island members form one corpus, idf downweights tokens every member shares
(fixed scaffolding), and each vector is L2-normalized before the dot product.
This is a lexical approximation of embedding cosine, not semantic similarity;
docs/shinkaevolve.md discloses the deviation.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from collections.abc import Iterable


def tokens(text: str) -> list[str]:
    return re.findall(r"[a-z0-9_]+", text.lower())


def features(text: str) -> Counter:
    """Token unigrams and adjacent bigrams; bigrams keep word order visible."""
    words = tokens(text)
    counts = Counter(words)
    counts.update(f"{a} {b}" for a, b in zip(words, words[1:]))
    return counts


def _vectors(counts: list[Counter]) -> list[dict[str, float]]:
    n = len(counts)
    df: Counter = Counter()
    for c in counts:
        df.update(c.keys())
    # Smooth idf is always positive, so shared tokens keep a nonzero weight.
    idf = {term: math.log((1 + n) / (1 + d)) + 1.0 for term, d in df.items()}
    vectors = []
    for c in counts:
        v = {term: tf * idf[term] for term, tf in c.items()}
        norm = math.sqrt(sum(w * w for w in v.values()))
        vectors.append({t: w / norm for t, w in v.items()} if norm else {})
    return vectors


def _cosine(a: dict[str, float], b: dict[str, float]) -> float:
    if len(a) > len(b):
        a, b = b, a
    return max(0.0, min(1.0, sum(w * b.get(t, 0.0) for t, w in a.items())))


def similarity(candidate: str, member: str) -> float:
    """Cosine similarity of two texts' TF-IDF feature vectors, in [0, 1].

    Identical feature multisets score exactly 1.0; disjoint features score 0.
    Empty token streams carry no evidence either way and score 0.
    """
    ca, cb = features(candidate), features(member)
    if not ca or not cb:
        return 0.0
    if ca == cb:
        return 1.0
    va, vb = _vectors([ca, cb])
    return _cosine(va, vb)


def max_similarity(
    candidate: str, members: Iterable[str]
) -> tuple[float, int | None]:
    """The highest member similarity and that member's index, or (0.0, None).

    idf is computed over the whole island corpus plus the candidate, so tokens
    shared by every member weigh less than tokens unique to one of them.
    """
    texts = list(members)
    if not texts:
        return 0.0, None
    counts = [features(t) for t in texts]
    cand = features(candidate)
    if not cand:
        return 0.0, None
    vectors = _vectors([*counts, cand])
    best, index = 0.0, None
    for i, member in enumerate(counts):
        value = 1.0 if member == cand else _cosine(vectors[-1], vectors[i])
        if value > best:
            best, index = value, i
    return best, index


__all__ = ["features", "max_similarity", "similarity", "tokens"]