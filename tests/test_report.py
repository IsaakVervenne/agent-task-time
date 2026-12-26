"""The report: sums, days, notices and findings, on small data with known answers."""

import datetime as dt
import os
import time
import unittest

from agent_task_time.report import Reporter
from agent_task_time.timemodel import to_iso, to_ms

from .helpers import ROOT, HomeTest, T3Home, at, claude_line

NOW = dt.datetime(2025, 1, 1, 15, tzinfo=dt.timezone.utc)


class ReportTest(T3Home):
    def report(self, days=7, project=None, now=NOW):
        self.collect()
        return Reporter(self.options).document(days, project, now)

    def titles(self, report):
        return [notice["title"] for notice in report["notices"]]

    def test_time_and_tokens_of_a_task(self):
        self.simple_thread("a", title="Fix the login")
        self.item("i1", "a", "r-a", "command_execution", 1, 3, input="npm test", output="ok")
        self.session("a", "s1")
        self.write(".claude/projects/x/s1.jsonl", [claude_line("1", moment=at(1))])
        report = self.report()
        self.assertEqual(report["totals"]["agent_s"], 300)
        self.assertEqual(report["totals"]["tokens"], 110)
        self.assertEqual((report["totals"]["tasks"], report["totals"]["sessions"]), (1, 0))
        [task] = report["tasks"]
        self.assertEqual((task["title"], task["project"], task["task_s"]), ("Fix the login", "Example", 300))
        self.assertEqual(task["parts"], {"model": 180, "tests": 120})
        self.assertEqual(sum(day["agent_s"] for day in report["daily"]), 300)
        self.assertEqual([row["title"] for row in report["projects"]], ["Example"])
        self.assertEqual(report["notices"], [])

    def test_a_filter_on_a_project(self):
        self.simple_thread("a")
        self.write(".claude/projects/x/s1.jsonl", [claude_line("1", cwd="/other")])
        self.assertEqual(self.report(project="other")["totals"]["tokens"], 110)
        self.assertEqual(self.report(project="other")["totals"]["agent_s"], 0)
        self.assertEqual(self.report(project="example_app")["totals"]["tokens"], 0)
        self.assertIsNone(self.report(project="nonsense")["project"])

    def test_what_a_reader_must_know(self):
        self.simple_thread("a", instance="antigravity")
        self.t3.execute("UPDATE orchestration_v2_projection_runs SET provider_instance_id = 'antigravity'")
        self.write(".claude/projects/x/s1.jsonl", [claude_line("1", model="new-model")])
        self.migrate(9999)
        self.assertEqual(
            self.titles(self.report()),
            [
                "Tokens of some agents are missing",
                "110 tokens have no price",
                "T3 Code is newer than this tool was tested with",
            ],
        )
        self.t3.execute("DROP TABLE orchestration_v2_projection_subagents")
        report = self.report()
        self.assertEqual(report["notices"][0]["level"], "error")
        self.assertIn("does not know the format", report["notices"][0]["title"])
        self.assertEqual(report["totals"]["agent_s"], 300)  # what was read before

    def test_requests_without_token_counts_give_a_warning(self):
        def changed(key, moment):
            line = claude_line(key, moment=moment)
            line["message"]["usage"] = {"inputTokens": 10, "outputTokens": 5}
            return line

        head = {"type": "session_meta", "payload": {"id": "c1", "cli_version": "0.160.0"}}
        usage = {"info": {"total_token_usage": {"input_tokens": 300, "output_tokens": 30}}}
        total = {"type": "event_msg", "timestamp": at(1), "payload": {"type": "token_count", **usage}}
        self.write(".claude/projects/x/s1.jsonl", [changed("1", at(1)), changed("2", at(2)), claude_line("3")])
        self.write(".codex/sessions/rollout-c1.jsonl", [head, total])
        titles = ["Tokens and cost of Claude Code may be too low", "Tokens and cost of Codex may be too low"]
        for _ in range(2):  # the second time nothing is read, and the numbers are still too low
            report = self.report()
            self.assertEqual(self.titles(report), titles)
            self.assertIn("2 lines", report["notices"][0]["text"])
        later = NOW + dt.timedelta(days=1)
        self.assertEqual(self.titles(self.report(days=1, now=later)), [])  # not in this range

    def test_sessions_without_usage_give_no_warning(self):
        prompt = {"type": "user", "timestamp": at(1), "message": {"role": "user", "content": "PROMPT TEXT"}}
        self.write(".claude/projects/x/empty.jsonl", [])
        self.write(".claude/projects/x/started.jsonl", [prompt])
        self.write(".claude/projects/x/aborted.jsonl", [prompt, claude_line("1", model="<synthetic>", input_tokens=0)])
        self.write(".codex/sessions/rollout-c1.jsonl", [{"type": "session_meta", "payload": {"id": "c1"}}])
        self.assertEqual(self.report()["notices"], [])

    def test_the_total_task_time_adds_up_tasks_at_the_same_time(self):
        """The label on the page has to say so."""
        self.simple_thread("a")
        self.simple_thread("b")
        self.assertEqual(self.report()["totals"]["task_s"], 2 * 300)
        page = (ROOT / "agent_task_time" / "site" / "app.js").read_text(encoding="utf-8")
        self.assertRegex(page, r'tile\("Task time".*"all tasks added up"\)')

    def test_findings(self):
        self.simple_thread("a")
        self.run_("bad", "a", 2, 10, 40, status="failed")
        self.item("e", "a", "bad", "error", 39, 40, status="failed", failure={"class": "usage_limit"})
        self.item("q", "a", "bad", "user_input_request", 15, 25)
        self.session("a", "s1")
        hour = {"cache_creation": {"ephemeral_1h_input_tokens": 200_000}}
        lines = [
            claude_line("1", moment=at(1), cache_creation_input_tokens=200_000, **hour),
            claude_line("2", moment=at(12), cache_read_input_tokens=1_000_000),
            claude_line("3", moment=at(0, 14), cache_creation_input_tokens=200_000, **hour),
        ]
        self.write(".claude/projects/x/s1.jsonl", lines)
        found = {item["id"]: item for item in self.report()["findings"]}
        self.assertEqual(found["waiting_on_you"]["seconds"], 600)
        self.assertIn("1 run did not finish", found["unfinished"]["title"])
        self.assertIn("limit", found["unfinished"]["suggestion"])
        # Written again after 108 minutes; the read after 11 minutes was from a live cache.
        self.assertIn("1 time,", found["cache_rebuild"]["title"])
        self.assertAlmostEqual(found["long_context"]["cost"], 880_010 * 2e-07)

    def test_serial_subagents(self):
        self.simple_thread("a")
        for name, start, end in (("c1", 5, 25), ("c2", 25, 45), ("c3", 35, 45)):
            lineage = {"parentThreadId": "a", "relationshipToParent": "subagent", "rootThreadId": "a"}
            self.thread(name, lineage=lineage)
            self.run_(f"r-{name}", name, 1, start, end)
            columns = {"origin": "app_owned", "status": "completed", "started_at": at(start), "completed_at": at(end)}
            self.insert(
                "orchestration_v2_projection_subagents",
                {},
                subagent_id=name,
                thread_id="a",
                child_thread_id=name,
                driver="claudeAgent",
                **columns,
            )
        self.run_("last", "a", 2, 45, 46)
        self.message("m-last", "a", "last", "agent", "server", delegatedCompletion={"taskIds": []})
        report = self.report()
        [item] = [item for item in report["findings"] if item["id"] == "serial_subagents"]
        self.assertEqual(item["seconds"], 30 * 60 / 2)  # 10 of the 40 minutes had two at work
        self.assertEqual(report["tasks"][0]["task_s"], 46 * 60)


