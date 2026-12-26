"""Reading T3 Code's database: what is kept, what is left out, and what happens when its format is not known."""

import sqlite3
import subprocess
import unittest

from agent_task_time.collect import T3_TESTED, database
from agent_task_time.demo import P
from agent_task_time.t3db import canonical_remote, count_diff, output_markers

from .helpers import T3Home, at, claude_line


class CollectTest(T3Home):
    def test_new_redaction_rules_also_clean_what_is_stored(self):
        """Also when T3 Code is gone, and in the free space of the file."""
        self.simple_thread("a")
        self.item("i", "a", "r-a", "command_execution", 1, 2, input="ls", output="ok")
        self.collect()
        connection = sqlite3.connect(database(self.data))
        with connection:
            connection.execute("UPDATE t3_items SET command = ?", ("ssh host claude -p 'the LETTER'",))
            connection.execute("DELETE FROM t3_state WHERE key = 'redaction_rules'")
        connection.close()
        self.t3.close()
        (self.home / ".t3" / "userdata" / "statev2.sqlite").unlink()
        self.assertEqual(self.collect()["t3"]["state"], "missing")
        self.assertEqual(self.query("SELECT command FROM t3_items"), [("ssh host claude -p <text>",)])
        for path in self.data.glob("stats.sqlite*"):
            self.assertNotIn(b"LETTER", path.read_bytes(), path.name)

    def test_only_changed_threads_are_read_again(self):
        self.simple_thread("old", at(0))
        self.simple_thread("new", at(30))
        self.assertEqual(self.collect()["t3"]["state"], "ok")
        self.t3.execute(f"UPDATE {P}runs SET status = 'failed'")
        self.collect(full=False)
        self.assertEqual(
            self.query("SELECT thread_id, status FROM t3_runs ORDER BY 1"), [("new", "failed"), ("old", "completed")]
        )

    def test_a_deleted_thread_keeps_its_facts(self):
        self.simple_thread("a")
        self.item("i", "a", "r-a", "reasoning", 1, 2)
        self.collect()
        self.thread("a", at(40), deleted_at=at(40), title="Deleted thread")
        for table in ("runs", "messages", "turn_items"):
            self.t3.execute(f"DELETE FROM {P}{table}")
        self.collect()
        self.assertEqual(self.query("SELECT title, deleted_at FROM t3_threads"), [("A title", at(40))])
        for table in ("t3_runs", "t3_messages", "t3_items"):
            self.assertEqual(self.query(f"SELECT count(*) FROM {table}"), [(1,)], table)

    def test_prompts_output_and_secrets_are_not_stored(self):
        self.simple_thread("a")
        secret = "hunter2" + "Zz"
        shell = {"thread": "a", "run": "r-a", "kind": "command_execution", "start": 1, "end": 2}
        self.item("1", **shell, input=f"deploy --token {secret}", output="OUTPUT TEXT")
        self.item("2", "a", "r-a", "dynamic_tool", 1, 2, toolName="Read", input={"path": "ARGUMENT TEXT"})
        self.item(
            "3", "a", "r-a", "error", 2, 3, status="failed", failure={"class": "usage_limit", "message": "ERROR TEXT"}
        )
        self.collect()
        self.assertEqual(
            self.query("SELECT command FROM t3_items WHERE item_id = '1'"), [("deploy --token <redacted>",)]
        )
        stored = b"".join(path.read_bytes() for path in self.data.iterdir())
        for text in (secret, "PROMPT TEXT", "OUTPUT TEXT", "ARGUMENT TEXT", "ERROR TEXT"):
            self.assertNotIn(text.encode(), stored)

    def test_an_imported_thread_has_no_pull_requests(self):
        self.simple_thread("a")
        self.t3.execute(f"UPDATE {P}threads SET payload_json = json_remove(payload_json, '$.pullRequests')")
        self.assertEqual(self.collect()["t3"]["state"], "ok")

    def test_a_project_is_its_git_remote(self):
        for command in (["init", "-q"], ["remote", "add", "origin", "git@example.com:Owner/Repo.git"]):
            subprocess.run(["git", "-C", self.folder, *command], check=True, capture_output=True)
        self.collect()
        self.assertEqual(self.query("SELECT project_key FROM t3_projects"), [("example.com/owner/repo",)])


