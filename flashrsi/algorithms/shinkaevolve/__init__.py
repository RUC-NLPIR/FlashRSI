"""ShinkaEvolve mechanism port: edit operators, novelty gate, island evolution.

Upstream: https://github.com/SakanaAI/ShinkaEvolve
Reviewed revision: ac57460c52b1a8311c818b87c7ab41d9e5b62d31
Paper: https://arxiv.org/abs/2509.19349
This uses FlashRSI's generic snapshots and rollouts, not Shinka's database and
campaign driver. One Worker model runs per experiment, so operators follow the
paper's fixed AIME edit probabilities (Appendix B.2: diff/full/cross =
0.6/0.3/0.1) by default; operator_sampling: bandit restores the UCB1 operator
bandit as an opt-in extension. Novelty is cosine similarity over lexical
feature vectors, standing in for embedding cosine. The deliberate differences
are listed in docs/shinkaevolve.md.
"""

from __future__ import annotations

import random
from contextlib import ExitStack
from statistics import mean

from flashrsi.algorithms import _replies
from flashrsi.algorithms.shinkaevolve import _prompts as prompts
from flashrsi.algorithms.shinkaevolve._bandit import OperatorBandit
from flashrsi.algorithms.shinkaevolve._novelty import judge_evidence, nearest_member
from flashrsi.algorithms.shinkaevolve._population import (
    archive_add,
    inspirations,
    migrate,
    sample_parent,
    seed_member,
    weighted_choice,
)
from flashrsi.core import Algorithm, Snapshot
from flashrsi.core.snapshot import discard_runtime_files

# Paper Appendix B.2 (AIME): patch types diff/full/cross at 0.6/0.3/0.1.
EDIT_PROBS = {"diff": 0.6, "full": 0.3, "cross": 0.1}


