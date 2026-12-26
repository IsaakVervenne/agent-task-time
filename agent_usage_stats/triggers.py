"""What started a run: one category per run, from its trigger message."""

from __future__ import annotations

import re

ME = "me"
DELEGATE_BRIEF = "delegate brief"
SUBAGENT_DONE = "subagent done"
SUBAGENT_QUESTION = "question from subagent"
PR_UPDATE = "PR / CI update"
LIMIT_RESUME = "limit resume"
SCHEDULED = "scheduled"
BACKGROUND = "background task / monitor"
IDLE_COMPACTION = "idle compaction"
AGENT_MESSAGE = "message from another agent"
AGENT_LAUNCH = "thread launched by agent"
T3_RESTART = "T3 restart"
LINK_RESULT = "link request result"
OTHER = "other"


def classify(message_id: str, message: dict | None, ordinal: int | None = None) -> tuple[str, str | None]:
    """Return (category, detail) of a message. `ordinal` is the run's place in its thread, None for a message that
    joined a run. The order matters: ids and structured fields first, createdBy and creationSource last, because T3
    sends several kinds of message in my name."""
    if message is None:
        return OTHER, "trigger message missing"
    created_by, source = message.get("createdBy"), message.get("creationSource")
    notification = message.get("notification") or {}
    origin = notification.get("source") or {}
    kind, summary = origin.get("kind"), notification.get("summary") or ""

    if message_id.startswith("limit-resume:"):
        return LIMIT_RESUME, created_by
    if message_id.startswith("scheduled-task-message:") or message.get("scheduledTaskId"):
        return SCHEDULED, None
    if message_id.startswith("message:restart-continuation:"):
        return T3_RESTART, "resumed turn" if "resumed" in summary else "background work stopped"
    if message.get("idleCompaction"):
        return IDLE_COMPACTION, str(message["idleCompaction"])
    if message_id.startswith("message:pr-watch:") or origin.get("pullRequest"):
        return PR_UPDATE, None
    if message.get("delegatedCompletion"):
        return SUBAGENT_DONE, "delegate"
    if kind == "delegated_task":  # the delegate is still running and wants an answer
        return SUBAGENT_QUESTION, None
    if kind == "background_task" and (
        origin.get("work") == "subagent" or re.match(r"(\d+ )?[Ss]ubagents?\b", summary)
    ):  # an Agent-tool subagent arrives as a background task
        return SUBAGENT_DONE, "native"
    if message_id.startswith("message:link-request:"):
        return LINK_RESULT, None
    if created_by == "agent" and kind in ("monitor", "background_command", "background_task"):
        if kind == "monitor" or (kind == "background_task" and summary.startswith("Monitor ")):
            return BACKGROUND, "monitor"
        if kind == "background_command" or re.match(r"(Command|Background command) ", summary):
            return BACKGROUND, "command"
        return BACKGROUND, "unspecified"
    if created_by == "agent" and source == "mcp":
        if message_id.startswith("message:delegated-task:"):
            return DELEGATE_BRIEF, "first run" if ordinal == 1 else "later run"
        return (AGENT_LAUNCH if ordinal == 1 else AGENT_MESSAGE), None
    if created_by == "user":
        if kind == "system":
            return ME, "Resume button"
        if message_id.startswith("async-answer:"):
            return ME, "late answer to a question"
        if source in ("web", "mobile"):
            return ME, source
    return OTHER, f"{created_by}/{source}/{kind}"
