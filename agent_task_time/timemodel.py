"""timemodel: where the time of each task went, computed from the t3_* tables only.

A task is a root thread with every thread below it. Four figures are never mixed:

- task time: the time a main thread ran or waited for its own work, or a subagent ran. My response time, scheduled waits
  and idle time are not in it. Parallel work counts once. This ranks the slowest tasks.
- elapsed: first run requested to last run completed, idle time included.
- agent time: the sum of all execution spans. Parallel work counts in full.
- the category split: every second of a run goes to one category, gaps between runs to what started the next run.

On a machine whose standby is known (power.py), standby, hibernation and power-off are not in the first and the last two.
Elapsed time and my response time are calendar time, so they keep it.

A run or gap that has not ended has no row yet; `task_time.open_runs` counts those. All sums are done in whole
milliseconds, so the parts of a run add up exactly.
"""

from __future__ import annotations

import datetime as dt
import re
import sqlite3
from collections import Counter, defaultdict
from collections.abc import Iterable
from pathlib import Path

from . import triggers
from .common import log
from .host_config import ONLY_PURE_WAITS, REMOTE_WRAPPER
from .limits import open_database
from .power import Standby
from .t3db import ACTIVE
from .t3db import SCHEMA as T3_SCHEMA

SCHEMA = """
CREATE TABLE IF NOT EXISTS run_time (       -- one row per ended run, and per ended native subagent thread
    env            TEXT NOT NULL,
    run_id         TEXT NOT NULL,           -- the thread id for a native subagent thread, which has no runs
    thread_id      TEXT NOT NULL,
    root_thread_id TEXT NOT NULL,
    kind           TEXT NOT NULL,           -- run or native_subagent
    requested_at   TEXT NOT NULL,
    started_at     TEXT,                    -- NULL: never started, all of it is queue
    completed_at   TEXT NOT NULL,
    wall_s         REAL NOT NULL,           -- queue_s + execution_s = the sum of run_time_category
    queue_s        REAL NOT NULL,
    execution_s    REAL NOT NULL,
    PRIMARY KEY (env, run_id)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS run_time_root ON run_time (env, root_thread_id);
CREATE TABLE IF NOT EXISTS run_time_category (
    env      TEXT NOT NULL,
    run_id   TEXT NOT NULL,
    category TEXT NOT NULL,                 -- queue or one of RUN_CATEGORIES
    seconds  REAL NOT NULL,
    PRIMARY KEY (env, run_id, category)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS gap_time (       -- the time before a run in which its thread did nothing
    env            TEXT NOT NULL,
    run_id         TEXT NOT NULL,           -- the run that ended the gap
    category       TEXT NOT NULL,           -- one of GAP_CATEGORIES; a split gap has two rows
    thread_id      TEXT NOT NULL,
    root_thread_id TEXT NOT NULL,
    started_at     TEXT NOT NULL,
    ended_at       TEXT NOT NULL,
    seconds        REAL NOT NULL,
    PRIMARY KEY (env, run_id, category)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS gap_time_root ON gap_time (env, root_thread_id);
CREATE TABLE IF NOT EXISTS wait_items (     -- poll waits, calls that hit the Bash cap, background commands
    env                 TEXT NOT NULL,
    item_id             TEXT NOT NULL,
    run_id              TEXT,
    thread_id           TEXT NOT NULL,
    root_thread_id      TEXT NOT NULL,
    category            TEXT NOT NULL,
    started_at          TEXT NOT NULL,
    seconds             REAL NOT NULL,      -- how long the call itself took
    hit_cap             INTEGER NOT NULL,   -- 1: ended by the Bash timeout
    cap_s               REAL,
    background_form     TEXT,
    background_ended_at TEXT,               -- of the T3 notice that matches it
    background_s        REAL,               -- NULL with a background_form: "background, duration unknown"
    PRIMARY KEY (env, item_id)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS wait_items_root ON wait_items (env, root_thread_id);
CREATE TABLE IF NOT EXISTS task_time (
    env                TEXT NOT NULL,
    root_thread_id     TEXT NOT NULL,
    first_requested_at TEXT,                -- NULL: nothing in the task has ended yet
    last_completed_at  TEXT,
    task_s             REAL NOT NULL,       -- task time, ranks the slowest tasks
    elapsed_s          REAL NOT NULL,
    agent_s            REAL NOT NULL,
    threads            INTEGER NOT NULL,
    runs               INTEGER NOT NULL,    -- ended runs; native subagent threads not included
    open_runs          INTEGER NOT NULL,    -- runs and native subagents that have not ended
    input_state        TEXT NOT NULL,       -- what the row was computed from; another value means recompute
    PRIMARY KEY (env, root_thread_id)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS task_time_category (
    env            TEXT NOT NULL,
    root_thread_id TEXT NOT NULL,
    category       TEXT NOT NULL,           -- queue, RUN_CATEGORIES and GAP_CATEGORIES
    seconds        REAL NOT NULL,           -- over all threads of the task; parallel work counts in full
    main_seconds   REAL NOT NULL,           -- the part in the root thread and its forks
    PRIMARY KEY (env, root_thread_id, category)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS task_span (      -- when the task time ran: disjoint spans that add up to task_time.task_s
    env            TEXT NOT NULL,
    root_thread_id TEXT NOT NULL,
    started_at     TEXT NOT NULL,
    ended_at       TEXT NOT NULL,
    PRIMARY KEY (env, root_thread_id, started_at)
) WITHOUT ROWID;
"""
TASK_TABLES = ("run_time", "gap_time", "wait_items", "task_time", "task_time_category", "task_span")
MODEL_VERSION = 2  # raise it when the rules change: every task is then computed again

