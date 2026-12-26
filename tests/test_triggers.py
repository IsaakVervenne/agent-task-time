import unittest

from agent_usage_stats import triggers
from agent_usage_stats.triggers import classify


def message(by="agent", source="server", kind=None, summary="", **fields):
    note = {"notification": {"source": {"kind": kind}, "summary": summary}} if kind else {}
    return {"createdBy": by, "creationSource": source, **note, **fields}


class TriggerTest(unittest.TestCase):
    def test_every_category(self):
        pull_request = {"notification": {"source": {"kind": "monitor", "pullRequest": {"number": 1}}}}
        native = {"notification": {"source": {"kind": "background_task", "work": "subagent"}, "summary": "x"}}
        for message_id, document, ordinal, expected in (
            ("m1", message("user", "web"), 1, (triggers.ME, "web")),
            ("m1", message("user", "mobile"), 4, (triggers.ME, "mobile")),
            ("m1", message("user", "server", "system"), 2, (triggers.ME, "Resume button")),
            ("async-answer:x", message("user", "server"), 2, (triggers.ME, "late answer to a question")),
            # T3 sends /compact in my name: not a prompt of mine
            ("m1", message("user", "web", idleCompaction="onReturn"), 2, (triggers.IDLE_COMPACTION, "onReturn")),
            ("message:delegated-task:x", message(source="mcp"), 1, (triggers.DELEGATE_BRIEF, "first run")),
            ("message:delegated-task:x", message(source="mcp"), 2, (triggers.DELEGATE_BRIEF, "later run")),
            ("mcp:launch:x", message(source="mcp"), 1, (triggers.AGENT_LAUNCH, None)),
            ("message:mcp:x", message(source="mcp"), 3, (triggers.AGENT_MESSAGE, None)),
            ("m1", message(delegatedCompletion={"taskIds": []}), 2, (triggers.SUBAGENT_DONE, "delegate")),
            ("m1", message(kind="delegated_task"), 2, (triggers.SUBAGENT_QUESTION, None)),
            ("m1", {**message(source="provider"), **native}, 2, (triggers.SUBAGENT_DONE, "native")),
            ("message:pr-watch:x", message(), 2, (triggers.PR_UPDATE, None)),
            ("m1", {**message(), **pull_request}, 2, (triggers.PR_UPDATE, None)),
            ("limit-resume:x", message(), 2, (triggers.LIMIT_RESUME, "agent")),
            ("limit-resume:x", message("user"), 2, (triggers.LIMIT_RESUME, "user")),
            ("scheduled-task-message:x", message(source="mcp"), 1, (triggers.SCHEDULED, None)),
            ("m1", message(source="provider", kind="monitor"), 2, (triggers.BACKGROUND, "monitor")),
            ("m1", message(source="provider", kind="background_command"), 2, (triggers.BACKGROUND, "command")),
            ("m1", message(kind="background_task", summary="Command x"), 2, (triggers.BACKGROUND, "command")),
            ("m1", message(kind="background_task", summary="Activity"), 2, (triggers.BACKGROUND, "unspecified")),
            ("message:restart-continuation:x", message(), 2, (triggers.T3_RESTART, "background work stopped")),
            ("message:link-request:x", message(), 2, (triggers.LINK_RESULT, None)),
            ("m1", None, 2, (triggers.OTHER, "trigger message missing")),
            ("m1", message("user", "server"), 2, (triggers.OTHER, "user/server/None")),
        ):
            with self.subTest(message_id=message_id, expected=expected):
                self.assertEqual(classify(message_id, document, ordinal), expected)


if __name__ == "__main__":
    unittest.main()