class ShinkaEvolve(Algorithm):
    """Island populations evolve under sampled operators and a novelty gate.

    Every proposal is screened for novelty against its island before any
    evaluation is spent on it. Evaluated candidates join their island and
    compete for a seat in the shared archive. Islands exchange members, but
    keep their own meta-scratchpads. The highest saved train mean wins.
    """

    name = "shinkaevolve"
    description = (
        "Evolve harnesses with sampled operators, novelty rejection, and islands."
    )
    evolve_scope = {"*"}
    observation_scope = {"*"}
    _defaults = {
        "max_steps": 10,
        "num_islands": 2,
        "archive_size": 40,
        "parent_sampling": "weighted",
        "parent_selection_lambda": 10.0,
        "exploitation_alpha": 1.0,
        "operator_sampling": "fixed",
        "num_top_k_inspirations": 1,
        "num_archive_inspirations": 1,
        "elite_selection_ratio": 0.3,
        "migration_interval": 10,
        "migration_rate": 0.1,
        "island_elitism": True,
        "novelty_threshold": 0.95,
        "novelty_judge": False,
        "bandit_epsilon": 0.2,
        "bandit_c": 1.0,
        "eval_samples": 1,
        "scratchpad_every": 0,
        "seed": 42,
        "max_evidence_chars": 24000,
    }
    _ranges = {
        "max_steps": (int, 1),
        "num_islands": (int, 1),
        "archive_size": (int, 1),
        "parent_sampling": ("weighted", "power_law", "uniform", "best"),
        "parent_selection_lambda": (float, 0),
        "exploitation_alpha": (float, 0),
        "operator_sampling": ("fixed", "bandit"),
        "num_top_k_inspirations": (int, 0),
        "num_archive_inspirations": (int, 0),
        "elite_selection_ratio": (float, 0),
        "migration_interval": (int, 0),
        "migration_rate": (float, 0),
        "island_elitism": bool,
        "novelty_threshold": (float, 0),
        "novelty_judge": bool,
        "bandit_epsilon": (float, 0),
        "bandit_c": (float, 0),
        "eval_samples": (int, 1),
        "scratchpad_every": (int, 0),
        "seed": int,
        "max_evidence_chars": (int, 1),
    }

    async def evolve(self) -> Snapshot:
        current, train = self.target.snapshot, self.benchmark.train
        rng = random.Random(self.config.seed)
        seed_score, scores, trials = await self._measure(
            current, train, "baseline", self.config.eval_samples
        )
        seed = seed_member(current.id, seed_score, scores, len(trials))
        # Native objects stay native; member rows can go straight to prompts/logs.
        self._snapshots = {current.id: (current, trials)}
        # Upstream copies the seed into every island as its own row; each copy
        # carries its island's metadata so archive views stay island-local.
        seeds = [{**seed, "island": i} for i in range(self.config.num_islands)]
        self._members = list(seeds)
        self._islands = [[member] for member in seeds]
        self._archive = []
        for member in seeds:
            archive_add(self._archive, member, self.config.archive_size)
        self._declined = []
        # Migration moves members, but leaves completed evaluations at their origin.
        evaluations = [[] for _ in seeds]
        self._scratchpads = [[] for _ in range(self.config.num_islands)]
        scratchpads = [""] * self.config.num_islands
        bandit = (
            OperatorBandit(
                ("diff", "full", "cross"),
                rng,
                epsilon=self.config.bandit_epsilon,
                c=self.config.bandit_c,
            )
            if self.config.operator_sampling == "bandit"
            else None
        )

        for step in range(self.config.max_steps):
            interval = self.config.migration_interval
            if interval and step and step % interval == 0:
                moves = migrate(
                    self._islands,
                    rng,
                    self.config.migration_rate,
                    self.config.island_elitism,
                )
                if moves:
                    self._record("migration", {"step": step, "moves": moves})
            island_idx = rng.randrange(self.config.num_islands)
            island = self._islands[island_idx]
            parent = sample_parent(
                island,
                self.config.parent_sampling,
                rng,
                lam=self.config.parent_selection_lambda,
                alpha=self.config.exploitation_alpha,
                archive=self._archive,
            )
            ideas = inspirations(
                self._archive,
                parent,
                rng,
                self.config.num_top_k_inspirations,
                self.config.num_archive_inspirations,
                self.config.elite_selection_ratio,
                best=max(self._members, key=lambda m: m["score"]),
            )
            # Crossover needs a donor; without inspirations the arm is unavailable.
            available = ["diff", "full"] + (["cross"] if ideas else [])
            if bandit is not None:
                operator = bandit.select(available)
            else:
                # Paper Appendix B.2 probabilities, renormalized when cross is
                # unavailable, exactly as upstream's PromptSampler does.
                operator = available[
                    weighted_choice(rng, [EDIT_PROBS[op] for op in available])
                ]
            donor = rng.choice(ideas) if operator == "cross" else None
            baseline = max(parent["score"], seed_score)
            candidate, account, problem = await self._propose(
                parent, donor, ideas, operator, island_idx, scratchpads[island_idx]
            )
            if candidate is None:
                if bandit is not None:
                    bandit.update(operator, 0.0, baseline)
                self._reject(
                    step,
                    "decline",
                    parent,
                    donor,
                    operator,
                    island_idx,
                    problem=problem,
                )
                continue

            novelty = await self._screen(candidate, island)
            if "problem" in novelty:
                if bandit is not None:
                    bandit.update(operator, 0.0, baseline)
                self._reject(
                    step,
                    "novelty_reject",
                    parent,
                    donor,
                    operator,
                    island_idx,
                    **novelty,
                )
                continue

            score, scores, trials = await self._measure(
                candidate, train, "candidate", self.config.eval_samples
            )
            member = {
                "snapshot_id": candidate.id,
                "parent_id": parent["snapshot_id"],
                "donor_id": donor["snapshot_id"] if donor else None,
                "account": account,
                "per_task": scores,
                "score": score,
                "samples": len(trials),
                "island": island_idx,
                "generation": parent["generation"] + 1,
                "operator": operator,
                "offspring": 0,
                **novelty,
            }
            parent["offspring"] += 1
            self._snapshots[candidate.id] = (candidate, trials)
            self._members.append(member)
            island.append(member)
            archived = archive_add(self._archive, member, self.config.archive_size)
            if bandit is not None:
                bandit.update(operator, member["score"], baseline)
            decision = {
                "kind": "evaluate",
                "step": step,
                "archived": archived,
                **member,
            }
            self._record("decision", decision)
            local = evaluations[island_idx]
            local.append(decision)

            every = self.config.scratchpad_every
            if every and len(local) % every == 0:
                evidence = self._island_archive(island_idx) or reversed(local[-every:])
                reply = await self.worker.ask(
                    prompts.SCRATCHPAD.format(
                        archive=self._evidence(evidence),
                        scratchpad=scratchpads[island_idx] or "(empty)",
                    )
                )
                scratchpads[island_idx] = _replies.tagged(reply, "SCRATCHPAD").strip()
                self._scratchpads[island_idx].append(
                    {
                        "step": step,
                        "island": island_idx,
                        "island_evaluations": len(local),
                        "scratchpad": scratchpads[island_idx],
                    }
                )
                self._record("scratchpad", self._scratchpads[island_idx][-1])

        best = max(self._members, key=lambda m: m["score"])
        return self._promote(
            current,
            self._snapshots[best["snapshot_id"]][0],
            score=best["score"],
            archive=self._archive,
            island_evaluations=[len(local) for local in evaluations],
            islands=[[m["snapshot_id"] for m in island] for island in self._islands],
            operator_sampling=self.config.operator_sampling,
            bandit=bandit.state() if bandit is not None else None,
            scratchpads=[
                record for per_island in self._scratchpads for record in per_island
            ],
            declined_designs=self._declined,
        )

    def _island_archive(self, island_idx: int) -> list[dict]:
        """The archive as one island sees it, most recent first."""
        return [m for m in reversed(self._archive) if m["island"] == island_idx]

    def _reject(self, step, kind, parent, donor, operator, island_idx, **extra):
        """Record an unevaluated proposal; it still consumed one attempt."""
        details = {
            "kind": kind,
            "step": step,
            "accepted": False,
            "island": island_idx,
            "operator": operator,
            "parent_id": parent["snapshot_id"],
            "donor_id": donor["snapshot_id"] if donor else None,
            **extra,
        }
        self._declined.append(details)
        self._record("decision", details)

    async def _screen(self, candidate, island):
        similarity, nearest = nearest_member(
            candidate, [self._snapshots[m["snapshot_id"]][0] for m in island]
        )
        result = {
            "max_similarity": similarity,
            "nearest_id": nearest.id,
            "judge_called": False,
            "judge_verdict": None,
            "evidence_chars": 0,
        }
        if similarity <= self.config.novelty_threshold:
            return result
        if not self.config.novelty_judge:
            return {**result, "problem": "above threshold, judge disabled"}
        evidence = judge_evidence(
            nearest, candidate, self.config.max_evidence_chars, self._runtime_secrets()
        )
        if not evidence:
            return {**result, "problem": "insufficient evidence"}
        reply = await self.worker.ask(prompts.JUDGE.format(evidence=evidence))
        verdict = prompts.verdict(reply)
        result.update(
            judge_called=True, judge_verdict=verdict, evidence_chars=len(evidence)
        )
        if verdict != "NOVEL":
            result["problem"] = (
                "invalid judge reply" if verdict == "invalid" else "not novel"
            )
        return result

    async def _measure(self, snapshot, tasks, label, samples):
        """Repeat framework evaluations; keep their native Results for evidence."""
        trials = [
            await self._evaluate(snapshot, tasks, label=label) for _ in range(samples)
        ]
        if any(not 0 <= score <= 1 for r in trials for score in r.per_task.values()):
            raise ValueError("ShinkaEvolve requires primary metric scores in [0, 1]")
        # Averaging rounded rollout means can turn a tie into a positive reward.
        score = mean(value for trial in trials for value in trial.per_task.values())
        per_task = {t: mean(r.per_task[t] for r in trials) for t in trials[0].per_task}
        return score, per_task, trials

    async def _propose(self, parent, donor, ideas, operator, island_idx, scratchpad):
        primary, trials = self._snapshots[parent["snapshot_id"]]
        working = self._run_dir / "working" if self._run_dir else None
        with primary.check_out(working_dir=working) as directory:
            # The donor checkout travels with the edit directory and disappears
            # before commit. Snapshot handles bytes and permissions.
            with ExitStack() as sources:
                merge = []
                if donor is not None:
                    donor_snapshot = self._snapshots[donor["snapshot_id"]][0]
                    path = sources.enter_context(
                        donor_snapshot.check_out(working_dir=directory)
                    )
                    merge.append(
                        {
                            "role": "donor",
                            "snapshot_id": donor_snapshot.id,
                            "directory": str(path.relative_to(directory)),
                        }
                    )
                reply = await self.worker.edit(
                    directory,
                    prompts.EDIT.format(
                        operation=operator,
                        island=island_idx,
                        generation=parent["generation"],
                        parent=self._evidence([parent]),
                        traces=self._evidence(
                            {"trial": i, **self._trajectory_evidence(t)}
                            for i, results in enumerate(trials)
                            for t in results
                        ),
                        inspirations=self._evidence(ideas),
                        merge=self._evidence(merge),
                        archive=self._evidence(self._island_archive(island_idx)),
                        scratchpad=scratchpad or "(empty)",
                        rules=self._evidence([dict(self.target.component_rules)]),
                    ),
                )
            discard_runtime_files(directory)
            try:
                candidate = self._commit(primary, directory)
                if not primary.changed_paths(candidate):
                    raise ValueError("the harness was left unchanged")
                if any(
                    not snapshot.changed_paths(candidate)
                    for snapshot, _ in self._snapshots.values()
                ):
                    raise ValueError("duplicate evaluated harness")
            except ValueError as error:
                return None, "", str(error)
        return candidate, _replies.tagged(reply, "DESIGN").strip(), None

    def _check(self):
        if not self.benchmark.train:
            raise ValueError("ShinkaEvolve requires a non-empty train split")
        ids = [task.task_id for task in self.benchmark.train]
        if len(ids) != len(set(ids)):
            raise ValueError("ShinkaEvolve requires unique train task_id values")
        if self.worker.config.get("type", "agent") != "agent":
            raise ValueError(
                "ShinkaEvolve requires algorithm.worker.type: agent for directory edits"
            )
        if self.config.parent_selection_lambda == 0:
            raise ValueError("parent_selection_lambda must be greater than 0")
        for key in ("migration_rate", "bandit_epsilon", "elite_selection_ratio"):
            if self.config[key] > 1:
                raise ValueError(f"{key} must be at most 1")


__all__ = ["ShinkaEvolve"]
