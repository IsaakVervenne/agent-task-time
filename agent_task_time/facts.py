"""Everything the page and the findings need, read from stats.sqlite once per collection and added up per local day.

Days follow the time zone of this computer. A request counts on its own day, a run on the day it was asked for, a pause
on the day it ended, and task time is cut exactly at midnight."""

from __future__ import annotations

import datetime as dt
import itertools
import re
import sqlite3
from bisect import bisect_right
from collections import defaultdict
from typing import NamedTuple

from .attribute import UNATTRIBUTED
from .common import ENV
from .folders import HOME, PREFIX
from .limit_share import role
from .power import Standby
from .pricing import ALIASES, COST_FIELDS, EFFORT, VARIANT, Rates, rates_for
from .timemodel import (
    COMPACTION,
    GAP_BACKGROUND,
    GAP_CI,
    GAP_LIMIT,
    GAP_OTHER,
    GAP_SUBAGENTS,
    LOCAL_TESTS,
    NOT_TASK_TIME,
    OTHER_SHELL,
    POLL,
    QUEUE,
    REMOTE_TESTS,
    SUBAGENT,
    THINKING,
    TOOLS,
    UNCLASSIFIED,
    WAITING_ON_ME,
    WRITING,
    to_iso,
    to_ms,
)

DAYS = 90
LONG_CONTEXT = 120_000  # tokens; what is read above it counts as a long context
REBUILD_TOKENS = 40_000  # a smaller cache write after a pause is ordinary new text
MINUTE = 60_000

MODEL = "model"
# Parts of the time as the page shows them, in a fixed order -> categories of timemodel.py.
PARTS = {
    MODEL: (THINKING, WRITING, UNCLASSIFIED),
    "shell": (OTHER_SHELL,),
    "tests": (LOCAL_TESTS, REMOTE_TESTS),
    "tools": (TOOLS,),
    "subagents": (SUBAGENT, GAP_SUBAGENTS),
    "waiting": (POLL, GAP_BACKGROUND, GAP_CI, GAP_LIMIT, GAP_OTHER),
    "you": (WAITING_ON_ME,),
    "other": (QUEUE, COMPACTION),
}
PART_OF = {category: part for part, categories in PARTS.items() for category in categories}

REQUEST_VALUES = (
    *("requests", "tokens", "input", "cache_read", "cache_write", "output", "cost"),
    *("cost_input", "cost_read", "cost_write", "cost_output", "unpriced_requests", "unpriced_tokens"),
    *("context", "long_requests", "long_tokens", "long_cost", "rebuilds", "rebuild_tokens", "rebuild_cost"),
    "cost_unfinished",
)
UNFINISHED = ("failed", "interrupted", "cancelled")


class Request(NamedTuple):
    """The key of a group of requests. `work` is the root thread of a task, or the session when there is none."""

    day: int
    project: str
    account: str
    provider: str
    model: str
    role: str
    work: tuple[str, str]


class Run(NamedTuple):
    day: int
    project: str
    root: str
    is_main: bool
    kind: str
    status: str
    started_at: str
    seconds: float  # execution
    parts: dict[str, float]


class Gap(NamedTuple):
    day: int
    project: str
    root: str
    is_main: bool
    category: str
    seconds: float


class Wait(NamedTuple):
    """How a main thread waited for its subagents: with one at work, or with more."""

    day: int
    project: str
    root: str
    alone_s: float
    together_s: float


class Loop(NamedTuple):
    """A shell command that waited with `sleep` or `tail -f`."""

    day: int
    project: str
    root: str
    seconds: float


def model_name(model: str | None) -> str:
    """One name per model: without variant, effort suffix and provider."""
    name = EFFORT.sub("", VARIANT.sub("", (model or "").strip().lower()))
    return ALIASES.get(name, name).rpartition("/")[2] or "(unknown)"