QUEUE = "queue"
WAITING_ON_ME = "waiting on me"
REMOTE_TESTS = "remote tests"
LOCAL_TESTS = "local tests and lint"
OTHER_SHELL = "other shell"
POLL = "poll / background wait"
TOOLS = "MCP and built-in tools"
SUBAGENT = "subagent active"
THINKING = "thinking"
WRITING = "writing"
COMPACTION = "compaction"
UNCLASSIFIED = "unclassified"
# Highest first: where items overlap, the time goes to the first of these.
RUN_CATEGORIES = (
    WAITING_ON_ME,
    REMOTE_TESTS,
    LOCAL_TESTS,
    OTHER_SHELL,
    POLL,
    TOOLS,
    SUBAGENT,
    THINKING,
    WRITING,
    COMPACTION,
    UNCLASSIFIED,
)

MY_RESPONSE = "my response time"
GAP_SUBAGENTS = "waiting on subagents"
GAP_BACKGROUND = "waiting on background task"
GAP_CI = "waiting on CI/PR"
GAP_LIMIT = "waiting on limit reset"
GAP_SCHEDULED = "scheduled / idle"
GAP_OTHER = "other wake-up"
GAP_CATEGORIES = (MY_RESPONSE, GAP_SUBAGENTS, GAP_BACKGROUND, GAP_CI, GAP_LIMIT, GAP_SCHEDULED, GAP_OTHER)
NOT_TASK_TIME = {MY_RESPONSE, GAP_SCHEDULED}
# Triggers that are not listed here count as another wake-up.
GAP_OF_TRIGGER = {
    triggers.ME: MY_RESPONSE,
    triggers.IDLE_COMPACTION: MY_RESPONSE,  # T3 sends it because I came back
    triggers.SUBAGENT_DONE: GAP_SUBAGENTS,
    triggers.SUBAGENT_QUESTION: GAP_SUBAGENTS,
    triggers.BACKGROUND: GAP_BACKGROUND,
    triggers.PR_UPDATE: GAP_CI,
    triggers.LIMIT_RESUME: GAP_LIMIT,
    triggers.SCHEDULED: GAP_SCHEDULED,
}

