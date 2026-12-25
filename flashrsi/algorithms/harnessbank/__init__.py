"""Gated Semantic MAP-Elites, adapted from arXiv:2607.13683v1, Algorithm 1."""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from statistics import NormalDist, mean, stdev

from flashrsi.core import Algorithm, Snapshot

CAUSES = ("planning", "retrieval", "tool_use", "verification", "format")
Cell = tuple[str, str]


@dataclass(frozen=True)
class Elite:
    snapshot: Snapshot
    scores: tuple[float, ...]
    evidence: str
    cell: Cell | None = None
    path: str = ""

    @property
    def score(self):
        return mean(self.scores)


def _paired(scores, reference, cutoff):
    differences = [x - y for x, y in zip(scores, reference, strict=True)]
    se = stdev(differences) / math.sqrt(len(differences))
    gain = mean(differences)
    return {
        "differences": differences,
        "se": se,
        "gain": gain,
        "cutoff": cutoff,
        "passed": gain > 0 and gain >= cutoff * se,
    }


def _object(reply):
    if not isinstance(reply, str):
        return {}
    text = reply.strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if len(lines) >= 3 and lines[-1].strip() == "```":
            text = "\n".join(lines[1:-1]).strip()
    try:
        value = json.loads(text)
    except ValueError:
        decoder = json.JSONDecoder()
        for idx, ch in enumerate(text):
            if ch == "{":
                try:
                    value, _ = decoder.raw_decode(text, idx)
                except ValueError:
                    continue
                if isinstance(value, dict):
                    return value
        return {}
    return value if isinstance(value, dict) else {}


