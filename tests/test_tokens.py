"""Transcripts and rollouts: every request counts once, has a price and belongs to a project and an account."""

import json
import subprocess
import unittest

from agent_task_time.collect import PRICES

from .helpers import HomeTest, T3Home, at, claude_line

TOTALS = "SELECT count(*), sum(input), sum(cache_read), sum(cache_write_5m), sum(cache_write_1h), sum(output) FROM token_events"
PLACES = "SELECT project_key, account FROM token_attribution ORDER BY event_key"


def codex_lines(response="r1", moment=None, used=12.5):
    usage = {"input_tokens": 1000, "cached_input_tokens": 600, "output_tokens": 50, "reasoning_output_tokens": 20}
    limits = {"primary": {"used_percent": used, "resets_at": 1893510000}}
    rows = (
        ("session_meta", {"id": "c1", "cwd": "/work/app"}),
        ("turn_context", {"model": "gpt-6.3-astra", "cwd": "/work/app"}),
        ("token_usage_record", {"response_id": response, "usage": usage}),
        ("event_msg", {"type": "token_count", "rate_limits": limits}),
    )
    return [{"type": kind, "timestamp": moment or at(1), "payload": payload} for kind, payload in rows]


class ClaudeTest(HomeTest):
    def test_copies_of_a_request_count_once(self):
        line = claude_line("1", output_tokens=5)
        self.write(".claude/projects/-work-app/s1.jsonl", [line, claude_line("1"), claude_line("2")])
        self.write(".claude/projects/-work-app/s2.jsonl", [claude_line("1", session="s2")])
        status = self.collect()
        self.assertTrue(status["conserved"])
        self.assertEqual(self.query(TOTALS), [(2, 20, 0, 0, 0, 200)])
        self.collect(full=False)
        self.assertEqual(self.query(TOTALS)[0][0], 2)

    def test_only_new_lines_are_read(self):
        path = self.write(".claude/projects/-work-app/s1.jsonl", [claude_line("1")])
        self.collect()
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(claude_line("2"))[:40])  # Claude Code is still writing this line
        self.collect(full=False)
        self.assertEqual(self.query(TOTALS)[0][0], 1)
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(claude_line("2"))[40:] + "\n")
        self.collect(full=False)
        self.assertEqual(self.query(TOTALS)[0][0], 2)

    def test_cost_by_kind_of_token(self):
        split = {"ephemeral_5m_input_tokens": 1000, "ephemeral_1h_input_tokens": 2000}
        usage = {"cache_read_input_tokens": 5000, "cache_creation_input_tokens": 3000, "cache_creation": split}
        self.write(".claude/projects/-work-app/s1.jsonl", [claude_line("1", **usage)])
        self.collect()
        price = json.loads(PRICES.read_bytes())["document"]["claude-opus-5-6"]
        expected = (
            10 * price["input_cost_per_token"]
            + 100 * price["output_cost_per_token"]
            + 5000 * price["cache_read_input_token_cost"]
            + 1000 * price["cache_creation_input_token_cost"]
            + 2000 * price["cache_creation_input_token_cost_above_1hr"]
        )
        self.assertAlmostEqual(self.query("SELECT cost FROM token_events")[0][0], expected)

    def test_what_has_no_price_stays_without_one(self):
        lines = [claude_line("1", model="some-new-model"), claude_line("2", speed="fast")]
        other = claude_line("3")
        other["message"]["id"] = "0b5c"  # not an id of Anthropic: another provider under Claude's name
        self.write(".claude/projects/-work-app/s1.jsonl", [*lines, other])
        self.collect()
        self.assertEqual(self.query("SELECT cost FROM token_events"), [(None,)] * 3)

    def test_accounts_by_folder_and_settings(self):
        for folder in (".claude", ".claude-work"):
            self.write(f"{folder}/projects/-work-app/{folder}.jsonl", [claude_line(folder)])
        self.collect()
        self.assertEqual(self.query(PLACES), [("app", "Claude work"), ("app", "Claude")])
        self.data.joinpath("settings.json").write_text(
            '{"account_names": {"~/.claude-work": "Office"}, "projects": {"/work": "Everything"}}', encoding="utf-8"
        )
        self.collect()
        self.assertEqual(self.query(PLACES), [("Everything", "Office"), ("Everything", "Claude")])