TYPE_CATEGORY = {
    "user_input_request": WAITING_ON_ME,
    "approval_request": WAITING_ON_ME,
    "secret_request": WAITING_ON_ME,
    "link_request": WAITING_ON_ME,
    "handoff_request": WAITING_ON_ME,  # may this thread move to another environment?
    "file_change": TOOLS,
    "file_search": TOOLS,
    "web_search": TOOLS,
    "subagent": SUBAGENT,
    "reasoning": THINKING,
    "assistant_message": WRITING,
    "compaction": COMPACTION,
    # Not listed: records of an event (user_message, checkpoint, notification, handoff, …) and the todo list, which
    # stays open for as long as the agent has a plan.
}
WAIT_TOOLS = {"Monitor", "TaskOutput", "BashOutput", "t3_background_wait", "t3_thread_wait", "schedule"}
SHELL_TOOLS = {"PowerShell"}  # Claude on Windows; T3 files it as a tool, without its command

_TEST_PROGRAM = (
    r"pytest|py\.test|tox|nox|vitest|jest|mocha|playwright|ctest|bats|ruff|eslint|prettier|biome|tsc|mypy|pyright"
    r"|shellcheck|actionlint|hadolint|flake8|black|pylint|stylelint|markdownlint|yamllint"
)
TEST_PROGRAM = re.compile(_TEST_PROGRAM)
# Programs that run tests only with some arguments. `[^;&|]` keeps a match inside one command of the line.
TEST_ARGUMENTS = [
    (
        {"npm", "pnpm", "yarn", "bun"},
        (
            r"(?:npm|pnpm|yarn|bun)\s+(?:-\S+\s+(?:[^-\s;&|]\S*\s+)??)*(?:run(?:-script)?\s+)?"
            r"(?:t|test|lint|check|typecheck|type-check|format:check|verify)(?![\w.])"
        ),
    ),
    (
        {"npx", "uvx", "bunx", "uv", "pnpm"},
        rf"(?:npx|uvx|bunx|uv\s+(?:tool\s+)?run|pnpm\s+exec)\s[^;&|]*?\b(?:{_TEST_PROGRAM})\b",
    ),
    (
        {"python", "python3", "py", "uv"},
        (
            r"(?:python[\d.]*(?:\.exe)?|py|uv\s+run)\s[^;&|]*?"
            rf"(?:-m\s+(?:unittest|{_TEST_PROGRAM})\b|(?<![\w.-])test_[\w-]*\.py\b|_test\.py\b)"
        ),
    ),
    (
        {"node"},
        r"node(?:\.exe)?\s[^;&|]*?(?:--test\b|(?<![\w.-])test[\w.-]*\.[cm]?js\b|[.-]test\.[cm]?[jt]s\b|run-checks\.js)",
    ),
    ({"cargo"}, r"cargo\s+(?:\+\S+\s+)?(?:test|nextest|clippy|check|fmt)\b"),
    ({"go", "dotnet"}, r"(?:go\s+(?:test|vet)|dotnet\s+test)\b"),
    (
        {"mvn", "mvnw", "gradle", "gradlew", "make"},
        r"(?:mvnw?|gradlew?|make)(?:\.cmd|\.bat)?\s[^;&|]*?\b(?:test|verify|check|lint)\b",
    ),
]
TEST_ARGUMENTS = [(programs, re.compile(rf"(?<![\w-]){pattern}")) for programs, pattern in TEST_ARGUMENTS]
SLEEPS = {"sleep", "start-sleep"}
# What a wait loop is made of: it tests, looks and prints. Used when host_config.ONLY_PURE_WAITS is on.
# fmt: off
LOOKS = SLEEPS | {
    "while", "until", "for", "in", "seq", "break", "continue", "exit", "true", "false", "wait", "set", ":", "test",
    "[", "[[", "if", "echo", "printf", "read", "date", "cd", "pwd", "export", "timeout", "nice", "time", "env",
    "sudo", "command", "exec", "cat", "head", "tail", "grep", "egrep", "rg", "cut", "tr", "sed", "awk", "sort",
    "uniq", "wc", "jq", "tee", "column", "ls", "stat", "find", "du", "df", "free", "uptime", "ps", "pgrep", "ss",
    "lsof", "systemctl", "journalctl", "curl", "wget", "ping", "nc", "ssh", "gh", "git", "get-content",
    "get-process", "test-path", "select-string", "write-host", "write-output",
}
# fmt: on
FOLLOWS_FILE = re.compile(r"\btail\s(?:[^;&|]*\s)?(?:-\d*[fF]\b|--follow|--pid)")