class HarnessBank(Algorithm):
    name = "harnessbank"
    description = (
        "Recombine pathology-specific harness elites after paired train checks."
    )
    evolve_scope = observation_scope = {"prompt"}
    _defaults = {
        "instructions_only": True,
        "max_steps": 3,
        "candidates": 2,
        "patience": 2,
        "screen_size": 3,
        "confirm_samples": 3,
        "max_rollouts": 600,
        "retries": 2,
        "max_evidence_chars": 12000,
    }
    _ranges = {
        "instructions_only": bool,
        "max_steps": (int, 1),
        "candidates": (int, 1),
        "patience": (int, 1),
        "screen_size": (int, 1),
        "confirm_samples": (int, 1),
        "max_rollouts": (int, 1),
        "retries": (int, 0),
        "max_evidence_chars": (int, 1),
    }

    def _check(self):
        if self.target is self.worker:
            raise ValueError(
                "HarnessBank needs independent Worker and Target instances"
            )
        self.train = tuple(self.benchmark.train)
        if len(self.train) < 2 or not self.evolve_scope:
            raise ValueError(
                "HarnessBank needs two train tasks and a MiniAgent system instruction"
            )
        ids = {t.task_id for t in self.train}
        if len(ids) != len(self.train):
            raise ValueError("HarnessBank requires unique train IDs")
        if len({t.question.strip() for t in self.train}) != len(self.train):
            raise ValueError("HarnessBank requires distinct train questions")
        from flashrsi.agents.miniagent import MiniAgent

        if type(self.target) is not MiniAgent or not self.config.instructions_only:
            raise ValueError("HarnessBank supports only MiniAgent instructions")
        self.path = self._instruction_path()
        # Fix the comparison budget before seeing any scores. Keep the v1
        # normal approximation, with a Bonferroni adjustment across slots.
        slots = self.config.max_steps * self.config.candidates
        self.cutoff = max(1.96, -NormalDist().inv_cdf(0.025 / slots))
        if self.config.retries > 2:
            raise ValueError("HarnessBank allows at most two retries")
        self.full_cost = len(self.train) * self.config.confirm_samples
        if self.config.max_rollouts < self.full_cost:
            raise ValueError("max_rollouts cannot cover the baseline")
        self.spent = 0
        self.bank: dict[Cell, Elite] = {}
        self.started = False

    async def _trial(self, snapshot, tasks, label):
        # Reserve before dispatch. Never replay successful rows or silently turn
        # infrastructure errors into evidence against the reference harness.
        pending = tasks
        rows = {}
        for attempt in range(self.config.retries + 1):
            if self.spent + len(pending) > self.config.max_rollouts:
                return None
            self.spent += len(pending)
            self._record(
                "reservation",
                dict(
                    snapshot_id=snapshot.id,
                    phase=label,
                    attempt=attempt,
                    tasks=[t.task_id for t in pending],
                    spent=self.spent,
                ),
            )
            results = await self._evaluate(snapshot, pending, label=label)
            for row in results:
                versions = [
                    m.get("snapshot_id")
                    for m in row.messages
                    if m.get("type") == "RunConfig"
                ]
                if row.status == "finished" and versions != [snapshot.id]:
                    raise ValueError("wrong snapshot in rollout")
                if row.status == "finished":
                    rows[row.task.task_id] = row
            pending = tuple(t for t in pending if t.task_id not in rows)
            if not pending:
                return tuple(rows[t.task_id] for t in tasks)
        return None

    def _active(self, expected, row):
        systems = [m.get("content") for m in row.messages if m.get("role") == "system"]
        if (
            len(systems) != 1
            or systems[0] not in expected
            or any(m.get("type") == "ResourceActivated" for m in row.messages)
        ):
            return False
        # The first baseline pass fixes each task's workspace mode. Require
        # the same mode on every subsequent reference and candidate attempt.
        editing = systems[0] == expected[1]
        return self._editing.setdefault(row.task.task_id, editing) == editing

    async def _confirm(self, snapshot, cell=None, path=""):
        if self.spent + self.full_cost > self.config.max_rollouts:
            return None
        metric = self.benchmark.primary_metric
        expected = (
            self.target.system_instruction(snapshot),
            self.target.system_instruction(snapshot, editing=True),
        )
        samples, active = [], []
        evidence = []
        for _ in range(self.config.confirm_samples):
            rows = await self._trial(
                snapshot, self.train, "confirm" if cell else "baseline"
            )
            if rows is None:
                return None
            samples.append([r.metrics[metric] for r in rows])
            active.append([r.task.task_id for r in rows if self._active(expected, r)])
            if not evidence:
                evidence = list(rows)
            else:
                evidence = [
                    min(pair, key=lambda r: r.metrics[metric])
                    for pair in zip(evidence, rows, strict=True)
                ]
        scores = tuple(map(mean, zip(*samples, strict=True)))
        count = sum(map(len, active))
        self._record(
            "measurement",
            dict(
                snapshot_id=snapshot.id,
                scores=scores,
                active=active,
                coverage=count / self.full_cost,
                version_score=mean(scores),
                eligible=count == self.full_cost,
            ),
        )
        if count != self.full_cost:
            return None
        evidence.sort(key=lambda r: r.metrics[metric])
        traces = self._evidence(self._diagnostic_row(r) for r in evidence)
        return Elite(snapshot, scores, traces, cell, path)

    def _diagnostic_row(self, row):
        # The runtime can append private skills to its system instructions.
        trace = self._trajectory_evidence(row)
        trace["messages"] = [
            m for m in trace["messages"] if m.get("role") not in ("system", "developer")
        ]
        trace["task"] = {"question": row.task.question}
        return trace

    async def _design(self, parent, files, previous):
        diagnosis = _object(
            await self.worker.ask(
                f"Diagnose one failure of the current harness. Return JSON with path from {list(files)}, "
                f"why from {CAUSES}, and a nonempty explanation. Avoid repeating {previous}. "
                f"Lowest scoring train traces first:\n{parent.evidence}"
            )
        )
        path, why, reason = (diagnosis.get(k) for k in ("path", "why", "explanation"))
        if (
            not isinstance(path, str)
            or path not in files
            or why not in CAUSES
            or not isinstance(reason, str)
            or not reason.strip()
        ):
            return None
        cell = (parent.snapshot.files[path].component, why)
        previous.append((path, why))
        reply = await self.worker.ask(
            f"Repair {why} in {path}: {reason}. Generalize beyond these tasks. "
            'Return only JSON {"content": "complete replacement file"}.\n' + files[path]
        )
        return cell, path, _object(reply).get("content")

    async def _stack(self, parent, donor, files):
        path = donor.path
        source = donor.snapshot.files[path].content.decode()
        reply = await self.worker.ask(
            f"Combine the champion repair {parent.cell} with {donor.cell} in {path}. "
            'Preserve both capabilities. Return only JSON {"content": "complete replacement file"}.\n'
            f"Champion file:\n{files[path]}\nDonor file:\n{source}"
        )
        return donor.cell, path, _object(reply).get("content")

    async def _assess(self, parent, proposal, donor, step, best):
        if not proposal:
            self._record(
                "decision",
                dict(kind="skip", step=step, reason="invalid diagnosis"),
            )
            return None
        cell, path, content = proposal
        record = dict(
            kind="admit",
            step=step,
            parent_id=parent.snapshot.id,
            cell=cell,
            path=path,
            donor_id=donor.snapshot.id if donor else None,
            accepted=False,
        )

        def reject(reason):
            self._record("decision", {**record, "reason": reason})

        if not isinstance(content, str) or not content.strip():
            return reject("invalid content")
        try:
            candidate = self._candidate(parent.snapshot, {path: content})
        except ValueError:
            return reject("invalid edit")
        record["candidate_id"] = candidate.id
        if set(parent.snapshot.changed_paths(candidate)) != {path}:
            return reject("unexpected diff")
        instruction = self.target.system_instruction(candidate)
        if instruction in self.instructions:
            return reject("duplicate")
        self.instructions.add(instruction)
        self.seen.append(candidate)
        screen = await self._trial(candidate, self.anchors, "screen")
        if screen is None:
            return reject("incomplete screen")
        record["screen_score"] = mean(
            r.metrics[self.benchmark.primary_metric] for r in screen
        )
        if record["screen_score"] < self.floor:
            return reject("screen")
        child = await self._confirm(candidate, cell, path)
        if child is None:
            return reject("incomplete or inactive")
        incumbent = self.bank.get(cell, self.seed)
        record.update(
            score=child.score,
            incumbent_id=incumbent.snapshot.id,
            baseline=_paired(child.scores, self.seed.scores, self.cutoff),
            champion_id=best.snapshot.id,
            champion=_paired(child.scores, best.scores, self.cutoff),
            replacement=_paired(child.scores, incumbent.scores, self.cutoff),
        )
        if (
            child.score <= incumbent.score
            or not record["baseline"]["passed"]
            or not record["replacement"]["passed"]
        ):
            return reject("paired gate")
        # A specialist can earn a cell without displacing the champion.
        # A higher point estimate alone must never change the search parent.
        record["new_champion"] = (
            child.score > best.score and record["champion"]["passed"]
        )
        self.bank[cell] = child
        self._record("decision", {**record, "accepted": True})
        return child if record["new_champion"] else best

    async def evolve(self) -> Snapshot:
        if self.started:
            raise RuntimeError("start a fresh HarnessBank run for a new budget")
        self.started = True
        root = self.target.snapshot
        self._editing = {}
        self.seen = [root]
        self.instructions = {self.target.system_instruction(root)}
        self.seed = best = await self._confirm(root)
        if best is None:
            raise RuntimeError("incomplete HarnessBank baseline")
        # Prefer uncertain tasks, with stable train order breaking variance ties.
        order = sorted(range(len(self.train)), key=lambda i: abs(best.scores[i] - 0.5))
        indices = order[: self.config.screen_size]
        self.anchors = tuple(self.train[i] for i in indices)
        values = [best.scores[i] for i in indices]
        variance = sum(max(0, v * (1 - v)) for v in values)
        self.floor = mean(values) - 1.5 * math.sqrt(variance) / len(values)
        self._record(
            "anchors",
            dict(
                tasks=[t.task_id for t in self.anchors],
                floor=self.floor,
                train=[t.task_id for t in self.train],
            ),
        )
        stale = combinations = 0
        for step in range(self.config.max_steps):
            parent = best
            files = {self.path: self._read_text(parent.snapshot)[self.path]}
            donors = sorted(
                (
                    e
                    for e in self.bank.values()
                    if e.cell != parent.cell
                    and e.snapshot.files[e.path] != parent.snapshot.files[e.path]
                ),
                key=lambda e: -e.score,
            )
            previous = []
            changed = False
            for slot in range(self.config.candidates):
                if (
                    self.spent + len(self.anchors) + self.full_cost
                    > self.config.max_rollouts
                ):
                    break
                donor = (
                    donors[combinations % len(donors)] if donors and slot == 0 else None
                )
                if donor:
                    combinations += 1
                proposal = (
                    await self._stack(parent, donor, files)
                    if donor
                    else await self._design(parent, files, previous)
                )
                selected = await self._assess(parent, proposal, donor, step, best)
                if selected is not None:
                    changed = True
                    best = selected
            stale = 0 if changed else stale + 1
            if (
                stale >= self.config.patience
                or self.spent + len(self.anchors) + self.full_cost
                > self.config.max_rollouts
            ):
                break
        return self._promote(
            root,
            best.snapshot,
            score=best.score,
            rollouts=self.spent,
            archive=[
                dict(cell=e.cell, snapshot_id=e.snapshot.id, score=e.score)
                for e in self.bank.values()
            ],
        )
