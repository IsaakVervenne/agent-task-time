import contextlib
import io
import os
import socket
import sqlite3
import threading
import unittest
from unittest import mock

from agent_task_time import settings
from agent_task_time.cli import keep_collecting, main
from agent_task_time.collect import collect, t3_migration
from agent_task_time.common import LockedError, single_instance
from agent_task_time.report import Reporter
from agent_task_time.settings import SettingsError

from .helpers import HomeTest, claude_line


class CommandTest(HomeTest):
    def run_main(self, *arguments):
        out, error = io.StringIO(), io.StringIO()
        variables = {"HOME": str(self.home), "USERPROFILE": str(self.home), "CLAUDE_CONFIG_DIR": "", "CODEX_HOME": ""}
        with mock.patch.dict(os.environ, variables), contextlib.redirect_stdout(out), contextlib.redirect_stderr(error):
            code = main([*arguments, "--data-dir", str(self.data)])
        return code, out.getvalue(), error.getvalue()

    def test_collect(self):
        self.write(".claude/projects/x/s1.jsonl", [claude_line("1")])
        code, out, _ = self.run_main("collect")
        self.assertEqual(code, 0)
        self.assertIn("T3 Code: not found, Claude Code: read, Codex: not found", out)

    def test_nothing_found_says_where_it_looked(self):
        code, out, _ = self.run_main("collect")
        self.assertEqual(code, 0)
        self.assertIn(str(self.home / ".t3" / "userdata" / "statev2.sqlite"), out)
        self.assertIn(str(self.home / ".claude" / "projects"), out)
        self.assertIn("for the first time", out)
        self.assertNotIn("for the first time", self.run_main("collect")[1])

    def test_ctrl_c_while_reading(self):
        with mock.patch("agent_task_time.cli.collect", side_effect=KeyboardInterrupt):
            code, _, error = self.run_main("collect")
        self.assertEqual((code, error), (130, "Stopped.\n"))

    def test_a_failure_does_not_end_the_program_and_is_on_the_page(self):
        self.write(".claude/projects/x/s1.jsonl", [claude_line("1")])
        self.collect()
        with mock.patch("agent_task_time.collect.compute_time", side_effect=RuntimeError("odd data")):
            code, _, error = self.run_main("collect")
            self.assertEqual(code, 1)
            self.assertIn("odd data", error)
            stop = threading.Event()
            with contextlib.redirect_stderr(io.StringIO()):
                thread = threading.Thread(target=keep_collecting, args=(self.options, 0.0005, stop), daemon=True)
                thread.start()
                thread.join(0.5)
                self.assertTrue(thread.is_alive())
                stop.set()
                thread.join(10)
        report = Reporter(self.options).document()
        self.assertIn("The last collection failed", [notice["title"] for notice in report["notices"]])
        self.collect()
        self.assertIsNone(Reporter(self.options).document()["failure"])

    def test_a_port_is_checked_before_anything_is_read(self):
        with socket.create_server(("127.0.0.1", 0)) as taken:
            code, _, error = self.run_main("--port", str(taken.getsockname()[1]))
        self.assertEqual(code, 1)
        self.assertIn("cannot be used", error)
        self.assertFalse(self.data.exists())
        with self.assertRaises(SystemExit):
            self.run_main("--port", "99999")

    def test_wrong_settings(self):
        self.data.mkdir()
        for text in ("{", "[]", '{"nonsense": 1}', '{"projects": ["x"]}', '{"claude_dirs": [1]}'):
            self.data.joinpath("settings.json").write_text(text, encoding="utf-8")
            with self.subTest(text=text), self.assertRaises(SettingsError):
                settings.load(self.data, self.home)
        self.assertEqual(self.run_main("collect")[0], 2)

    def test_two_collections_at_once(self):
        self.collect()
        with single_instance(self.data), self.assertRaises(LockedError):
            collect(self.options)

    def test_folders_from_the_environment(self):
        environ = {"CLAUDE_CONFIG_DIR": str(self.home / "one"), "CODEX_HOME": str(self.home / "two")}
        with mock.patch("pathlib.Path.home", lambda: self.home):
            found = settings.load(self.data, None, environ)
        self.assertEqual((found.claude_dirs, found.codex_dirs), ([self.home / "one"], [self.home / "two"]))

    def test_a_database_in_wal_mode_is_not_written(self):
        """T3 Code keeps its database in WAL mode. Its own files stay the same when it is open, as it normally is."""
        path = self.home / "wal.sqlite"
        with contextlib.closing(sqlite3.connect(path)) as writer:
            writer.execute("PRAGMA journal_mode = WAL")
            writer.execute("CREATE TABLE effect_sql_migrations (migration_id INTEGER)")
            writer.execute("INSERT INTO effect_sql_migrations VALUES (5)")
            writer.commit()
            names = sorted(self.home.iterdir())
            content = {name: name.read_bytes() for name in names if name.suffix != ".sqlite-shm"}
            self.assertEqual(t3_migration(path), 5)
            self.assertEqual(sorted(self.home.iterdir()), names)
            self.assertEqual({name: name.read_bytes() for name in content}, content)


if __name__ == "__main__":
    unittest.main()