Span = tuple[int, int]  # start and end in milliseconds since 1970


def to_ms(moment: str) -> int:
    parsed = dt.datetime.fromisoformat(moment.replace("Z", "+00:00"))
    return (parsed - _EPOCH) // _MILLISECOND


_EPOCH = dt.datetime(1970, 1, 1, tzinfo=dt.timezone.utc)
_MILLISECOND = dt.timedelta(milliseconds=1)


def to_iso(ms: int) -> str:
    return (_EPOCH + ms * _MILLISECOND).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def command_category(programs: str | None, command: str | None) -> str:
    """The category of a shell command. `programs` covers the whole command; `command` may be cut or hold only a
    program name, and then tests that only their arguments give away count as other shell."""
    names = {re.sub(r"\.(?:exe|cmd|bat|ps1)$", "", name.lower()).lstrip(".") for name in (programs or "").split()}
    if any(REMOTE_WRAPPER.fullmatch(name) for name in names):
        return REMOTE_TESTS
    text = command or ""
    if any(map(TEST_PROGRAM.fullmatch, names)) or any(
        names & runs and pattern.search(text) for runs, pattern in TEST_ARGUMENTS
    ):
        return LOCAL_TESTS
    if names & SLEEPS or ("tail" in names and FOLLOWS_FILE.search(text)):
        return OTHER_SHELL if ONLY_PURE_WAITS and names - LOOKS else POLL
    return OTHER_SHELL


def item_category(item: sqlite3.Row) -> str | None:
    """The category of an item, None when it is not an activity."""
    if item["type"] == "command_execution":
        return command_category(item["command_programs"], item["command"])
    if item["type"] == "dynamic_tool":
        # `mcp__server__tool` for Claude, `server.tool` for Codex and Antigravity, `Run tool` for Antigravity's own
        tool = re.split(r"__|\.|\s", item["tool_name"] or "")[-1]
        return POLL if tool in WAIT_TOOLS else OTHER_SHELL if tool in SHELL_TOOLS else TOOLS
    return TYPE_CATEGORY.get(item["type"])


def sweep(span: Span, items: Iterable[tuple[int, int, str]]) -> list[tuple[int, int, str]]:
    """Cut a span into disjoint segments (start, end, category), each with the highest category active there."""
    start, end = span
    events = [(start, 0, 0), (end, 0, 0)]
    for first, last, category in items:
        first, last = max(first, start), min(last, end)
        if first < last:
            rank = RUN_CATEGORIES.index(category)
            events += [(first, 1, rank), (last, -1, rank)]
    events.sort()
    active = [0] * len(RUN_CATEGORIES)
    active[-1] = 1  # unclassified lies under everything
    segments = []
    previous = start
    for at, change, rank in events:
        if at > previous:
            top = next(index for index, count in enumerate(active) if count)
            segments.append((previous, at, RUN_CATEGORIES[top]))
            previous = at
        active[rank] += change
    return segments


def merge(spans: Iterable[Span]) -> list[Span]:
    merged: list[Span] = []
    for start, end in sorted(spans):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        elif start < end:
            merged.append((start, end))
    return merged


def length(spans: Iterable[tuple]) -> int:
    return sum(span[1] - span[0] for span in spans)


