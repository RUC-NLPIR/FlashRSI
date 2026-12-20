"""Decide whether an already graded error is comparable, local to an edit, or fatal."""

import json
import re
from collections.abc import Mapping
from dataclasses import replace

from flashrsi.algorithms._budgets import budget_reason


def error_outcome(row, parent, snapshot):
    run = row.messages[0] if row.messages else {}
    if row.messages and (
        run.get("type") != "RunConfig" or run.get("snapshot_id") != snapshot.id
    ):
        return "abort"

    # A failed verifier or protocol must take precedence over an earlier stop.
    for index, event in enumerate(row.messages):
        if "artifact_error" in event:
            return "abort"
        if event.get("type") == "HarborVerifier":
            if index != len(row.messages) - 1 or not _verified_agent_exit(
                event, row.task, snapshot
            ):
                return "abort"
            continue
        if event.get("exception_type") or event.get("error"):
            return "abort"
        if (
            event.get("type") == "NativeBudgetOutcome"
            and event.get("reason") != "turn_limit"
        ):
            return "abort"

    limit = run.get("config", {}).get("max_turns")
    reported = None
    error = row.error_message.strip()
    if not error:
        return "abort"
    if error.startswith("{"):
        try:
            detail = json.loads(error)
        except ValueError:
            return "abort"
        if (
            not isinstance(detail, dict)
            or detail.get("code") != "TURN_LIMIT_EXCEEDED"
            or detail.get("retryable")
        ):
            return "abort"
        # A structured host limit is metered in model calls.
        used = row.usage.get("model_call_count")
        if used is None or limit is None:
            return "abort"
    elif (
        budget_reason(replace(row, messages=()), allow_embedded_turn_limit=False)
        == "turn_limit"
    ):
        # The strict match above excludes quoted stops. Only the reason itself
        # can report a limit; numbers in the diagnostic tail are unrelated.
        used = row.usage.get("turns")
        reason = row.error_message.partition("\nClaude Code stderr (tail):\n")[0]
        if match := re.search(r"\((\d+)\)$", reason):
            try:
                reported = int(match[1])
            except ValueError:
                return "abort"
    elif run and parent is not None and _changed_line_crashed(error, parent, snapshot):
        return "candidate_runtime_error"
    else:
        return "abort"
    counts = [n for n in (limit, used, reported) if n is not None]
    if any(type(n) is not int or n < 1 or n != counts[0] for n in counts):
        return "abort"
    return "turn_limit"


def _verified_agent_exit(event, task, snapshot):
    """Harbor can finish verification after the container reports an Agent error."""
    # A benchmark can assign zero to any error, even if verification never ran.
    # Check the host evidence here and leave the benchmark's grade untouched.
    if task is None or not task.metadata.get("task_checksum"):
        return False
    # The container bridge maps a recorded Agent error to exit 1. Harbor uses
    # the same exception type for other exits, including a killed container.
    error = event.get("error")
    rewards = event.get("rewards")
    reward = rewards.get("reward") if isinstance(rewards, Mapping) else None
    return (
        event.get("exception_type") == "NonZeroAgentExitCodeError"
        and isinstance(error, str)
        and error.startswith("Container agent exited with 1:")
        and event.get("task_id") == task.task_id
        and event.get("task_checksum") == task.metadata["task_checksum"]
        and event.get("snapshot_id") == snapshot.id
        and type(reward) in (int, float)
        and 0 <= reward <= 1
    )


def _changed_line_crashed(error, parent, snapshot):
    """Require a process failure whose innermost Python frame is an edited line."""
    lines = error.splitlines()
    if not re.fullmatch(
        r"\S+ process exited with [1-9]\d*: Traceback \(most recent call last\):",
        lines[0],
    ):
        return False
    if lines[-1].partition(":")[0] not in {
        "NameError",
        "UnboundLocalError",
        "AttributeError",
        "TypeError",
        "IndexError",
        "KeyError",
        "ZeroDivisionError",
    }:
        return False

    # The execution checkout has already been removed. Match its relative
    # source path, line number and printed statement against the pinned bytes.
    # Python may underline the failing expression with a caret line.
    if len(lines) >= 4 and re.fullmatch(r"[ ~^]*\^[ ~^]*", lines[-2]):
        del lines[-2]
    if len(lines) < 4:
        return False
    frame = re.fullmatch(
        r'  File ".*/checkout-[^/]+/(.+\.py)", line ([1-9]\d*), in .+',
        lines[-3].replace("\\", "/"),
    )
    if not frame:
        return False
    path, number = frame.groups()
    entry = snapshot.files.get(path)
    old = parent.files.get(path)
    if not entry or entry.component != "code" or entry == old:
        return False
    source = entry.content.splitlines()
    if int(number) > len(source):
        return False
    statement = source[int(number) - 1].strip()
    if not statement or statement != lines[-2].strip().encode():
        return False
    return old is None or all(
        statement != line.strip() for line in old.content.splitlines()
    )
