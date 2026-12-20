"""Offline AIDE² scheduling example. Run with uv run python examples/aide2_minimal.py.

The Worker edits a small search policy. The fixed interpreter meters public
trials, and only the submitted rule is graded on a second set of jobs. Both
datasets are illustrative. This demonstrates data flow without an OS sandbox.
"""

import asyncio
import json
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory

from flashrsi.algorithms import AIDE2
from flashrsi.core import Agent, Benchmark, Task, Trajectory


def _schedule(jobs, rule):
    """Dispatch jobs to the less busy machine, breaking ties in favor of machine 0."""
    if rule == "LPT":
        jobs = sorted(jobs, reverse=True)
    elif rule == "Reverse":
        jobs = reversed(jobs)
    elif rule != "FIFO":
        raise ValueError(f"Unknown scheduling rule {rule!r}")

    loads = [0, 0]
    for duration in jobs:
        machine = 0 if loads[0] <= loads[1] else 1
        loads[machine] += duration
    return loads, sum(loads) / (2 * max(loads))


class _PublicEvaluator:
    """One budget per task execution, outside the editable policy."""

    limit = 3

    def __init__(self, jobs):
        self.jobs = jobs
        self.nodes = []

    def evaluate(self, rule, parent=None):
        if len(self.nodes) >= self.limit:
            raise RuntimeError("Public evaluation budget exhausted")
        loads, score = _schedule(self.jobs, rule)
        node = {"rule": rule, "parent": parent, "loads": loads, "score": score}
        self.nodes.append(node)
        return node


class _Scheduler(Agent):
    name = "scheduler"

    async def _run(self, prompt, working_dir=None):
        # Only these three tokens are editable. Never execute the file as Python.
        policy = (self.files_dir / "policy.txt").read_text(encoding="utf-8")
        first, second, ties = policy.split()
        if {first, second} != {"LPT", "Reverse"} or ties not in ("first", "last"):
            raise ValueError("Expected both variants and a first or last tie rule")

        public = _PublicEvaluator(json.loads(prompt))
        root = public.evaluate("FIFO")
        trial = public.evaluate(first, parent=root["rule"])
        if trial["score"] > root["score"]:
            # Both variants branch from the original FIFO order.
            public.evaluate(second, parent=root["rule"])

        candidates = public.nodes if ties == "first" else reversed(public.nodes)
        best = max(candidates, key=lambda node: node["score"])
        search = {
            "type": "Search",
            "parent_id": self.snapshot.parent_id,
            "order": [first, second],
            "ties": ties,
            "nodes": public.nodes,
        }
        return Trajectory(
            output=best["rule"],
            messages=(search,),
            usage={"public_evaluations": len(public.nodes)},
        )


class _Editor(Agent):
    name = "scripted_editor"

    def __init__(self):
        super().__init__()
        self.edits = 0

    async def _run(self, prompt, working_dir=None):
        path = working_dir / "policy.txt"
        first, second, ties = path.read_text(encoding="utf-8").split()
        if self.edits == 0:
            ties = "last"
            change = "Prefer the latest public tie."
        else:
            first, second = second, first
            change = "Swap the order of the two variants."
        self.edits += 1
        path.write_text(f"{first} {second} {ties}\n", encoding="utf-8")
        return Trajectory(output=change)


class _Scheduling(Benchmark):
    name = "scheduling"
    primary_metric = "efficiency"

    def __init__(self, public=(1, 1, 2), private=(2, 3, 2, 3, 2)):
        super().__init__()
        self._private = private
        self.graded = []
        task = Task("jobs", json.dumps(public))
        self._splits = {"train": (), "dev": (task,), "test": ()}

    def load(self):
        return self._splits

    def grade(self, trajectories):
        graded = []
        for row in trajectories:
            _, score = _schedule(self._private, row.output)
            graded.append(replace(row, metrics={self.primary_metric: score}))
        self.graded.extend(graded)
        return tuple(graded)


def _experiment(source_dir, benchmark):
    (source_dir / "components.yaml").write_text(
        "code: [policy.txt]\n", encoding="utf-8"
    )
    (source_dir / "policy.txt").write_text("LPT Reverse first\n", encoding="utf-8")
    return AIDE2(
        {"max_steps": 2, "num_rollouts": 1},
        target=_Scheduler({"source_dir": str(source_dir)}),
        worker=_Editor(),
        benchmark=benchmark,
    )


async def main():
    benchmark = _Scheduling()
    with TemporaryDirectory() as directory:
        algorithm = _experiment(Path(directory), benchmark)
        selected = await algorithm.evolve()

    # One task and one rollout per version. Label the actual Snapshot lineage
    # only after selection so no report data flows back into the search.
    names = {}
    versions = []
    for row in benchmark.graded:
        config, search = row.messages
        snapshot_id = config["snapshot_id"]
        names[snapshot_id] = f"a{len(names)}"
        versions.append(
            {
                "version": names[snapshot_id],
                "snapshot_id": snapshot_id,
                "parent": names[search["parent_id"]] if search["parent_id"] else None,
                "order": search["order"],
                "ties": search["ties"],
                "nodes": search["nodes"],
                "submission": row.output,
                "private_score": row.metrics[benchmark.primary_metric],
            }
        )
    report = {
        "public_jobs": json.loads(benchmark.dev[0].question),
        "public_limit_per_run": _PublicEvaluator.limit,
        "versions": versions,
        "selected": names[selected.id],
        "edits": algorithm.worker.edits,
        "public_evaluations": sum(
            r.usage["public_evaluations"] for r in benchmark.graded
        ),
        "private_evaluations": len(benchmark.graded),
    }
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    asyncio.run(main())