class _Task:
    """All rows of one task, and the rows computed from them."""

    def __init__(self, db: sqlite3.Connection, env: str, root: str, notices: dict[str, list[str]], standby: Standby):
        self.env, self.root, self.notices, self.standby = env, root, notices, standby
        self.out: dict[str, list[tuple]] = defaultdict(list)
        self.threads = {
            row["thread_id"]: row
            for row in db.execute(
                "SELECT thread_id, relationship FROM t3_threads WHERE env = ? AND root_thread_id = ?", (env, root)
            )
        }
        self.runs = self._children(db, "t3_runs", "ORDER BY ordinal")
        self.items = self._children(db, "t3_items", "ORDER BY started_at, item_id")
        self.subagents = self._children(db, "t3_subagents")
        self.child_rows = defaultdict(list)
        for row in (row for rows in self.subagents.values() for row in rows):
            self.child_rows[row["child_thread_id"]].append(row)

        self.seconds: Counter = Counter()
        self.main_seconds: Counter = Counter()
        self.spans: dict[str, list[Span]] = {}  # per thread: from requested to completed
        self.in_task: list[Span] = []  # overlapping; the union without standby is the task time, see task_spans
        self.agent_ms = self.ended_runs = self.open_runs = 0

    def _children(self, db: sqlite3.Connection, table: str, order: str = "") -> dict[str, list[sqlite3.Row]]:
        # Without the hint SQLite takes the primary key, which narrows down to the environment only.
        query = f"SELECT * FROM {table} INDEXED BY {table}_thread WHERE env = ? AND thread_id = ? {order}"
        return {thread_id: db.execute(query, (self.env, thread_id)).fetchall() for thread_id in self.threads}

    def is_main(self, thread_id: str) -> bool:
        """The root or a fork: a thread I talk to, not one that an agent started for its own work."""
        return self.threads[thread_id]["relationship"] != "subagent"

    def add(self, thread_id: str, category: str, ms: int) -> None:
        self.seconds[category] += ms
        if self.is_main(thread_id):
            self.main_seconds[category] += ms

    def compute(self) -> None:
        for thread_id in self.threads:
            if self.runs[thread_id]:
                self._runs(thread_id)
            else:
                self._native_subagent(thread_id)
            self._wait_items(thread_id)
        for thread_id in self.threads:  # the split of a gap needs the spans of every child
            self._gaps(thread_id)

    def _timed_items(self, items: Iterable[sqlite3.Row], end: int) -> list[tuple[int, int, str]]:
        timed = []
        for item in items:
            if item["started_at"] and (category := item_category(item)):
                # An item that was never closed ended at the latest with its run.
                last = to_ms(item["completed_at"]) if item["completed_at"] else end
                timed.append((to_ms(item["started_at"]), last, category))
        return timed

    def _runs(self, thread_id: str) -> None:
        items = defaultdict(list)
        for item in self.items[thread_id]:
            items[item["run_id"]].append(item)
        spans = self.spans[thread_id] = []
        for run in self.runs[thread_id]:
            if not run["completed_at"]:
                self.open_runs += 1
                continue
            requested, end = to_ms(run["requested_at"]), to_ms(run["completed_at"])
            end = max(end, requested)
            start = min(max(to_ms(run["started_at"]), requested), end) if run["started_at"] else end
            segments = sweep((start, end), self._timed_items(items[run["run_id"]], end))
            self._store_run(run["run_id"], thread_id, "run", requested, run["started_at"] and start, end, segments)
            self.ended_runs += 1
            spans.append((requested, end))
            if self.is_main(thread_id):
                self.in_task.append((requested, start))
                self.in_task += [(first, last) for first, last, category in segments if category != WAITING_ON_ME]
            else:
                self.in_task.append((requested, end))

    def _native_subagent(self, thread_id: str) -> None:
        """A subagent of the provider itself has no runs: its span comes from its subagent row, else from its items."""
        rows, items = self.child_rows[thread_id], self.items[thread_id]
        starts = [to_ms(row["started_at"]) for row in rows if row["started_at"]]
        ends = [to_ms(row["completed_at"]) for row in rows if row["completed_at"]]
        if not items and not (starts and ends):
            return
        if not ends and any(row["status"] in ACTIVE for row in rows):
            self.open_runs += 1
            return
        timed = [
            (to_ms(i["started_at"]), to_ms(i["completed_at"] or i["started_at"])) for i in items if i["started_at"]
        ]
        if not timed and not (starts and ends):
            return
        start = min(starts or [first for first, _ in timed])
        end = max(ends or [last for _, last in timed] + [start])
        # T3 moves the start of the row when the subagent is resumed. The work before that still counts, the pause not.
        before = [(first, min(last, start)) for first, last in timed if first < start]
        earlier = [(min(before)[0], max(last for _, last in before))] if before else []
        spans = self.spans[thread_id] = merge([*earlier, (start, end)])
        if not spans:
            return
        swept = self._timed_items(items, end)
        segments = [segment for span in spans for segment in sweep(span, swept)]
        self._store_run(thread_id, thread_id, "native_subagent", spans[0][0], spans[0][0], spans[-1][1], segments)
        self.in_task += spans

    def _store_run(
        self,
        run_id: str,
        thread_id: str,
        kind: str,
        requested: int,
        start: int | None,
        end: int,
        segments: list[tuple[int, int, str]],
    ) -> None:
        parts: Counter = Counter()
        begun = end if start is None else start
        parts[QUEUE] = begun - requested - self.standby.overlap(requested, begun)
        segments = [(*span, category) for first, last, category in segments for span in self.standby.cut(first, last)]
        for first, last, category in segments:
            parts[category] += last - first
        for category, ms in parts.items():
            if ms:
                self.add(thread_id, category, ms)
                self.out["run_time_category"].append((self.env, run_id, category, ms / 1000))
        execution = length(segments)
        self.agent_ms += execution
        times = (to_iso(requested), start if start is None else to_iso(start), to_iso(end))
        seconds = ((parts[QUEUE] + execution) / 1000, parts[QUEUE] / 1000, execution / 1000)
        self.out["run_time"].append((self.env, run_id, thread_id, self.root, kind, *times, *seconds))

    def _gaps(self, thread_id: str) -> None:
        previous_end = None
        for run in self.runs[thread_id]:
            requested = to_ms(run["requested_at"])
            if previous_end is not None and requested > previous_end:
                category = GAP_OF_TRIGGER.get(run["trigger_category"], GAP_OTHER)
                split = previous_end
                if category in NOT_TASK_TIME:
                    split = min(self._subagents_end(thread_id, previous_end), requested)
                for part, start, end in ((GAP_SUBAGENTS, previous_end, split), (category, split, requested)):
                    if start < end:
                        self._store_gap(run["run_id"], thread_id, part, start, end)
            if not run["completed_at"]:
                return
            previous_end = max(previous_end or 0, to_ms(run["completed_at"]))

    def _store_gap(self, run_id: str, thread_id: str, category: str, start: int, end: int) -> None:
        ms = end - start
        if category not in NOT_TASK_TIME:
            ms -= self.standby.overlap(start, end)
        self.add(thread_id, category, ms)
        times = (to_iso(start), to_iso(end), ms / 1000)
        self.out["gap_time"].append((self.env, run_id, category, thread_id, self.root, *times))
        if self.is_main(thread_id) and category not in NOT_TASK_TIME:
            self.in_task.append((start, end))

    def _subagents_end(self, thread_id: str, moment: int) -> int:
        """When the last subagent that was running at `moment` finished; `moment` itself when none was."""
        latest = moment
        for row in self.subagents[thread_id]:
            spans = list(self.spans.get(row["child_thread_id"], ()))
            if row["started_at"] and (row["completed_at"] or row["status"] in ACTIVE):
                end = to_ms(row["completed_at"]) if row["completed_at"] else _NEVER
                spans.append((to_ms(row["started_at"]), end))
            latest = max([latest, *(end for start, end in spans if start <= moment < end)])
        return latest

    def _wait_items(self, thread_id: str) -> None:
        items = [item for item in self.items[thread_id] if item["started_at"] and item["completed_at"]]
        ended = self._background_ends(
            [item for item in items if item["background_form"]], self.notices.get(thread_id, [])
        )
        for item in items:
            category = item_category(item)
            if category != POLL and not item["background_form"] and not item["timed_out"]:
                continue
            start, end = to_ms(item["started_at"]), to_ms(item["completed_at"])
            done = ended.get(item["item_id"])
            took = [(to - start - self.standby.overlap(start, to)) / 1000 for to in (end, done and to_ms(done)) if to]
            self.out["wait_items"].append(
                (
                    *(self.env, item["item_id"], item["run_id"], thread_id, self.root, category, item["started_at"]),
                    *(took[0], item["timed_out"] or 0, item["timeout_cap_s"], item["background_form"]),
                    *(done, took[1] if done else None),
                )
            )

    @staticmethod
    def _background_ends(items: list[sqlite3.Row], notices: list[str]) -> dict[str, str]:
        """Item id → time of the "command finished" notice. A notice does not say which command it is about, so it only
        counts when exactly one command went to the background since the previous notice."""
        matched = {}
        previous = ""
        for moment in notices:
            candidates = [item for item in items if previous <= item["completed_at"] < moment]
            if len(candidates) == 1:
                matched[candidates[0]["item_id"]] = moment
            previous = moment
        return matched

    def task_spans(self) -> list[Span]:
        return [part for span in merge(self.in_task) for part in self.standby.cut(*span)]

    def task_row(self, input_state: str) -> tuple:
        everything = [span for spans in self.spans.values() for span in spans]
        first = min((start for start, _ in everything), default=None)
        last = max((end for _, end in everything), default=None)
        times = (None, None) if first is None else (to_iso(first), to_iso(last))
        figures = (length(self.task_spans()), 0 if first is None else last - first, self.agent_ms)
        counts = (len(self.threads), self.ended_runs, self.open_runs)
        return (self.env, self.root, *times, *(ms / 1000 for ms in figures), *counts, input_state)


