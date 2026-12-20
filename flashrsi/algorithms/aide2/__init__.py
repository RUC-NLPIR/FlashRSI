"""AIDE² outer loop, paper-based: https://arxiv.org/abs/2609.26457v1, Algorithm 1.

Original AIDE reference only: https://github.com/WecoAI/aideml
Commit: b39bb0e145e7785bcbc29e1b5d123f01d8f04c2c

Use fixed dev tasks, a code-only editing scope and bounded rewrite history.
The Target owns the inner search and chooses one submission per task. Public
feedback, private grading and enforcement of per-task compute budgets depend
on the integration. Repetition counts alone do not establish equal cost.
Local editing requires a trusted Worker. Its detached file view is not an OS
sandbox: untrusted execution requires an independently confined filesystem.
"""

from __future__ import annotations

import shutil
from difflib import unified_diff
from pathlib import Path
from statistics import mean
from tempfile import TemporaryDirectory

from flashrsi.algorithms.aide2 import _prompts as prompts
from flashrsi.algorithms.aide2._execution import error_outcome
from flashrsi.core import Algorithm, Snapshot
from flashrsi.core.snapshot import discard_runtime_files


class AIDE2(Algorithm):
    """A fixed Worker rewrites the best inner agent after each comparison.

    Only a strict gain in mean private grade across repeated dev runs moves the parent.
    """

    name = "aide2"
    description = "Rewrite the best harness code using repeated dev grades."
    evolve_scope = {"code"}
    observation_scope = {"*"}
    _defaults = {"max_steps": 2, "num_rollouts": 2, "max_evidence_chars": 16000}
    _ranges = {key: (int, 1) for key in _defaults}

    async def evolve(self) -> Snapshot:
        seed = best = self.target.snapshot
        dev = self.benchmark.dev
        baseline = best_grade = await self._grade(seed, dev, step=0)
        history = [{"step": 0, "candidate_id": seed.id, "grade": baseline}]

        for step in range(1, self.config.max_steps + 1):
            parent = best
            candidate, paths, failure = await self._propose(
                parent, best_grade, history, step
            )
            grade = None
            if failure is None:
                grade = await self._grade(candidate, dev, step=step, parent=parent)
                if grade is None:
                    failure = "candidate_runtime_error"
            accepted = grade is not None and grade > best_grade
            if accepted:
                best, best_grade = candidate, grade

            # Only these fields cross into the next prompt. Raw trajectories and
            # Worker accounts can contain private records or untrusted diagnostics.
            decision = {
                "step": step,
                "parent_id": parent.id,
                "candidate_id": candidate.id if candidate else None,
                "changed_paths": paths,
                "diff": _diff(parent, candidate, paths),
                "grade": grade,
                "accepted": accepted,
                "failure": failure,
            }
            history.append(decision)
            self._record("decision", {"kind": "proposal", **decision})

        return self._promote(seed, best, baseline_score=baseline, score=best_grade)

    async def _grade(self, snapshot, dev, *, step, parent=None):
        # Each call gets the exact same task set. Duplicating IDs in one batch
        # would collapse samples in Results.per_task.
        scores = []
        for repeat in range(1, self.config.num_rollouts + 1):
            results = await self._evaluate(snapshot, dev, label=f"dev-{step}-{repeat}")
            crashed = False
            for row in results:
                if row.status == "finished":
                    continue
                outcome = error_outcome(row, parent, snapshot)
                if outcome == "turn_limit":
                    continue
                if outcome == "candidate_runtime_error":
                    # Check the rest of this batch for infrastructure failures.
                    crashed = True
                    continue
                raise RuntimeError(
                    f"AIDE2 cannot grade step {step}, repeat {repeat}: "
                    f"task {row.task.task_id} failed"
                )
            self._record(
                "grade",
                {
                    "step": step,
                    "snapshot_id": snapshot.id,
                    "repeat": repeat,
                    "tasks": len(dev),
                    "score": None if crashed else results.score,
                    "cost_verified": False,
                },
            )
            if crashed:
                return None
            # Rounding each batch before averaging can break exact ties when
            # the same task scores are distributed differently across repeats.
            scores.extend(results.per_task.values())
        return mean(scores)

    async def _propose(self, parent, grade, history, step):
        prompt = prompts.PROPOSE.format(
            step=step,
            parent=parent.id,
            grade=grade,
            code=parent.component_rules["code"],
            history=self._evidence(reversed(history)),
        )
        working = self._run_dir / "working" if self._run_dir else None
        # Keep the runner's checkout in working/, but give the editor only a
        # detached copy. Neither its cwd nor its ancestors identify the run.
        with (
            parent.check_out(working_dir=working) as checkout,
            TemporaryDirectory(prefix="aide2-edit-") as temporary,
        ):
            root = Path(temporary).resolve()
            if self._run_dir and root.is_relative_to(self._run_dir.resolve()):
                raise RuntimeError(
                    "AIDE2 requires a temporary directory outside the run"
                )
            directory = shutil.copytree(checkout, root / "source")
            await self.worker.edit(directory, prompt)
            discard_runtime_files(directory)
            # _commit scans the contents. Filenames also reach the saved
            # Snapshot and the next prompt, before any log redaction.
            secrets = self._runtime_secrets()
            if any(key in p.name for p in directory.rglob("*") for key in secrets):
                return None, (), "credential_in_path"
            try:
                candidate = self._commit(parent, directory)
            except ValueError as error:
                # Never echo rejected content or filenames into the next prompt.
                self._record("invalid-edit", {"step": step, "reason": str(error)})
                return None, (), "invalid_edit"

        paths = parent.changed_paths(candidate)
        if not paths:
            return candidate, paths, "unchanged"
        if not any(entry.component == "code" for entry in candidate.files.values()):
            return candidate, paths, "missing_code"
        for path in paths:
            if path.endswith(".py") and path in candidate.files:
                try:
                    compile(
                        candidate.files[path].content, path, "exec", dont_inherit=True
                    )
                except SyntaxError:
                    return candidate, paths, "syntax_error"
        return candidate, paths, None

    def _check(self) -> None:
        if (
            self.worker is self.target
            or self.worker.config.get("type", "agent") != "agent"
        ):
            raise ValueError(
                "AIDE2 requires an independent algorithm.worker.type: agent"
            )
        if not any(f.component == "code" for f in self.target.snapshot.files.values()):
            raise ValueError("AIDE2 requires editable code files")
        dev = self.benchmark.dev
        if not dev:
            raise ValueError("AIDE2 requires a non-empty dev split")
        ids = {task.task_id for task in dev}
        if len(ids) != len(dev):
            raise ValueError("AIDE2 requires unique dev task IDs")
        if any(task.task_id in ids for task in self.benchmark.test):
            raise ValueError("AIDE2 dev and test task IDs overlap")


def _diff(parent, candidate, paths):
    """Extract a short description from the committed source, even for regressions."""
    lines = []
    for path in paths:
        before = parent.files.get(path)
        after = candidate.files.get(path)
        old = before.content if before else b""
        new = after.content if after else b""
        try:
            changes = unified_diff(
                old.decode().splitlines(), new.decode().splitlines(), path, path, n=0
            )
        except UnicodeDecodeError:
            changes = [f"{path}: binary change"]
        for line in changes:
            if len(lines) == 16:
                return "\n".join([*lines, "…"])
            lines.append(line[:200].rstrip() + ("…" if len(line) > 200 else ""))
    return "\n".join(lines)


__all__ = ["AIDE2"]
