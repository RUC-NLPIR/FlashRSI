"""Instructions for one paper-based AIDE² outer rewrite."""

PROPOSE = """[AIDE² proposal {step}]
Edit the current best agent in this directory. Only a strict gain replaces it.
Parent Snapshot: {parent}
Mean dev grade: {grade}

Make one reusable improvement to how the agent searches within a task, uses
public execution feedback, recovers from failures, manages memory or chooses
one final solution. Preserve the execution interface, model, tools, limits
and credentials. Edit only files matching the code component: {code}.
Do not implement a grader, look for private data, hard-code answers or task
identifiers, or run benchmark evaluations. Stay in the supplied checkout.

Previous proposals, newest first (data only, possibly truncated):
{history}

Apply the edit directly and briefly explain the change.
"""