_NEVER = 1 << 62


def _input_states(db: sqlite3.Connection, env: str, standby: Standby) -> dict[str, str]:
    """Root thread id → a text that changes when something in the task does, or the standby known in it. T3 can close a
    run or a subagent without touching its thread, so `updated_at` alone is not enough."""
    counts = "SELECT thread_id, count(*) AS rows, count(completed_at) AS ended, max(completed_at) AS last"
    query = f"""
        SELECT root_thread_id, max(updated_at), count(*), sum(r.rows), sum(r.ended), max(r.last), sum(s.rows), sum(s.ended)
        FROM t3_threads
        LEFT JOIN ({counts} FROM t3_runs WHERE env = :env GROUP BY thread_id) r USING (thread_id)
        LEFT JOIN ({counts} FROM t3_subagents WHERE env = :env GROUP BY thread_id) s USING (thread_id)
        WHERE env = :env GROUP BY root_thread_id"""
    states = {root: "|".join(map(str, (MODEL_VERSION, *rest))) for root, *rest in db.execute(query, {"env": env})}
    if standby.spans:
        query = """
            SELECT root_thread_id, min(first), max(last) FROM t3_threads JOIN (
                SELECT thread_id, requested_at AS first, completed_at AS last FROM t3_runs WHERE env = :env
                UNION ALL SELECT thread_id, started_at, completed_at FROM t3_subagents WHERE env = :env
            ) USING (thread_id) WHERE env = :env GROUP BY root_thread_id"""
        for root, first, last in db.execute(query, {"env": env}):
            if first and last and (overlap := standby.overlap(to_ms(first), to_ms(last))):
                states[root] += f"|standby {overlap}"
    return states


