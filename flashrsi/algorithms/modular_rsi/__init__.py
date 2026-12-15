"""ModularRSI: contrastive diagnosis, isolated module evolution, then integration.

Upstream: https://github.com/IQuestLab/ModularRSI
Commit: b5c72c36b0d08ff93f00ee202a8fbdebe849dfb9
Reference: src/harbor/agents/terminus_2_modular/self_evo/
This independently written port uses native harness files rather than
upstream's discoverable function library and task-aware runtime composer.
"""

from __future__ import annotations

import ast
import json
import random
from collections.abc import Mapping
from contextlib import ExitStack
from difflib import unified_diff
from pathlib import Path
from tempfile import TemporaryDirectory

from flashrsi.algorithms.modular_rsi import _execution, _mcp
from flashrsi.algorithms.modular_rsi import _prompts as prompts
from flashrsi.core import Algorithm, Snapshot
from flashrsi.core.snapshot import discard_runtime_files

MODULES = (
    "agent_loop",
    "tool_use",
    "observation_management",
    "context_management",
    "task_completion_detection",
)


def _json_reply(reply):
    # JSON strings may themselves contain code fences. Only remove the outer
    # wrapper, never search for the last fence inside the serialized payload.
    text = reply.strip()
    opening, newline, body = text.partition("\n")
    if newline and opening.strip() in ("```", "```json") and body.endswith("```"):
        text = body[:-3].strip()
    return json.loads(text)