class FolderTest(HomeTest):
    def places(self, *folders):
        lines = [claude_line(str(number), cwd=str(folder)) for number, folder in enumerate(folders)]
        self.write(".claude/projects/x/s1.jsonl", lines)
        self.collect()
        return [key for key, _ in self.query(PLACES)]

    def test_the_repository_is_the_project(self):
        root = self.home / "code" / "Tool"
        (root / "src").mkdir(parents=True)
        subprocess.run(["git", "init", "-q", root], check=True, capture_output=True)
        plain = self.home / "notes"
        plain.mkdir()
        self.assertEqual(
            self.places(root / "src", root, plain, self.home, self.home / "gone"),
            ["tool", "tool", "notes", "(home folder)", "gone"],
        )

    def test_a_linked_worktree_belongs_to_its_repository(self):
        root, tree = self.home / "tool", self.home / "elsewhere"
        for folder in (root / ".git" / "worktrees" / "elsewhere", tree):
            folder.mkdir(parents=True)
        (tree / ".git").write_text(f"gitdir: {root / '.git' / 'worktrees' / 'elsewhere'}\n", encoding="utf-8")
        self.assertEqual(self.places(tree), ["tool"])


class CodexTest(HomeTest):
    def test_requests_and_limits(self):
        self.write(".codex/sessions/2030/01/01/rollout-c1.jsonl", codex_lines())
        self.write(".codex/archived_sessions/rollout-c1.jsonl", codex_lines())  # the same one, moved
        self.assertEqual(self.collect()["codex"]["files"], 2)
        self.assertEqual(self.query(TOTALS), [(1, 400, 600, 0, 0, 50)])
        self.assertEqual(self.query(PLACES), [("app", "Codex")])
        self.assertEqual(self.query("SELECT provider_instance_id, used_percent FROM limit_obs"), [("codex", 12.5)])

    def test_a_version_without_records(self):
        """Codex before 0.153.0 only wrote a running total."""
        lines = [line for line in codex_lines() if line["type"] != "token_usage_record"]
        lines[0]["payload"]["cli_version"] = "0.152.0"
        for minute, (total, output) in enumerate(((1000, 50), (1000, 50), (1500, 70)), 2):
            usage = {"input_tokens": total, "cached_input_tokens": total - 400, "output_tokens": output}
            payload = {"type": "token_count", "info": {"total_token_usage": usage}}
            lines.append({"type": "event_msg", "timestamp": at(minute), "payload": payload})
        self.write(".codex/sessions/rollout-c1.jsonl", lines)
        self.write(".codex/archived_sessions/rollout-c1.jsonl", lines)
        self.assertTrue(self.collect()["conserved"])
        self.assertEqual(self.query(TOTALS), [(2, 400, 1100, 0, 0, 70)])
        self.assertEqual(self.query("SELECT count(*) FROM token_events WHERE cost > 0"), [(2,)])


class ThreadTest(T3Home):
    def test_a_session_of_a_thread_has_its_task_and_account(self):
        self.simple_thread("a", instance="claudeAgent_work")
        self.session("a", "s1", "claudeAgent_work")
        self.write(
            ".claude/projects/x/s1.jsonl", [claude_line("1", moment=at(1)), claude_line("2", "s2", cwd="/other")]
        )
        self.collect()
        self.assertEqual(
            self.query("SELECT project_key, account, task_thread_id FROM token_attribution ORDER BY event_key"),
            # The second session is no thread, but this folder is known to be of that account.
            [("example_app", "Claude work", "a"), ("other", "Claude work", None)],
        )


if __name__ == "__main__":
    unittest.main()