class UnknownFormatTest(T3Home):
    def setUp(self):
        super().setUp()
        self.simple_thread("a")
        self.collect()

    def test_a_change_in_the_format_stops_the_source_and_keeps_the_data(self):
        changes = {
            "no column updated_at": f"ALTER TABLE {P}threads RENAME COLUMN updated_at TO changed_at",
            "missing": f"ALTER TABLE {P}subagents RENAME TO {P}agents",
            "no index for": f"DROP INDEX {P}runs_thread_ordinal_idx",
            "unknown value 'robot'": f"UPDATE {P}messages SET payload_json = replace(payload_json, '\"user\"', '\"robot\"')",
            "userMessageId: absent": f"UPDATE {P}runs SET payload_json = replace(payload_json, 'userMess', 'usrMess')",
            "unknown value 'paused'": f"UPDATE {P}runs SET status = 'paused'",
        }
        for expected, change in changes.items():
            with self.subTest(change=change):
                backup = sqlite3.connect(":memory:")
                self.t3.backup(backup)
                self.t3.execute("PRAGMA legacy_alter_table = 1")
                self.t3.execute(change)
                found = self.collect()["t3"]
                self.assertEqual(found["state"], "unknown_format")
                self.assertIn(expected, found["detail"])
                self.assertEqual(self.query("SELECT status FROM t3_runs"), [("completed",)])
                backup.backup(self.t3)
                backup.close()
        self.assertEqual(self.collect()["t3"]["state"], "ok")

    def test_a_value_of_another_type_stops_the_source_and_not_the_rest(self):
        self.simple_thread("a")
        self.write(".claude/projects/x/s1.jsonl", [claude_line("1")])
        for change in (
            f"{P}threads SET payload_json = json_set(payload_json, '$.pullRequests', json('[\"x\"]'))",
            f"{P}messages SET payload_json = json_set(payload_json, '$.notification', 'x')",
            f"{P}runs SET completed_at = 5",
        ):
            with self.subTest(change=change):
                self.t3.execute("BEGIN")
                self.t3.execute(f"UPDATE {change}")
                self.t3.execute("COMMIT")
                status = self.collect()
                self.assertEqual((status["t3"]["state"], status["claude"]["state"]), ("unknown_format", "ok"))
                self.simple_thread("a")
        self.assertEqual(self.collect()["t3"]["state"], "ok")

    def test_a_newer_migration_is_reported(self):
        self.assertFalse(self.collect()["t3"]["newer"])
        self.migrate(T3_TESTED + 1)
        found = self.collect()["t3"]
        self.assertEqual((found["state"], found["newer"], found["migration"]), ("ok", True, T3_TESTED + 1))

    def test_a_file_that_is_no_database(self):
        self.t3.close()
        self.options.t3_database.write_bytes(b"not a database, but long enough to be read as one" * 100)
        self.assertEqual(self.collect()["t3"]["state"], "failed")
        self.assertEqual(self.query("SELECT count(*) FROM t3_runs"), [(1,)])


class HelperTest(unittest.TestCase):
    def test_canonical_remote(self):
        for url, key in (
            ("https://github.com/Owner/Repo.git\n", "github.com/owner/repo"),
            ("https://user:pw@github.com/Owner/Repo/", "github.com/owner/repo"),
            ("ssh://git@host:2222/a/b/c.git", "host/a/b/c"),
            ("/srv/git/repo.git", None),
            ("C:/git/repo", None),
        ):
            with self.subTest(url=url):
                self.assertEqual(canonical_remote(url), key)

    def test_count_diff(self):
        self.assertEqual(count_diff("@@ -1 +1,2 @@\n-a\n+b\n+c\n\\ No newline at end of file"), (2, 1, 1))
        self.assertIsNone(count_diff("File created"))

    def test_output_markers(self):
        self.assertEqual(output_markers("Command timed out after 2m 5s")["timeout_cap_s"], 125)
        self.assertEqual(output_markers("done"), {"timed_out": 0})


if __name__ == "__main__":
    unittest.main()