def _nonlocal_self_calls(source):
    """Find calls a reviewer should trace to a base class or instance attribute."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        # A seed may need repair. Changed Python files already passed compile().
        return set()
    calls = set()
    for cls in tree.body:
        if not isinstance(cls, ast.ClassDef):
            continue
        methods = {
            node.name: node
            for node in cls.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        }
        for method in methods.values():
            for node in ast.walk(method):
                if (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and isinstance(node.func.value, ast.Name)
                    and node.func.value.id == "self"
                    and node.func.attr not in methods
                ):
                    calls.add(f"{cls.name}.{node.func.attr}")
    return calls


class ModularRSI(Algorithm):
    """Contrast repeated executions; evolve isolated module branches from one seed.

    Runtime/diff gates retain general executable changes rather than requiring
    a dev-score increase. Search uses the benchmark's training tasks.
    """

    name = "modular_rsi"
    description = "Contrastive, module-restricted harness self-improvement."
    evolve_scope = {"*"}
    _defaults = {
        "modules": {},
        "num_epochs": 3,
        "batch_size": 10,
        "num_rollouts": 3,
        "integration_epochs": 1,
        "validation_samples": 2,
        "edit_budget": 1,
        "success_threshold": 1.0,
        "seed": 42,
        "max_evidence_chars": 60000,
        "max_review_diff_chars": None,
    }
    _ranges = {
        "num_epochs": (int, 1),
        "batch_size": (int, 1),
        "num_rollouts": (int, 2),
        "integration_epochs": (int, 1),
        "validation_samples": (int, 1),
        "edit_budget": (int, 1),
        "success_threshold": float,
        "seed": int,
        "max_evidence_chars": (int, 1),
        "max_review_diff_chars": (int | None, 1),
    }

    async def evolve(self) -> Snapshot:
        seed = self.target.snapshot
        branches, histories = {}, {}
        rng = random.Random(self.config.seed)
        for module in self.config.modules:
            branches[module], histories[module] = await self._evolve_branch(
                seed, module, rng
            )

        history = [{"module": m, "changes": h} for m, h in histories.items()]
        merge_context = {
            "files": json.dumps(dict(self.config.modules)),
            "history": self._evidence(history),
        }
        combined = (
            await self._edit(
                seed,
                "integration",
                prompts.MERGE.format(**merge_context),
                review_context=prompts.MERGE_REVIEW.format(**merge_context),
                branches=branches,
            )
            or seed
        )
        # A failed merge can still supply evidence for a repair. Only a new
        # version needs a sample, and each refinement has already passed its own.
        validated = combined == seed or await self._execution_gate(
            combined, self._sample(self.benchmark.train, rng), "integration"
        )
        current, _ = await self._evolve_branch(
            combined, "integration", rng, history=history, branches=branches
        )
        if not validated and current == combined:
            current = seed
        return self._promote(
            seed, current, modules={m: s.id for m, s in branches.items()}
        )

    async def _evolve_branch(
        self, current, module, rng, *, history=None, branches=None
    ):
        """Each isolated module and the merged harness use the same batch search."""
        integration = module == "integration"
        epochs = (
            self.config.integration_epochs if integration else self.config.num_epochs
        )
        files = (
            dict(self.config.modules) if integration else self.config.modules[module]
        )
        history, memory = [] if history is None else history, {}
        for _ in range(epochs):
            tasks = list(self.benchmark.train)
            rng.shuffle(tasks)
            for start in range(0, len(tasks), self.config.batch_size):
                batch = tasks[start : start + self.config.batch_size]
                evidence = await self._contrast(current, batch, memory, module)
                context = {
                    "module": module,
                    "files": json.dumps(files),
                    "evidence": self._contrast_evidence(evidence),
                    "history": self._evidence(history),
                }
                if integration:
                    prompt = prompts.INTEGRATE.format(**context)
                    review_context = prompts.INTEGRATION_REVIEW.format(**context)
                else:
                    context["responsibility"] = prompts.RESPONSIBILITIES[module]
                    reply = await self.worker.ask(prompts.ANALYZE.format(**context))
                    findings = self._findings(reply, module, batch)
                    if not findings:
                        continue
                    context["findings"] = self._evidence(findings)
                    prompt = prompts.EDIT.format(**context)
                    review_context = prompts.BRANCH_REVIEW.format(**context)
                candidate = await self._propose(
                    current,
                    module,
                    prompt,
                    batch,
                    review_context,
                    rng,
                    branches=branches,
                )
                if candidate is not None:
                    if not integration:
                        history.append(
                            {
                                "parent_id": current.id,
                                "candidate_id": candidate.id,
                                "findings": findings,
                            }
                        )
                    current = candidate
        return current, history

    async def _contrast(self, snapshot, tasks, memory, module):
        rows = {
            task.task_id: {
                "task_id": task.task_id,
                "question": task.question,
                "successes": [],
                "failures": [],
            }
            for task in tasks
        }
        for _ in range(self.config.num_rollouts):
            try:
                results = await self._evaluate(snapshot, tasks, label="contrast")
            except _execution.PROGRAM_ERRORS as error:
                # No graded trajectories exist, so the failing task is unknown.
                # Keep the batch-level error as evidence rather than aborting
                # before the Worker can repair a broken combination.
                failure = {
                    "status": "error",
                    "error_message": str(error),
                    "snapshot_id": snapshot.id,
                    "scope": "batch evaluation; failing task unknown",
                }
                self._record(
                    "contrast_error",
                    {"module": module, "task_ids": list(rows), **failure},
                )
                for row in rows.values():
                    row["failures"].append(failure)
                continue
            for trajectory in results:
                key = (
                    "successes"
                    if trajectory.status == "finished"
                    and results.per_task[trajectory.task.task_id]
                    >= self.config.success_threshold
                    else "failures"
                )
                rows[trajectory.task.task_id][key].append(
                    self._trajectory_evidence(trajectory)
                )
        for task_id, row in rows.items():
            row["group"] = (
                "contrastive"
                if row["successes"] and row["failures"]
                else "positive"
                if row["successes"]
                else "negative"
            )
            if not row["successes"] and task_id in memory:
                row["historical_success"] = memory[task_id]
            if row["successes"]:
                memory[task_id] = {
                    "snapshot_id": snapshot.id,
                    "trajectory": row["successes"][-1],
                }
        self._record(
            "contrast_groups",
            {
                "module": module,
                "snapshot_id": snapshot.id,
                "groups": {tid: row["group"] for tid, row in rows.items()},
            },
        )
        return list(rows.values())

    def _contrast_evidence(self, rows):
        evidence = self._evidence(rows)
        if len(evidence) <= self.config.max_evidence_chars:
            return evidence

        # Full trajectories remain in the records and success memory. For long
        # batches, reserve one example per polarity/task before trimming text.
        compact, texts = [], []

        def example(record):
            item = {"status": record["status"], "metrics": record.get("metrics", {})}
            if "scope" in record:
                item["scope"] = record["scope"]
            for key, value in (
                ("output", record.get("output", "")),
                ("error_message", record.get("error_message") or ""),
                ("trace", json.dumps(record.get("messages", []), ensure_ascii=False)),
            ):
                texts.append((item, key, value))
            return item

        for row in rows:
            item = {
                "task_id": row["task_id"],
                "group": row["group"],
                "success_count": len(row["successes"]),
                "failure_count": len(row["failures"]),
                "successes": [example(r) for r in row["successes"][-1:]],
                "failures": [example(r) for r in row["failures"][-1:]],
            }
            if "historical_success" in row:
                previous = row["historical_success"]
                item["historical_success"] = {
                    "snapshot_id": previous["snapshot_id"],
                    "trajectory": example(previous["trajectory"]),
                }
            texts.append((item, "question", row["question"]))
            compact.append(item)

        limit = self.config.max_evidence_chars // len(texts)
        while True:
            head, tail = limit // 2, limit - limit // 2
            for item, key, value in texts:
                item[key] = (
                    value
                    if len(value) <= limit
                    else value[:head] + "…" + value[len(value) - tail :]
                )
            evidence = self._evidence(compact)
            if len(evidence) <= self.config.max_evidence_chars:
                return evidence
            if limit == 0:
                raise ValueError(
                    "max_evidence_chars is too small for contrast task IDs and paired summaries"
                )
            limit //= 2

    def _findings(self, reply, module, tasks):
        values = _json_reply(reply)
        if not isinstance(values, list):
            raise ValueError("ModularRSI analysis must return a list of findings")
        task_ids, consolidated = {task.task_id for task in tasks}, {}
        for item in values:
            if (
                not isinstance(item, dict)
                or set(item) != {"target", "task_ids", "rationale", "change"}
                or item["target"] not in self.config.modules[module]
                or not isinstance(item["task_ids"], list)
                or not item["task_ids"]
                or any(
                    not isinstance(tid, str) or tid not in task_ids
                    for tid in item["task_ids"]
                )
                or any(
                    not isinstance(item[k], str) or not item[k].strip()
                    for k in ("rationale", "change")
                )
            ):
                raise ValueError(
                    "finding must cite an editable file and supplied tasks"
                )
            row = consolidated.setdefault(
                item["target"],
                {"target": item["target"], "task_ids": set(), "proposals": []},
            )
            row["task_ids"].update(item["task_ids"])
            row["proposals"].append(
                {"rationale": item["rationale"], "change": item["change"]}
            )
        for row in consolidated.values():
            row["task_ids"] = sorted(row["task_ids"])
        return sorted(consolidated.values(), key=lambda row: -len(row["task_ids"]))[
            : self.config.edit_budget
        ]

    async def _edit(self, parent, module, prompt, *, review_context="", branches=None):
        """Edit and review a checkout; reference versions disappear before commit."""
        working = self._run_dir / "working" if self._run_dir else None
        with parent.check_out(working_dir=working) as directory:
            with ExitStack() as references:
                if branches is not None:
                    root = Path(
                        references.enter_context(
                            TemporaryDirectory(prefix="modules-", dir=directory)
                        )
                    )
                    sources = {
                        name: references.enter_context(
                            snapshot.check_out(working_dir=root / name)
                        )
                        .relative_to(directory)
                        .as_posix()
                        for name, snapshot in branches.items()
                    }
                    prompt += (
                        "\nModule reference directories (do not edit): "
                        + json.dumps(sources)
                    )
                await self.worker.edit(directory, prompt)
            discard_runtime_files(directory)
            try:
                candidate = self._commit(parent, directory)
                allowed = (
                    self.config.modules[module]
                    if module != "integration"
                    else [s for files in self.config.modules.values() for s in files]
                )
                changed = parent.changed_paths(candidate)
                if set(changed) - set(allowed):
                    raise ValueError("edit outside module files")
                if ".mcp.json" in changed:
                    _mcp.servers(candidate)
                for path in changed:
                    if path.endswith(".py") and path in candidate.files:
                        compile(candidate.files[path].content, path, "exec")
                if not changed:
                    raise ValueError("harness unchanged")
            except (ValueError, SyntaxError) as error:
                self._record(
                    "decision",
                    {
                        "kind": "decline",
                        "module": module,
                        "parent_id": parent.id,
                        "problem": str(error),
                    },
                )
                return None
        return await self._review(parent, candidate, module, review_context)

    async def _review(self, parent, candidate, module, context):
        """Review the committed proposal against its exact parent, before execution."""
        changes = []
        changed = parent.changed_paths(candidate)
        for path in changed:
            before, after = parent.files.get(path), candidate.files.get(path)
            sources = [
                entry.content.decode("utf-8", errors="replace").splitlines(
                    keepends=True
                )
                if entry
                else []
                for entry in (before, after)
            ]
            changes.append(
                {
                    "path": path,
                    "diff": "".join(
                        unified_diff(
                            *sources,
                            fromfile="before/" + path,
                            tofile="after/" + path,
                        )
                    ),
                    "before_executable": before.executable if before else None,
                    "after_executable": after.executable if after else None,
                }
            )
        # A merged patch can be much larger than a single branch change.
        # Serialize it once, in full, without expanding trajectory prompts.
        diff = json.dumps(changes, ensure_ascii=False, sort_keys=True)
        limit = self.config.max_review_diff_chars or self.config.max_evidence_chars
        if len(diff) > limit:
            self._record(
                "decision",
                {
                    "kind": "decline",
                    "module": module,
                    "parent_id": parent.id,
                    "candidate_id": candidate.id,
                    "problem": "diff exceeds review evidence budget",
                    "diff_chars": len(diff),
                    "limit_chars": limit,
                },
            )
            return None
        # Compilation cannot detect a call to a helper lost during integration.
        # Inheritance and callable attributes make this evidence, not a veto.
        checks = []
        for path in changed:
            if path.endswith(".py") and path in candidate.files:
                calls = _nonlocal_self_calls(candidate.files[path].content)
                if path in parent.files:
                    calls -= _nonlocal_self_calls(parent.files[path].content)
                if calls:
                    checks.append({"path": path, "calls": sorted(calls)})
        if checks:
            context += prompts.CHECK_CALLS.format(checks=self._evidence(checks))
        # File tools can be confined to the Worker's task directory. Give them
        # disposable copies there, without activating either version as Worker.
        working = self._run_dir / "working" if self._run_dir else None
        with (
            TemporaryDirectory(prefix="review-", dir=working) as temporary,
            parent.check_out(working_dir=Path(temporary)) as before,
            candidate.check_out(working_dir=Path(temporary)) as after,
        ):
            sources = {
                "parent": {"id": parent.id, "directory": before.name},
                "candidate": {"id": candidate.id, "directory": after.name},
            }
            for tree, snapshot in ((before, parent), (after, candidate)):
                for path, entry in snapshot.files.items():
                    (tree / path).chmod(0o555 if entry.executable else 0o444)
            reply = await self.worker.edit(
                Path(temporary),
                prompts.REVIEW.format(
                    module=module,
                    sources=json.dumps(sources),
                    context=context,
                    changes=diff,
                ),
            )
            # Tools may replace a read-only file or run with elevated privileges.
            for tree, snapshot in ((before, parent), (after, candidate)):
                if snapshot.commit(tree).files != snapshot.files:
                    raise ValueError("ModularRSI reviewer modified read-only sources")
        verdict = _json_reply(reply)
        if (
            not isinstance(verdict, dict)
            or set(verdict) != {"accept", "reason"}
            or type(verdict["accept"]) is not bool
            or not isinstance(verdict["reason"], str)
            or not verdict["reason"].strip()
        ):
            raise ValueError(
                "ModularRSI review requires boolean accept and non-empty reason"
            )
        self._record(
            "review",
            {
                "module": module,
                "parent_id": parent.id,
                "candidate_id": candidate.id,
                "self_calls_to_verify": checks,
                **verdict,
            },
        )
        return candidate if verdict["accept"] else None

    async def _propose(
        self, parent, module, prompt, tasks, review_context, rng, *, branches=None
    ):
        """Sample execution before advancing a module's current Snapshot."""
        candidate = await self._edit(
            parent, module, prompt, review_context=review_context, branches=branches
        )
        if candidate is None:
            return None
        accepted = await self._execution_gate(
            candidate, self._sample(tasks, rng), module
        )
        self._record(
            "decision",
            {
                "kind": "admit" if accepted else "decline",
                "module": module,
                "parent_id": parent.id,
                "candidate_id": candidate.id,
            },
        )
        return candidate if accepted else None

    def _sample(self, tasks, rng):
        return rng.sample(list(tasks), min(len(tasks), self.config.validation_samples))

    async def _execution_gate(self, candidate, tasks, module):
        """Check executability independently of task success or reward."""
        gate = {"module": module, "snapshot_id": candidate.id, "attempts": []}
        try:
            requirements = _mcp.required(
                self.target.snapshot, candidate, self.config.modules.get("tool", [])
            )
            pending = list(tasks)
            evidence = {}
            # Retry transient failures once on the same tasks. Replacing a
            # failing task with an easier one would change the admission test.
            for _ in range(2):
                attempt = {"task_ids": [t.task_id for t in pending]}
                gate["attempts"].append(attempt)
                try:
                    rows = await self._evaluate(
                        candidate, pending, label="execution_gate"
                    )
                except (TimeoutError, ConnectionError) as error:
                    # A batch exception gives no per-task results to retain.
                    attempt.update(problem=str(error), outcome="infrastructure")
                    continue
                outcomes = {row.task.task_id: _execution.outcome(row) for row in rows}
                attempt["outcomes"] = outcomes
                if "error" in outcomes.values():
                    gate["outcome"] = "failed"
                    break
                evidence.update((row.task.task_id, row) for row in rows)
                pending = [
                    t for t in pending if outcomes[t.task_id] == "infrastructure"
                ]
                if not pending:
                    if requirements is not None:
                        gate["mcp"] = requirements
                        gate["mcp"].update(
                            _mcp.validate(requirements, evidence.values())
                        )
                    gate["outcome"] = "passed"
                    break
            else:
                gate["outcome"] = "inconclusive"
        except _execution.PROGRAM_ERRORS as error:
            gate.update(outcome="failed", problem=str(error))
        gate["passed"] = gate["outcome"] == "passed"
        self._record("gate", gate)
        return gate["passed"]

    def _check(self):
        if not self.benchmark.train:
            raise ValueError("ModularRSI requires non-empty benchmark.train")
        evolution, heldout = (
            self.benchmark.train,
            (*self.benchmark.dev, *self.benchmark.test),
        )
        ids = {t.task_id for t in evolution}
        # Distinct tasks may share a domain policy or environment directory.
        # Source-level independence is optional; held-out task IDs stay sealed.
        if len(ids) != len(evolution) or any(t.task_id in ids for t in heldout):
            raise ValueError(
                "ModularRSI train task IDs must be unique and disjoint from dev/test"
            )
        if (
            self.worker.config.get("type", "agent") != "agent"
            or self.worker is self.target
        ):
            raise ValueError(
                "ModularRSI requires a separate agent Worker for file editing"
            )
        modules = self.config.modules
        if not isinstance(modules, Mapping) or set(modules) not in (
            set(MODULES),
            {"prompt", "skill", "hook"},
            {"prompt", "skill", "hook", "tool"},
        ):
            raise ValueError(
                "algorithm.modules must map the five runtime modules or "
                "the extension modules (prompt, skill, hook, optionally tool) to files"
            )
        for module in modules:
            if (
                not isinstance(modules[module], list)
                or not modules[module]
                or any(not isinstance(s, str) or not s for s in modules[module])
            ):
                raise ValueError("each module requires a non-empty list of files")
            for path in modules[module]:
                if path not in self.target.snapshot.files:
                    raise ValueError(
                        f"module file does not name a target resource: {path}"
                    )


__all__ = ["ModularRSI"]
