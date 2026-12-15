"""Classify sampled Target executions without changing the graded trajectories."""

import json

from flashrsi.algorithms._budgets import budget_reason

PROGRAM_ERRORS = (
    ValueError,
    TypeError,
    KeyError,
    IndexError,
    AttributeError,
    NameError,
    ImportError,
    SyntaxError,
)


def outcome(row):
    # An environment failure can wrap a solver's own stop reason. Never let
    # an earlier turn limit override a verifier or execution protocol error.
    for message in reversed(row.messages):
        if message.get("type") == "HarborVerifier":
            exception = message.get("exception_type")
            if message.get("artifact_error") or (
                message.get("error") and not exception
            ):
                return "error"
            if exception in (
                "EnvironmentStartTimeoutError",
                "AgentSetupTimeoutError",
                "AgentTimeoutError",
                "VerifierTimeoutError",
                "RateLimitException",
                "SandboxException",
                "BuildException",
                "TimeoutException",
            ):
                return "infrastructure"
            if exception not in (None, "NonZeroAgentExitCodeError"):
                return "error"
            break

    if row.status == "finished":
        return "finished"

    # The process host emits TURN_LIMIT_EXCEEDED after metering model calls.
    # An internal MAX_ITERATIONS_REACHED alone does not establish that bound.
    error = row.error_message.strip()
    if error.startswith("{"):
        try:
            detail = json.loads(error)
        except ValueError:
            return "error"
        code = detail.get("code")
        if code == "TURN_LIMIT_EXCEEDED":
            return "turn_limit"
        if code in ("TIMEOUT", "RATE_LIMIT_EXCEEDED", "SERVICE_UNAVAILABLE"):
            return "infrastructure"
        return "error"

    reason = budget_reason(row, allow_embedded_turn_limit=False)
    if reason == "turn_limit":
        return "turn_limit"
    if reason == "time_limit":
        return "infrastructure"
    return "error"
