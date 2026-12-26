import datetime as dt
import re
import sqlite3
import unittest
from unittest import mock

from agent_task_time import power, triggers
from agent_task_time import timemodel as tm
from agent_task_time.t3db import SCHEMA as T3_SCHEMA

ENV = "here"
START = dt.datetime(2030, 1, 1, tzinfo=dt.timezone.utc)
MOVED = {"timed_out": 1, "timeout_form": "moved_to_background", "timeout_cap_s": 600, "background_form": "timeout"}

# host_config.py names the wrappers of the real hosts, so these tests bring their own.
WRAPPER = mock.patch.object(tm, "REMOTE_WRAPPER", re.compile("example-remote"))


def at(minute):
    return None if minute is None else tm.to_iso(tm.to_ms(START.isoformat()) + round(minute * 60_000))


@WRAPPER
class TimeModelTest(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.executescript(T3_SCHEMA)
        self.count = 0

    def insert(self, table, **columns):
        columns = {"env": ENV, **columns}
        marks = ", ".join("?" * len(columns))
        self.db.execute(f"INSERT OR REPLACE INTO {table} ({', '.join(columns)}) VALUES ({marks})", (*columns.values(),))

    def thread(self, name, root=None, relationship=None, updated=0):
        self.insert(
            "t3_threads",
            thread_id=name,
            root_thread_id=root or name,
            relationship=relationship or ("subagent" if root else None),
            project_id="p",
            title="",
            created_by="user",
            creation_source="web",
            created_at=at(0),
            updated_at=at(updated),
        )

    def run_(self, name, thread, requested, started, completed, trigger=triggers.ME):
        self.count += 1
        self.insert(
            "t3_runs",
            run_id=name,
            thread_id=thread,
            ordinal=self.count,
            model="m",
            status="completed" if completed is not None else "running",
            requested_at=at(requested),
            started_at=at(started),
            completed_at=at(completed),
            trigger_message_id=f"m-{name}",
            trigger_category=trigger,
        )

    def item(self, name, thread, run, kind, start, end, **details):
        self.insert(
            "t3_items",
            item_id=name,
            thread_id=thread,
            run_id=run,
            type=kind,
            status="completed",
            started_at=at(start),
            completed_at=at(end),
            **details,
        )

    def shell(self, name, run, start, end, command, thread="root", **details):
        details = {"command": command, "command_programs": command.split()[0], **details}
        self.item(name, thread, run, "command_execution", start, end, **details)

    def subagent(self, name, child, start, end, parent="root", origin="app_owned", status=None):
        self.insert(
            "t3_subagents",
            subagent_id=name,
            thread_id=parent,
            child_thread_id=child,
            origin=origin,
            status=status or ("completed" if end is not None else "running"),
            started_at=at(start),
            completed_at=at(end),
        )

    def compute(self, **options):
        count = tm.compute_time(self.db, ENV, **options)
        for run_id, wall, queue, execution in self.db.execute(
            "SELECT run_id, wall_s, queue_s, execution_s FROM run_time"
        ):
            parts = self.db.execute("SELECT total(seconds) FROM run_time_category WHERE run_id = ?", (run_id,))
            self.assertAlmostEqual(parts.fetchone()[0], wall, msg=run_id)
            self.assertAlmostEqual(queue + execution, wall, msg=run_id)
        return count

    def minutes(self, sql, *values):
        return {key: round(seconds / 60, 3) for key, seconds in self.db.execute(sql, values)}

    def run_parts(self, run):
        return self.minutes("SELECT category, seconds FROM run_time_category WHERE run_id = ?", run)

    def task_parts(self, root="root"):
        return self.minutes("SELECT category, seconds FROM task_time_category WHERE root_thread_id = ?", root)

    def task(self, root="root"):
        """(task time, elapsed, agent time) in minutes."""
        row = self.db.execute("SELECT task_s, elapsed_s, agent_s FROM task_time WHERE root_thread_id = ?", (root,))
        return tuple(round(seconds / 60, 3) for seconds in row.fetchone())

    def test_overlapping_items_go_to_the_highest_category(self):
        self.thread("root")
        self.run_("r", "root", 0, 1, 21)
        self.item("think", "root", "r", "reasoning", 0, 5)  # starts before the run: clipped
        self.item("sub", "root", "r", "subagent", 3, 99)  # outlives the run: clipped
        self.item("read", "root", "r", "dynamic_tool", 6, 8, tool_name="Read")
        self.shell("git", "r", 7, 10, "git fetch")
        self.shell("test", "r", 9, 14, "example-remote npm test")
        self.item("ask", "root", "r", "user_input_request", 13, 15)
        self.item("todo", "root", "r", "todo_list", 1, 21)  # not an activity
        self.compute()
        self.assertEqual(
            self.run_parts("r"),
            {
                tm.QUEUE: 1,
                tm.THINKING: 2,
                tm.SUBAGENT: 9,  # 3-6 and 15-21
                tm.TOOLS: 1,
                tm.OTHER_SHELL: 2,
                tm.REMOTE_TESTS: 4,
                tm.WAITING_ON_ME: 2,
            },
        )
        self.assertEqual(self.task(), (19, 21, 20))  # my answer took 2 minutes of the run: not task time

    def test_time_without_an_item_is_unclassified(self):
        self.thread("root")
        self.run_("r", "root", 0, 0, 10)
        self.item("write", "root", "r", "assistant_message", 4, None)  # never closed: until the end of the run
        self.compute()
        self.assertEqual(self.run_parts("r"), {tm.UNCLASSIFIED: 4, tm.WRITING: 6})

    def asleep(self, *spans, env=ENV):
        self.db.executescript(power.SCHEMA)
        self.db.execute("DELETE FROM host_standby")
        for start, end in spans:
            self.insert("host_standby", env=env, started_at=at(start), ended_at=at(end), kind="standby")

    def test_standby_is_not_in_a_run(self):
        self.thread("root")
        self.run_("r", "root", 0, 5, 100)
        self.shell("test", "r", 10, 80, "pytest")
        self.item("think", "root", "r", "reasoning", 80, 100)
        self.shell("wait", "r", 80, 90, "sleep 600")
        self.asleep((2, 4), (20, 70), (85, 88), (99, 120))
        self.compute()
        parts = {tm.QUEUE: 3, tm.UNCLASSIFIED: 5, tm.LOCAL_TESTS: 20, tm.POLL: 7, tm.THINKING: 9}
        self.assertEqual(self.run_parts("r"), parts)
        self.assertEqual(self.task(), (44, 100, 41))  # elapsed time is calendar time
        self.assertEqual(self.minutes("SELECT item_id, seconds FROM wait_items"), {"wait": 7})
        spans = self.db.execute("SELECT started_at, ended_at FROM task_span ORDER BY 1").fetchall()
        self.assertEqual(spans, [(at(0), at(2)), (at(4), at(20)), (at(70), at(85)), (at(88), at(99))])

    def test_standby_in_pauses_only_where_they_are_task_time(self):
        self.thread("root")
        self.run_("r1", "root", 0, 0, 10)
        self.run_("r2", "root", 60, 60, 70, triggers.BACKGROUND)
        self.run_("r3", "root", 100, 100, 110, triggers.ME)
        self.asleep((20, 50), (75, 95))
        self.compute()
        parts = self.task_parts()
        self.assertEqual((parts[tm.GAP_BACKGROUND], parts[tm.MY_RESPONSE]), (20, 30))
        self.assertEqual(self.task(), (50, 110, 30))

    def test_standby_that_is_known_later_changes_only_its_tasks(self):
        for name, start in (("root", 0), ("other", 200)):
            self.thread(name)
            self.run_(f"r-{name}", name, start, start, start + 100)
        self.assertEqual(self.compute(), 2)
        self.asleep((10, 20), env="elsewhere")
        self.assertEqual(self.compute(), 0)
        self.asleep((10, 20), (120, 180))
        self.assertEqual(self.compute(), 1)
        self.assertEqual((self.task()[0], self.task("other")[0]), (90, 100))
        self.assertEqual(self.compute(), 0)

    def test_a_run_that_never_started_is_only_queue(self):
        self.thread("root")
        self.run_("r", "root", 0, None, 4)
        self.compute()
        self.assertEqual(self.run_parts("r"), {tm.QUEUE: 4})
        self.assertEqual(self.task(), (4, 4, 0))

    def test_a_run_that_still_runs_is_counted_but_not_timed(self):
        self.thread("root")
        self.run_("r1", "root", 0, 0, 4)
        self.run_("r2", "root", 5, 5, None)
        self.compute()
        self.assertEqual(self.task(), (4, 4, 4))
        self.assertEqual(self.db.execute("SELECT runs, open_runs FROM task_time").fetchall(), [(1, 1)])
        self.assertEqual(self.task_parts()[tm.MY_RESPONSE], 1)

    def test_a_native_subagent_counts_once_in_agent_time(self):
        self.thread("root")
        self.run_("r", "root", 0, 0, 10)
        self.item("sub", "root", "r", "subagent", 2, 8)
        self.thread("child", "root")
        self.subagent("s", "child", 2, 8, origin="provider_native")
        self.item("c1", "child", None, "reasoning", 2, 4)
        self.shell("c2", None, 4, 7, "pytest", thread="child")
        self.compute()
        self.assertEqual(self.run_parts("child"), {tm.THINKING: 2, tm.LOCAL_TESTS: 3, tm.UNCLASSIFIED: 1})
        self.assertEqual(self.run_parts("r"), {tm.UNCLASSIFIED: 4, tm.SUBAGENT: 6})
        self.assertEqual(self.task(), (10, 10, 16))

    def test_a_native_subagent_without_times_in_its_row_uses_its_items(self):
        self.thread("root")
        self.run_("r", "root", 0, 0, 10)
        self.thread("child", "root")
        self.subagent("s", "child", None, None, origin="provider_native", status="interrupted")
        self.item("c1", "child", None, "reasoning", 3, 4)
        self.item("c2", "child", None, "reasoning", 6, 7)
        self.compute()
        self.assertEqual(self.run_parts("child"), {tm.THINKING: 2, tm.UNCLASSIFIED: 2})

    def test_a_resumed_native_subagent_keeps_its_earlier_work_without_the_pause(self):
        self.thread("root")
        self.run_("r", "root", 0, 0, 200)
        self.thread("child", "root")
        self.subagent("s", "child", 100, 105, origin="provider_native")  # T3 moved the start on resume
        self.item("c1", "child", None, "reasoning", 1, 4)
        self.item("c2", "child", None, "reasoning", 100, 105)
        self.compute()
        self.assertEqual(self.run_parts("child"), {tm.THINKING: 8})

    def test_gaps_by_trigger(self):
        for trigger, category, in_task in (
            (triggers.ME, tm.MY_RESPONSE, False),
            (triggers.IDLE_COMPACTION, tm.MY_RESPONSE, False),
            (triggers.SUBAGENT_DONE, tm.GAP_SUBAGENTS, True),
            (triggers.SUBAGENT_QUESTION, tm.GAP_SUBAGENTS, True),
            (triggers.BACKGROUND, tm.GAP_BACKGROUND, True),
            (triggers.PR_UPDATE, tm.GAP_CI, True),
            (triggers.LIMIT_RESUME, tm.GAP_LIMIT, True),
            (triggers.SCHEDULED, tm.GAP_SCHEDULED, False),
            (triggers.AGENT_MESSAGE, tm.GAP_OTHER, True),
            (triggers.T3_RESTART, tm.GAP_OTHER, True),
            (triggers.LINK_RESULT, tm.GAP_OTHER, True),
            (triggers.OTHER, tm.GAP_OTHER, True),
        ):
            with self.subTest(trigger=trigger):
                self.thread(trigger)
                self.run_(f"{trigger} 1", trigger, 0, 0, 2)
                self.run_(f"{trigger} 2", trigger, 7, 7, 8, trigger)
                self.compute()
                self.assertEqual(self.task_parts(trigger), {tm.UNCLASSIFIED: 3, category: 5})
                self.assertEqual(self.task(trigger), (8 if in_task else 3, 8, 3))

    def test_my_gap_is_split_where_the_last_subagent_finished(self):
        self.thread("root")
        self.run_("r1", "root", 0, 0, 10)
        self.run_("r2", "root", 60, 60, 61)
        for name, start, end in (("a", 5, 20), ("b", 6, 30), ("done", 1, 9)):
            self.thread(name, "root")
            self.subagent(f"s-{name}", name, start, end)
            self.run_(f"r-{name}", name, start, start, end, triggers.DELEGATE_BRIEF)
        self.compute()
        self.assertEqual(
            self.db.execute("SELECT category, started_at, ended_at FROM gap_time ORDER BY started_at").fetchall(),
            [(tm.GAP_SUBAGENTS, at(10), at(30)), (tm.MY_RESPONSE, at(30), at(60))],
        )
        self.assertEqual(self.task(), (31, 61, 11 + 15 + 24 + 8))

    def test_my_gap_is_not_split_by_a_subagent_that_outlives_it(self):
        self.thread("root")
        self.run_("r1", "root", 0, 0, 10)
        self.run_("r2", "root", 20, 20, 21)
        self.thread("child", "root")
        self.subagent("s", "child", 5, None)
        self.run_("c", "child", 5, 5, None, triggers.DELEGATE_BRIEF)
        self.compute()
        self.assertEqual(self.task_parts()[tm.GAP_SUBAGENTS], 10)
        self.assertNotIn(tm.MY_RESPONSE, self.task_parts())

    def test_a_gap_in_a_child_does_not_add_to_the_task_time(self):
        self.thread("root")
        self.run_("r1", "root", 0, 0, 10)
        self.run_("r2", "root", 40, 40, 41, triggers.SUBAGENT_DONE)
        self.thread("child", "root")
        self.subagent("s", "child", 9, 40)
        self.run_("c1", "child", 9, 9, 12, triggers.DELEGATE_BRIEF)
        self.run_("c2", "child", 32, 32, 40, triggers.BACKGROUND)
        self.compute()
        self.assertEqual(self.task_parts(), {tm.UNCLASSIFIED: 22, tm.GAP_SUBAGENTS: 30, tm.GAP_BACKGROUND: 20})
        self.assertEqual(self.task(), (41, 41, 22))
        main_only = self.minutes("SELECT category, main_seconds FROM task_time_category")
        self.assertEqual(main_only, {tm.UNCLASSIFIED: 11, tm.GAP_SUBAGENTS: 30, tm.GAP_BACKGROUND: 0})

    def test_two_short_runs_days_apart_are_not_slow(self):
        day = 24 * 60
        self.thread("paused")
        self.run_("p1", "paused", 0, 0, 2)
        self.run_("p2", "paused", 3 * day, 3 * day, 3 * day + 2)
        self.thread("slow")
        self.run_("s1", "slow", 0, 0, 30)
        self.compute()
        self.assertEqual(self.task("paused"), (4, 3 * day + 2, 4))
        ranked = self.db.execute("SELECT root_thread_id FROM task_time ORDER BY task_s DESC").fetchall()
        self.assertEqual(ranked, [("slow",), ("paused",)])

    def test_a_fork_is_mine_too(self):
        self.thread("root")
        self.run_("r", "root", 0, 0, 10)
        self.thread("fork", "root", relationship="fork")
        self.run_("f1", "fork", 100, 100, 105)
        self.run_("f2", "fork", 200, 200, 205)
        self.compute()
        self.assertEqual(self.task(), (20, 205, 20))  # neither the pause in the fork nor the one before it

    def test_a_message_queued_during_a_run_counts_once_in_the_task_time(self):
        self.thread("root")
        self.run_("r1", "root", 0, 0, 10)
        self.run_("r2", "root", 6, 10, 12)
        self.compute()
        self.assertEqual(self.run_parts("r2"), {tm.QUEUE: 4, tm.UNCLASSIFIED: 2})
        self.assertEqual(self.task(), (12, 12, 12))

    def test_wait_items(self):
        self.thread("root")
        self.run_("r", "root", 0, 0, 60)
        loop = {"command_programs": "until grep sleep"}
        self.shell("capped", "r", 0, 10, "until grep -q done log; do sleep 5; done", **loop, **MOVED)
        self.shell("poll", "r", 11, 12, "until grep -q done log; do sleep 5; done", **loop)
        self.shell("plain", "r", 12, 13, "git status")
        self.shell("known", "r", 20, 20.5, "npm run build", background_form="requested")
        self.shell("twin 1", "r", 41, 41.5, "npm run build", background_form="requested")
        self.shell("twin 2", "r", 42, 42.5, "npm run build", background_form="requested")
        self.shell("no notice", "r", 55, 55.5, "npm run build", background_form="requested")
        for minute, detail in ((15, "command"), (25, "monitor"), (40, "command"), (50, "command")):
            self.insert(
                "t3_messages",
                message_id=f"m{minute}",
                thread_id="root",
                role="user",
                created_by="agent",
                creation_source="provider",
                category=triggers.BACKGROUND,
                category_detail=detail,
                created_at=at(minute),
            )
        self.compute()
        self.assertEqual(
            self.db.execute(
                "SELECT item_id, category, hit_cap, cap_s, background_s / 60 FROM wait_items ORDER BY started_at"
            ).fetchall(),
            [
                ("capped", tm.POLL, 1, 600, 15),
                ("poll", tm.POLL, 0, None, None),
                ("known", tm.OTHER_SHELL, 0, None, 20),
                ("twin 1", tm.OTHER_SHELL, 0, None, None),  # one notice, two candidates
                ("twin 2", tm.OTHER_SHELL, 0, None, None),
                ("no notice", tm.OTHER_SHELL, 0, None, None),
            ],
        )

    def test_only_changed_tasks_are_computed_again(self):
        for name in ("a", "b"):
            self.thread(name)
            self.run_(f"r-{name}", name, 0, 0, None)
        self.assertEqual(self.compute(), 2)
        self.assertEqual(self.compute(), 0)
        self.db.execute("UPDATE t3_runs SET completed_at = ? WHERE run_id = 'r-a'", (at(5),))  # thread not touched
        self.assertEqual(self.compute(since=at(1)), 0)
        self.assertEqual(self.compute(), 1)
        self.assertEqual(self.task("a"), (5, 5, 5))
        self.thread("b", updated=9)
        self.assertEqual(self.compute(since=at(1)), 1)
        before = [
            self.db.execute(f"SELECT * FROM {table}").fetchall() for table in (*tm.TASK_TABLES, "run_time_category")
        ]
        self.assertEqual(self.compute(full=True), 2)
        after = [
            self.db.execute(f"SELECT * FROM {table}").fetchall() for table in (*tm.TASK_TABLES, "run_time_category")
        ]
        self.assertEqual(before, after)

    def test_a_thread_that_moves_to_another_task(self):
        for name in ("a", "b", "moving"):
            self.thread(name)
            self.run_(f"r-{name}", name, 0, 0, 5)
            self.shell(f"i-{name}", f"r-{name}", 0, 5, "sleep 300", thread=name)
        self.run_("again", "moving", 7, 7, 8)
        self.compute()
        self.thread("moving", "a")
        self.compute()
        self.assertEqual(self.task("a"), (6, 8, 11))
        self.assertEqual(self.db.execute("SELECT count(*) FROM task_time").fetchone(), (2,))
        self.assertEqual(self.db.execute("SELECT count(*) FROM run_time").fetchone(), (4,))

        self.thread("moving", "b")  # now both tasks exist before and after
        self.compute()
        self.assertEqual((self.task("a"), self.task("b")), ((5, 5, 5), (6, 8, 11)))
        self.assertEqual(self.db.execute("SELECT count(*) FROM wait_items").fetchone(), (3,))


@WRAPPER
class CategoryTest(unittest.TestCase):
    def test_command_category(self):
        for category, programs, command in (
            (tm.REMOTE_TESTS, "cd example-remote tail", "cd x && example-remote -k y | tail"),
            (tm.OTHER_SHELL, "cat", "cat scripts/example-remote"),
            (tm.LOCAL_TESTS, "cd pytest", "cd"),  # only the program name was kept
            (tm.LOCAL_TESTS, "cd npm", "cd x && npm run test:e2e"),
            (tm.LOCAL_TESTS, "npm", "npm --prefix web --silent run lint > log"),
            (tm.LOCAL_TESTS, "timeout npm", "timeout 600 npm test"),
            (tm.LOCAL_TESTS, "npx", "npx --yes vitest run"),
            (tm.LOCAL_TESTS, "uvx", "uvx ruff check ."),
            (tm.LOCAL_TESTS, "uv", "uv run --with x pytest -q"),
            (tm.LOCAL_TESTS, "python.exe", "C:/x/python.exe -m unittest"),
            (tm.LOCAL_TESTS, "python3", "python3 tests/test_x.py"),
            (tm.LOCAL_TESTS, "node", "node --test"),
            (tm.LOCAL_TESTS, "cargo", "cargo clippy"),
            (tm.LOCAL_TESTS, ".mvnw.cmd", "./mvnw.cmd -q test"),
            (tm.OTHER_SHELL, "npm", "npm ci; echo test"),
            (tm.OTHER_SHELL, "npm", "npm"),
            (tm.OTHER_SHELL, "npm", "npm run build"),
            (tm.OTHER_SHELL, "grep", "grep 'npm test' package.json"),
            (tm.OTHER_SHELL, "cargo", "cargo build"),
            (tm.OTHER_SHELL, "git gh", "git push; gh pr create"),
            (tm.OTHER_SHELL, "cat tail", "cat x | tail -5"),
            (tm.POLL, "until grep sleep", "until grep -q x log; do sleep 5; done"),
            (tm.POLL, "sleep ssh", "sleep 60; ssh host uptime"),
            (tm.POLL, "tail", "tail -n 5 -f log"),
            (tm.OTHER_SHELL, None, None),
        ):
            with self.subTest(command=command):
                self.assertEqual(tm.command_category(programs, command), category)

    def test_a_command_that_also_does_work_can_count_as_shell(self):
        with mock.patch.object(tm, "ONLY_PURE_WAITS", True):
            for category, programs, command in (
                (tm.OTHER_SHELL, "npm sleep curl", "npm run build && sleep 2 && curl -s x"),
                (tm.OTHER_SHELL, "npm tail", "npm start > log & tail -f log"),
                (tm.LOCAL_TESTS, "sleep pytest", "sleep 1; pytest"),
                (tm.POLL, "until curl sleep echo", "until curl -s x; do sleep 5; done; echo up"),
                (tm.POLL, "Start-Sleep", "Start-Sleep 60"),
            ):
                with self.subTest(command=command):
                    self.assertEqual(tm.command_category(programs, command), category)

    def test_tools(self):
        for name, category in (
            ("Monitor", tm.POLL),
            ("mcp__t3-code__t3_background_wait", tm.POLL),
            ("t3-code.t3_thread_wait", tm.POLL),
            ("Run schedule", tm.POLL),
            ("mcp__t3-code__schedule_task", tm.TOOLS),
            ("Read", tm.TOOLS),
            ("PowerShell", tm.OTHER_SHELL),
        ):
            with self.subTest(name=name):
                self.assertEqual(tm.item_category({"type": "dynamic_tool", "tool_name": name}), category)

    def test_every_listed_type_is_known_to_the_collector(self):
        from agent_task_time.t3db import ITEM_TYPES

        self.assertLessEqual(tm.TYPE_CATEGORY.keys(), ITEM_TYPES)


if __name__ == "__main__":
    unittest.main()
