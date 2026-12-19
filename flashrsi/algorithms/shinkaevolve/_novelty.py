"""Path-balanced lexical approximation of ShinkaEvolve's embedding gate.

Reference: https://github.com/SakanaAI/ShinkaEvolve at
ac57460c52b1a8311c818b87c7ab41d9e5b62d31. Each varying path has one vote,
so a long inherited file cannot drown out a short change on another path.
"""

from __future__ import annotations

import json
import math
import re
from collections import Counter
from collections.abc import Iterable
from os.path import commonprefix

from flashrsi.core import Snapshot
from flashrsi.core.snapshot import SnapshotFile


def features(text: str) -> Counter:
    """Keep Han characters, Unicode identifiers, operators and adjacent pairs."""
    text = re.sub(r"([\u3400-\u9fff\U00020000-\U000323af])", r" \1 ", text.lower())
    words = re.findall(r"\w+|[-+*/%<>=!&|^:]=|[^\w\s]", text)
    counts = Counter(words)
    counts.update(f"{a} {b}" for a, b in zip(words, words[1:]))
    return counts


def _vectors(counts: list[Counter]) -> list[dict[str, float]]:
    n = len(counts)
    df: Counter = Counter()
    for c in counts:
        df.update(c.keys())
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


def _text_scores(candidate: str, members: Iterable[str]) -> list[float]:
    counts = [features(candidate), *(features(text) for text in members)]
    proposal, *others = _vectors(counts)
    return [1.0 if proposal == other else _cosine(proposal, other) for other in others]


def max_similarity(candidate: str, members: Iterable[str]) -> tuple[float, int | None]:
    """Nearest text in one corpus, breaking ties in island order."""
    scores = _text_scores(candidate, members)
    if not scores:
        return 0.0, None
    best = max(scores)
    return best, scores.index(best)


def similarity(candidate: str, member: str) -> float:
    return max_similarity(candidate, [member])[0]


def _text(entry: SnapshotFile | None) -> str | None:
    if entry is None or b"\x00" in entry.content:
        return None
    try:
        return entry.content.decode("utf-8")
    except UnicodeDecodeError:
        return None


def file_scores(
    candidate: SnapshotFile | None, members: list[SnapshotFile | None]
) -> list[float]:
    """Missing and binary files match only by exact state, including permissions."""
    scores = [float(candidate == member) for member in members]
    text = _text(candidate)
    if text is None:
        return scores
    comparable = {}
    for i, member in enumerate(members):
        if member is None or (member.component, member.executable) != (
            candidate.component,
            candidate.executable,
        ):
            continue
        content = _text(member)
        if content is not None:
            comparable[i] = content
    for i, value in zip(comparable, _text_scores(text, comparable.values())):
        scores[i] = value
    return scores


def nearest_member(
    candidate: Snapshot, members: list[Snapshot]
) -> tuple[float, Snapshot]:
    """Compare the union of varying paths, including both sides of a crossover."""
    paths = sorted({p for member in members for p in member.changed_paths(candidate)})
    totals = [0.0] * len(members)
    for path in paths:
        scores = file_scores(
            candidate.files.get(path), [m.files.get(path) for m in members]
        )
        for i, score in enumerate(scores):
            totals[i] += score
    # Every island has a seed and exact duplicates were already declined.
    best = max(totals)
    return best / len(paths), members[totals.index(best)]


def _excerpt(text: str, start: int, budget: int) -> str:
    if len(text) <= budget:
        return text
    # Reserve both omission markers before centering on the first unequal character.
    width = budget - 2
    left = max(0, min(start - width // 2, len(text) - width))
    right = left + width
    return ("…" if left else "") + text[left:right] + ("…" if right < len(text) else "")


def judge_evidence(
    existing: Snapshot, proposed: Snapshot, limit: int, secrets: list[str]
) -> str:
    """Give the Judge paired excerpts from actual differences within a single cap."""
    paths = existing.changed_paths(proposed)
    sections = []
    remaining = limit
    for path in paths:
        old = _text(existing.files.get(path)) if path in existing.files else "[missing]"
        new = _text(proposed.files.get(path)) if path in proposed.files else "[missing]"
        if old is None or new is None or old == new:
            continue
        if any(s in path or s in old or s in new for s in secrets):
            continue
        header = f"PATH {json.dumps(path, ensure_ascii=False)}\nEXISTING MEMBER:\n"
        divider = "\nPROPOSED EDIT:\n"
        # Include the possible separator and notice for unshown paths.
        room = (
            remaining - len(header) - len(divider) - (2 if len(paths) > 1 else 0)
        ) // 2
        if room < 8:
            continue
        offset = len(commonprefix([old, new]))
        before = _excerpt(old, offset, room)
        after = _excerpt(new, offset, room)
        if before == after:
            continue
        section = header + before + divider + after
        sections.append(section)
        remaining -= len(section) + 1
    if not sections:
        return ""
    if len(sections) < len(paths):
        sections.append("…")
    return "\n".join(sections)