def use_time_zone(test, name):
    before = os.environ.get("TZ")
    test.addCleanup(time.tzset)
    test.addCleanup(lambda: os.environ.pop("TZ") if before is None else os.environ.update(TZ=before))
    os.environ["TZ"] = name
    time.tzset()


@unittest.skipUnless(hasattr(time, "tzset"), "the time zone of a process cannot be changed here")
class MidnightTest(T3Home):
    def test_a_task_goes_on_after_midnight(self):
        use_time_zone(self, "Etc/GMT-12")  # the day begins at 12:00 UTC
        self.thread("a")
        self.run_("r", "a", 1, 0, 8 * 60)
        self.collect()
        report = Reporter(self.options).document(1, None, dt.datetime(2025, 1, 1, 20, tzinfo=dt.timezone.utc))
        self.assertEqual((report["totals"]["task_s"], report["totals"]["tasks"]), (6 * 3600, 1))
        self.assertEqual([task["task_s"] for task in report["tasks"]], [6 * 3600])
        self.assertEqual([(row["task_s"], row["tasks"]) for row in report["projects"]], [(6 * 3600, 1)])


class DayTest(HomeTest):
    @unittest.skipUnless(hasattr(time, "tzset"), "the time zone of a process cannot be changed here")
    def test_days_are_local(self):
        use_time_zone(self, "Europe/Brussels")  # in summer time until 26 October 2025, 03:00
        moments = ("2025-10-24T22:30:00.000Z", "2025-10-25T21:59:00.000Z", "2025-10-26T22:59:00.000Z")
        lines = [claude_line(str(number), moment=moment) for number, moment in enumerate(moments)]
        self.write(".claude/projects/x/s1.jsonl", lines)
        self.collect()
        report = Reporter(self.options).document(7, None, dt.datetime(2025, 10, 27, 12, tzinfo=dt.timezone.utc))
        days = {row["day"]: row["requests"] for row in report["daily"] if row["requests"]}
        self.assertEqual(days, {"2025-10-25": 2, "2025-10-26": 1})

    def test_the_change_with_the_range_before(self):
        noon = to_ms(NOW.isoformat())
        lines = [
            claude_line(str(back), moment=to_iso(noon - back * 86_400_000), output_tokens=100 * (1 + (back < 7)))
            for back in range(16)
        ]
        self.write(".claude/projects/x/s1.jsonl", lines)
        self.collect()
        report = Reporter(self.options).document(7, None, NOW)
        self.assertEqual((report["totals"]["tokens"], report["previous"]["tokens"]), (7 * 210, 7 * 110))
        self.assertIsNone(Reporter(self.options).document(30, None, NOW)["previous"])

    def test_nothing_was_collected(self):
        self.collect()
        report = Reporter(self.options).document()
        self.assertEqual(report["totals"]["requests"], 0)
        self.assertEqual([notice["title"] for notice in report["notices"]], ["No T3 Code database found"])


if __name__ == "__main__":
    unittest.main()