class Facts:
    def __init__(self, connection: sqlite3.Connection, now: dt.datetime, rates: Rates | None):
        self.connection, self.rates = connection, rates
        self.now_ms = to_ms(now.isoformat())
        today = now.astimezone().date()
        self.days = [today - dt.timedelta(days=back) for back in range(DAYS - 1, -1, -1)]
        # Local midnights; astimezone() on a time without a zone reads it as local time.
        self.edges = [
            int(dt.datetime.combine(day, dt.time()).astimezone().timestamp() * 1000)
            for day in (*self.days, today + dt.timedelta(days=1))
        ]
        self.since = to_iso(self.edges[0])
        self.threads = {
            thread: (root, relationship != "subagent", title)
            for thread, root, relationship, title in self._rows(
                "t.thread_id, a.task_thread_id, t.relationship, t.title",
                "t3_threads t JOIN thread_attribution a USING (env, thread_id)",
            )
        }
        self.project_of = dict(self._rows("thread_id, project_key", "thread_attribution").fetchall())
        self.requests: dict[Request, list[float]] = {}
        self.session_times: dict[str, list[str]] = {}
        self.runs: list[Run] = []
        self.gaps: list[Gap] = []
        self.waits: list[Wait] = []
        self.loops: list[Loop] = []
        self.task_days: dict[tuple[str, int], float] = defaultdict(float)
        self.errors: list[tuple[int, str, str]] = []
        self.foreign: dict[tuple[int, str], int] = defaultdict(int)
        self._requests()
        self._runs()
        self._gaps()
        self._loops()
        self._other_agents()
        self.titles = self._titles()

    def _rows(self, columns: str, table: str, where: str = "", *values) -> sqlite3.Cursor:
        return self.connection.execute(f"SELECT {columns} FROM {table} WHERE env = ? {where}", (ENV, *values))

    def day(self, ms: int) -> int:
        """Index in `days`; -1 for before the first one. A moment in the future counts as today."""
        return min(bisect_right(self.edges, ms) - 1, DAYS - 1)

    def _root(self, thread: str) -> tuple[str, bool]:
        root, is_main, _ = self.threads.get(thread, (thread, True, ""))
        return root, is_main

    def task_title(self, root: str) -> str:
        return self.threads.get(root, ("", True, ""))[2] or "(unknown task)"

    def _titles(self) -> dict[str, str]:
        """Project key -> name on the page: T3 Code's own title, else the last part of the key; longer when two agree."""
        keys = {key.project for key in self.requests} | {run.project for run in self.runs}
        own = {
            key: title
            for key, title in self._rows(
                "project_key, title",
                "t3_projects",
                "AND project_id NOT LIKE ? ORDER BY deleted_at IS NULL",
                PREFIX + "%",
            )
        }
        names = {key: own.get(key) or key.rpartition("/")[2] for key in keys}
        counted = defaultdict(list)
        for key, name in names.items():
            counted[name].append(key)
        for name, same in counted.items():
            if len(same) > 1:
                names |= {key: f"{name} ({key})" if key != name else name for key in same}
        special = {UNATTRIBUTED: "Without a project", HOME: "Home folder"}
        return names | {key: name for key, name in special.items() if key in names}

    # Requests

    def _requests(self) -> None:
        prices: dict[str | None, dict[str, float] | None] = {}
        # Transcript -> (time of its last request, how long the cache of that request lives).
        previous: dict[str, tuple[int, int]] = {
            file: (to_ms(last), 60 * MINUTE)
            for file, last in self._rows("file, max(ts)", "token_events", "AND ts < ? GROUP BY file", self.since)
        }
        marks = ", ".join(f"'{status}'" for status in UNFINISHED)
        rows = self.connection.execute(
            "SELECT e.ts, e.file, e.provider, e.model, e.input, e.cache_read, e.cache_write_5m, e.cache_write_1h,"
            " e.output, e.cost, e.rate_key, a.session, a.thread_id, a.task_thread_id, a.project_key, a.account, a.method,"
            f" r.status IN ({marks}) FROM token_events e JOIN token_attribution a USING (env, provider, event_key)"
            " LEFT JOIN t3_runs r INDEXED BY t3_runs_thread"
            " ON r.env = e.env AND r.thread_id = a.thread_id AND r.ordinal = a.run_ordinal"
            " WHERE e.env = ? AND e.ts >= ? ORDER BY e.ts",
            (ENV, self.since),
        )
        for row in rows:
            ts, file, provider, model, fresh, read, short, hour, output, cost, rate_key = row[:11]
            session, thread, root, project, account, method, unfinished = row[11:]
            ms, written, context = to_ms(ts), short + hour, fresh + read + short + hour
            values = dict.fromkeys(REQUEST_VALUES, 0)
            values |= {"requests": 1, "tokens": context + output, "input": fresh, "cache_read": read}
            values |= {"cache_write": written, "output": output, "context": context, "cost": cost or 0.0}
            if cost is None:
                values |= {"unpriced_requests": 1, "unpriced_tokens": context + output}
            if rate_key not in prices:
                rate = self.rates and rate_key and self.rates.document.get(rate_key.partition("#")[0])
                prices[rate_key] = rates_for(rate, context)[0] if rate else None
            read_price = 0.0
            if cost and (price := prices[rate_key]):
                counts = (fresh, output, read, short, hour)
                parts = {name: count * price[name] for name, count in zip(COST_FIELDS, counts, strict=True)}
                # The stored cost can be of an older price list: the parts then keep their proportions.
                scale = cost / sum(parts.values()) if sum(parts.values()) else 0.0
                values["cost_input"] = parts["input"] * scale
                values["cost_read"] = parts["cache_read"] * scale
                values["cost_write"] = (parts["cache_write_5m"] + parts["cache_write_1h"]) * scale
                values["cost_output"] = parts["output"] * scale
                read_price = price["cache_read"] * scale
            if context > LONG_CONTEXT:
                over = min(context - LONG_CONTEXT, read)
                values |= {"long_requests": 1, "long_tokens": over, "long_cost": over * read_price}
            before, lifetime = previous.get(file, (ms, 0))
            if provider == "claude" and ms - before > lifetime and written >= max(REBUILD_TOKENS, read):
                extra = max(values["cost_write"] - written * read_price, 0.0)
                values |= {"rebuilds": 1, "rebuild_tokens": written, "rebuild_cost": extra}
            previous[file] = (ms, (60 if hour else 5) * MINUTE if written else lifetime)
            if unfinished:
                values["cost_unfinished"] = cost or 0.0
            work = ("task", root) if root else ("session", session)
            if not root:
                times = self.session_times.setdefault(session, [ts, ts])
                times[1] = ts
            key = Request(
                self.day(ms), project, account, provider, model_name(model), role(method, thread, root, file), work
            )
            sums = self.requests.setdefault(key, [0.0] * len(REQUEST_VALUES))
            for index, value in enumerate(values.values()):
                sums[index] += value

    # Time

    def _runs(self) -> None:
        parts: dict[str, dict[str, float]] = defaultdict(lambda: defaultdict(float))
        for run, category, seconds in self._rows(
            "run_id, category, seconds",
            "run_time_category",
            "AND run_id IN (SELECT run_id FROM run_time WHERE env = ? AND requested_at >= ?)",
            ENV,
            self.since,
        ):
            parts[run][category] += seconds
        statuses = dict(self._rows("run_id, status", "t3_runs").fetchall())
        for run, thread, kind, requested, execution in self._rows(
            "run_id, thread_id, kind, requested_at, execution_s", "run_time", "AND requested_at >= ?", self.since
        ):
            root, is_main = self._root(thread)
            project, day = self.project_of.get(thread, UNATTRIBUTED), self.day(to_ms(requested))
            status = statuses.get(run, "completed")
            self.runs.append(Run(day, project, root, is_main, kind, status, requested, execution, dict(parts[run])))
        for root, started, ended in self._rows(
            "root_thread_id, started_at, ended_at", "task_span", "AND ended_at >= ?", self.since
        ):
            start, end = max(to_ms(started), self.edges[0]), to_ms(ended)
            while start < end:
                day = self.day(start)
                stop = min(end, self.edges[day + 1]) if day < DAYS - 1 else end
                self.task_days[root, day] += (stop - start) / 1000
                start = stop
        for thread, started, reason in self._rows(
            "thread_id, started_at, coalesce(failure_class, 'unknown')",
            "t3_items",
            "AND type = 'error' AND started_at >= ?",
            self.since,
        ):
            self.errors.append((self.day(to_ms(started)), self.project_of.get(thread, UNATTRIBUTED), reason))

    def _gaps(self) -> None:
        spans: dict[str, list[tuple[int, int]]] = defaultdict(list)
        for thread, started, ended in self._rows("thread_id, started_at, completed_at", "t3_subagents"):
            if started and (ended is None or ended >= self.since):
                spans[thread].append((to_ms(started), to_ms(ended) if ended else self.now_ms))
        standby = Standby(self.connection, ENV)
        for thread, category, started, ended, seconds in self._rows(
            "thread_id, category, started_at, ended_at, seconds", "gap_time", "AND ended_at >= ?", self.since
        ):
            root, is_main = self._root(thread)
            project, start, end = self.project_of.get(thread, UNATTRIBUTED), to_ms(started), to_ms(ended)
            day = self.day(end)
            self.gaps.append(Gap(day, project, root, is_main, category, seconds))
            if category != GAP_SUBAGENTS or not is_main:
                continue
            alone = together = 0.0
            for first, last in standby.cut(start, end):
                mine = [span for span in spans[thread] if span[0] < last and span[1] > first]
                cuts = sorted({first, last, *(edge for span in mine for edge in span if first < edge < last)})
                for a, b in itertools.pairwise(cuts):
                    busy = sum(span[0] <= a and span[1] >= b for span in mine)
                    alone += (b - a) / 1000 if busy == 1 else 0
                    together += (b - a) / 1000 if busy > 1 else 0
            self.waits.append(Wait(day, project, root, alone, together))

    def _loops(self) -> None:
        for thread, started, seconds in self.connection.execute(
            "SELECT w.thread_id, w.started_at, w.seconds FROM wait_items w JOIN t3_items i USING (env, item_id)"
            " WHERE w.env = ? AND w.category = ? AND i.type = 'command_execution' AND w.started_at >= ?",
            (ENV, POLL, self.since),
        ):
            project = self.project_of.get(thread, UNATTRIBUTED)
            self.loops.append(Loop(self.day(to_ms(started)), project, self._root(thread)[0], seconds))

    def _other_agents(self) -> None:
        """Runs of agents whose tokens this version does not read."""
        columns = "coalesce(provider_instance_id, ''), requested_at"
        for instance, requested in self._rows(columns, "t3_runs", "AND requested_at >= ?", self.since):
            driver = re.split(r"[_-]", instance)[0]
            if driver and driver.lower() not in ("claudeagent", "codex"):
                self.foreign[self.day(to_ms(requested)), driver] += 1


def in_task_time(category: str) -> bool:
    return category not in NOT_TASK_TIME and category != WAITING_ON_ME