def _command_notices(db: sqlite3.Connection, env: str) -> dict[str, list[str]]:
    """Thread id → when T3 reported that a background command ended, in order."""
    notices = defaultdict(list)
    query = (
        "SELECT thread_id, created_at FROM t3_messages WHERE env = ? AND category = ? AND category_detail = 'command'"
        " ORDER BY created_at"
    )
    for thread_id, created_at in db.execute(query, (env, triggers.BACKGROUND)):
        notices[thread_id].append(created_at)
    return notices


def _delete(db: sqlite3.Connection, env: str, root: str) -> None:
    db.execute(
        "DELETE FROM run_time_category WHERE env = ? AND run_id IN"
        " (SELECT run_id FROM run_time WHERE env = ? AND root_thread_id = ?)",
        (env, env, root),
    )
    for table in TASK_TABLES:
        db.execute(f"DELETE FROM {table} WHERE env = ? AND root_thread_id = ?", (env, root))


def _write(db: sqlite3.Connection, task: _Task, input_state: str) -> None:
    task.out["task_time"].append(task.task_row(input_state))
    task.out["task_span"] = [(task.env, task.root, *map(to_iso, span)) for span in task.task_spans()]
    task.out["task_time_category"] = [
        (task.env, task.root, category, ms / 1000, task.main_seconds[category] / 1000)
        for category, ms in task.seconds.items()
    ]
    # A thread that moved here from a task that is computed later still has its old rows.
    for table in ("run_time_category", "gap_time", "run_time"):
        ids = {(task.env, row["run_id"]) for rows in task.runs.values() for row in rows}
        ids |= {(task.env, thread_id) for thread_id in task.threads}
        db.executemany(f"DELETE FROM {table} WHERE env = ? AND run_id = ?", sorted(ids))
    db.executemany(
        "DELETE FROM wait_items WHERE env = ? AND item_id = ?",
        [(task.env, item["item_id"]) for rows in task.items.values() for item in rows],
    )
    for table, rows in task.out.items():
        if rows:
            db.executemany(f"INSERT INTO {table} VALUES ({', '.join('?' * len(rows[0]))})", rows)


def compute_time(conn: sqlite3.Connection, env: str, since: str | None = None, full: bool = False) -> int:
    """Compute the tasks of `env` whose input changed, and return how many. `full` computes every task. `since` (an ISO
    time in UTC) skips tasks in which no thread changed after it. Each task is replaced in its own transaction."""
    conn.executescript(T3_SCHEMA)
    conn.executescript(SCHEMA)
    row_factory, conn.row_factory = conn.row_factory, sqlite3.Row
    try:
        standby = Standby(conn, env)
        states = _input_states(conn, env, standby)
        known = dict(
            tuple(r) for r in conn.execute("SELECT root_thread_id, input_state FROM task_time WHERE env = ?", (env,))
        )
        changed = [root for root, state in states.items() if full or known.get(root) != state]
        if since:
            recent = "SELECT DISTINCT root_thread_id FROM t3_threads WHERE env = ? AND updated_at >= ?"
            changed = sorted({row[0] for row in conn.execute(recent, (env, since))}.intersection(changed))
        with conn:  # first: the threads of a task that is gone now belong to another one
            for root in known.keys() - states.keys():
                _delete(conn, env, root)
        notices = _command_notices(conn, env) if changed else {}
        for root in changed:
            with conn:
                task = _Task(conn, env, root, notices, standby)
                task.compute()
                _delete(conn, env, root)
                _write(conn, task, states[root])
    finally:
        conn.row_factory = row_factory
    return len(changed)


def run_timemodel(env: str, data_dir: Path, full: bool = False) -> int:
    conn = open_database(data_dir / "stats.sqlite")
    try:
        count = compute_time(conn, env, full=full)
        tasks, task_s, agent_s = conn.execute(
            "SELECT count(*), total(task_s), total(agent_s) FROM task_time WHERE env = ?", (env,)
        ).fetchone()
    finally:
        conn.close()
    log(
        f"time: {count} tasks computed; {tasks} in total, task time {task_s / 3600:.1f} h, agent time {agent_s / 3600:.1f} h"
    )
    return 0
