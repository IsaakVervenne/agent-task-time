"""The JSON document behind the page: one range of days, for all projects or one."""

from __future__ import annotations

import datetime as dt
import sqlite3
import sys
from collections import defaultdict
from pathlib import Path

from .attribute import UNATTRIBUTED
from .collect import T3_TESTED, T3_TESTED_ON, database, load_prices, read_failure, read_status
from .common import utc_now
from .facts import DAYS, PART_OF, PARTS, REQUEST_VALUES, Facts, in_task_time
from .findings import compact, findings
from .limit_share import limit_shares, read_observations, read_spend
from .settings import Settings
from .timemodel import GAP_CATEGORIES, NOT_TASK_TIME, QUEUE, to_ms

RANGES = (1, 7, 30, 90)
MAX_ROWS = 100
COLORS = 7  # projects with a colour of their own on the limits; the others share one
UNFINISHED = ("failed", "interrupted", "cancelled")


class View:
    """The facts of the last `days` days, of one project or of all."""

    def __init__(self, facts: Facts, days: int, project: str | None = None, back: int = 0):
        """`back`: how many days before today the range ends."""
        self.facts, self.project = facts, project
        self.last = DAYS - 1 - back
        self.first = self.last - days + 1
        self.requests = {key: row for key, row in facts.requests.items() if self._has(key.day, key.project)}
        self.runs = [run for run in facts.runs if self._has(run.day, run.project)]
        self.gaps = [gap for gap in facts.gaps if self._has(gap.day, gap.project)]
        self.waits = [wait for wait in facts.waits if self._has(wait.day, wait.project)]
        self.loops = [loop for loop in facts.loops if self._has(loop.day, loop.project)]
        self.errors = [error for error in facts.errors if self._has(error[0], error[1])]
        self.usage = self.requests_by().get((), dict.fromkeys(REQUEST_VALUES, 0.0))
        self.agent_s = sum(run.seconds for run in self.runs)
        self.categories: dict[str, float] = defaultdict(float)
        for run in self.runs:
            for category, seconds in run.parts.items():
                self.categories[category] += seconds
        for gap in self.gaps:
            self.categories[gap.category] += gap.seconds

    def _has(self, day: int, project: str) -> bool:
        return self.first <= day <= self.last and self.project in (None, project)

    def requests_by(self, *names: str) -> dict:
        """The sums per value of these parts of the key: one name gives its value as key, more give a tuple."""
        found: dict = {}
        for key, row in self.requests.items():
            group = getattr(key, names[0]) if len(names) == 1 else tuple(getattr(key, name) for name in names)
            sums = found.setdefault(group, [0.0] * len(row))
            for index, value in enumerate(row):
                sums[index] += value
        return {group: dict(zip(REQUEST_VALUES, sums, strict=True)) for group, sums in found.items()}

    def work_title(self, work: tuple[str, str]) -> str:
        return self.facts.task_title(work[1]) if work[0] == "task" else "Session outside T3 Code"

    def task_projects(self) -> dict[str, str]:
        """Root thread -> project, for the tasks with work in the range."""
        found = {}
        for item in (*self.runs, *self.gaps):
            if item.is_main or item.root not in found:
                found[item.root] = item.project
        # A run counts on the day it was asked for, but the time of its task goes on after midnight.
        for root, day in self.facts.task_days:
            project = self.facts.project_of.get(root, UNATTRIBUTED)
            if root not in found and self._has(day, project):
                found[root] = project
        return found

    def task_seconds(self, root: str, day: int | None = None) -> float:
        days = range(self.first, self.last + 1) if day is None else (day,)
        return sum(self.facts.task_days.get((root, number), 0.0) for number in days)


def _tokens(row: dict) -> dict:
    return {
        "tokens": round(row["tokens"]),
        "cost": round(row["cost"], 4),
        "requests": round(row["requests"]),
        "unpriced": round(row["unpriced_tokens"]),
    }


NOTHING = dict.fromkeys(REQUEST_VALUES, 0.0)


def totals(view: View) -> dict:
    tasks = view.task_projects()
    return _tokens(view.usage) | {
        "agent_s": round(view.agent_s),
        "task_s": round(sum(view.task_seconds(root) for root in tasks)),
        "runs": sum(run.kind == "run" for run in view.runs),
        "tasks": len(tasks),
        "sessions": len({key.work for key in view.requests if key.work[0] == "session"}),
    }


def daily(view: View) -> list[dict]:
    agent: dict[int, float] = defaultdict(float)
    for run in view.runs:
        agent[run.day] += run.seconds
    usage = view.requests_by("day")
    return [
        {"day": view.facts.days[day].isoformat(), "agent_s": round(agent.get(day, 0))}
        | _tokens(usage.get(day, NOTHING))
        for day in range(view.first, view.last + 1)
    ]


def time_parts(view: View) -> list[dict]:
    """The execution time of all runs. The queue and the pauses between runs are not in it."""
    found = dict.fromkeys(PARTS, 0.0)
    for category, seconds in view.categories.items():
        if category != QUEUE and category not in GAP_CATEGORIES:
            found[PART_OF[category]] += seconds
    return [{"part": part, "seconds": round(seconds)} for part, seconds in found.items()]


def projects(view: View) -> list[dict]:
    usage = view.requests_by("project")
    agent: dict[str, float] = defaultdict(float)
    tasks: dict[str, set] = defaultdict(set)
    for run in view.runs:
        agent[run.project] += run.seconds
        tasks[run.project].add(run.root)
    task_s: dict[str, float] = defaultdict(float)
    for root, project in view.task_projects().items():
        task_s[project] += view.task_seconds(root)
        tasks[project].add(root)
    rows = [
        {"key": key, "title": view.facts.titles.get(key, key), "agent_s": round(agent.get(key, 0))}
        | {"task_s": round(task_s.get(key, 0)), "tasks": len(tasks.get(key, ()))}
        | _tokens(usage.get(key, NOTHING))
        for key in {*usage, *agent, *task_s}
    ]
    return sorted(rows, key=lambda row: (-row["cost"], -row["agent_s"], row["title"]))


def models(view: View) -> list[dict]:
    rows = [
        {"model": model, "account": account} | _tokens(row)
        for (model, account), row in view.requests_by("model", "account").items()
    ]
    return sorted(rows, key=lambda row: (-row["cost"], -row["tokens"]))


def token_kinds(view: View) -> list[dict]:
    names = (
        ("input", "cost_input"),
        ("cache_read", "cost_read"),
        ("cache_write", "cost_write"),
        ("output", "cost_output"),
    )
    return [
        {"kind": kind, "tokens": round(view.usage[kind]), "cost": round(view.usage[cost], 4)} for kind, cost in names
    ]


def tasks(view: View) -> tuple[list[dict], int]:
    """The longest and the costliest tasks. `parts` splits the main thread's time: that is where the task time went."""
    usage = view.requests_by("work")
    helpers = view.requests_by("work", "role")
    parts: dict[str, dict[str, float]] = defaultdict(lambda: dict.fromkeys(PARTS, 0.0))
    agent: dict[str, float] = defaultdict(float)
    runs: dict[str, int] = defaultdict(int)
    unfinished: dict[str, int] = defaultdict(int)
    helped: dict[str, float] = defaultdict(float)
    for run in view.runs:
        agent[run.root] += run.seconds
        runs[run.root] += run.is_main and run.kind == "run"
        unfinished[run.root] += run.status in UNFINISHED
        helped[run.root] += 0 if run.is_main else run.seconds
    for item in (*view.runs, *view.gaps):
        if item.is_main:
            split = item.parts if hasattr(item, "parts") else {item.category: item.seconds}
            for category, seconds in split.items():
                if in_task_time(category):
                    parts[item.root][PART_OF[category]] += seconds
    rows = [
        {
            "title": view.facts.task_title(root),
            "project": view.facts.titles.get(project, project),
            "task_s": round(view.task_seconds(root)),
            "agent_s": round(agent.get(root, 0)),
            "subagent_s": round(helped.get(root, 0)),
            "runs": runs.get(root, 0),
            "unfinished": unfinished.get(root, 0),
            "subagent_cost": round(helpers.get((("task", root), "subagent"), NOTHING)["cost"], 4),
            "parts": {part: round(seconds) for part, seconds in parts[root].items() if round(seconds)},
        }
        | _tokens(usage.get(("task", root), NOTHING))
        for root, project in view.task_projects().items()
    ]
    longest = sorted(rows, key=lambda row: -row["task_s"])
    shown = longest[:MAX_ROWS]
    shown += [row for row in sorted(rows, key=lambda row: -row["cost"])[:MAX_ROWS] if row not in shown]
    return shown, len(rows)


def sessions(view: View) -> tuple[list[dict], int]:
    """The sessions that no T3 Code thread has: started in a terminal, or T3 Code is not used."""
    found: dict[str, dict] = {}
    for key, row in view.requests.items():
        if key.work[0] != "session":
            continue
        session = found.setdefault(key.work[1], {"costs": defaultdict(float), "key": key, "sums": [0.0] * len(row)})
        session["costs"][key.model] += row[REQUEST_VALUES.index("tokens")]
        session["sums"] = [a + b for a, b in zip(session["sums"], row, strict=True)]
    rows = []
    for name, session in found.items():
        first, last = view.facts.session_times[name]
        key = session["key"]
        rows.append(
            {"project": view.facts.titles.get(key.project, key.project), "account": key.account}
            | {"model": max(session["costs"], key=session["costs"].get), "first": first, "last": last}
            | _tokens(dict(zip(REQUEST_VALUES, session["sums"], strict=True)))
        )
    rows.sort(key=lambda row: row["last"], reverse=True)
    return rows[:MAX_ROWS], len(rows)


def limits(connection: sqlite3.Connection, view: View, collected_ms: int) -> dict:
    """The windows of every account, with the share of each project as limit_share.py estimates it."""
    since = view.facts.edges[view.first]
    observations = [o for o in read_observations(connection, since) if o.checked_ms <= collected_ms]
    windows = limit_shares(observations, read_spend(connection, since), view.facts.now_ms, since)
    cost: dict[str, float] = defaultdict(float)
    for key, row in view.facts.requests.items():
        cost[key.project] += row[REQUEST_VALUES.index("cost")]
    # A project keeps its colour whatever the range: the order is that of all days that were read.
    order = [key for key, _ in sorted(cost.items(), key=lambda item: -item[1]) if key != UNATTRIBUTED]
    places = {key: place for place, key in enumerate(order[:COLORS])}
    rows = []
    for window in reversed(windows):
        if window["pool"] or not window["observed"]:
            continue
        shares = [
            {
                "title": view.facts.titles.get(part["project"], part["project"]),
                "color": places.get(part["project"]),
                "percent": round(part["percent"], 1),
            }
            for part in window["projects"]
            if part["percent"] >= 0.05
        ]
        rows.append(
            {"account": window["identity"], "kind": window["kind"], "start": window["start"], "end": window["end"]}
            | {"open": window["open"], "used": round(window["observed"], 1), "projects": shares}
            | {"unseen": round(window["unobserved"], 1), "unmatched": round(window["unmatched"], 1)}
            | {"last_seen": window["last_seen"]}
        )
    rows.sort(key=lambda row: (row["end"], row["kind"]), reverse=True)
    current = [row for row in rows if row["open"]]
    ended = [row for row in rows if not row["open"]]
    current.sort(key=lambda row: (row["account"], row["kind"] != "5h"))
    colors = [{"title": view.facts.titles.get(key, key), "color": place} for key, place in places.items()]
    return {"current": current, "ended": ended[:MAX_ROWS], "ended_count": len(ended), "colors": colors}


def notices(view: View, status: dict, demo: bool) -> list[dict]:
    """What a reader must know before trusting the numbers, the most serious first."""
    found = []

    def add(level: str, title: str, text: str) -> None:
        found.append({"level": level, "title": title, "text": text})

    if demo:
        add("info", "Demo", "Everything on this page is invented. Nothing of yours was read.")
    if failure := status.get("failure"):
        add(
            "error",
            "The last collection failed",
            f"The numbers are those of the last good one. What went wrong: {failure['error']}. If this stays, please report"
            " it.",
        )
    t3 = status.get("t3", {})
    if t3.get("state") == "unknown_format":
        since = t3.get("last_success_at")
        kept = "What was read before is kept." if since else "Nothing was read from it."
        add(
            "error",
            "This version does not know the format of your T3 Code database",
            f"Reading it has stopped, because the numbers could be wrong. {kept} Time and tasks end"
            f" {'at the last good reading' if since else 'here'}; tokens still come from the transcripts. Look for a newer"
            f" version of this tool. It was tested up to migration {T3_TESTED}, yours is"
            f" {t3.get('migration') or 'unknown'}. What differs: {t3.get('detail')}",
        )
    elif t3.get("state") == "failed":
        add("error", "T3 Code's database could not be read", t3.get("detail", ""))
    for name, label in (("claude", "Claude Code transcripts"), ("codex", "Codex rollouts")):
        if status.get(name, {}).get("state") == "failed":
            add("error", f"Some {label} could not be read", status[name]["detail"])
    for name, label in (("claude", "Claude Code"), ("codex", "Codex")):
        hours = status.get(name, {}).get("unread", {}).items()
        edges = view.facts.edges
        start, end = edges[view.first], edges[view.last + 1]
        lines = sum(count for hour, count in hours if start <= to_ms(f"{hour}:00:00.000Z") < end)
        if lines:
            add(
                "warning",
                f"Tokens and cost of {label} may be too low",
                f"In this range, {lines} {'line' if lines == 1 else 'lines'} of its transcripts had no usable token counts."
                f" A few can come from a session that broke off. When the number keeps growing, {label} has probably"
                " changed its format: look for a newer version of this tool.",
            )
    if status.get("conserved") is False:
        add("error", "The token counts do not add up", "Please report this. Run `collect --verbose` for the details.")
    foreign: dict[str, int] = defaultdict(int)
    for (day, driver), count in view.facts.foreign.items():
        if view.first <= day <= view.last:
            foreign[driver] += count
    if foreign:
        names = ", ".join(f"{name} ({count} runs)" for name, count in sorted(foreign.items()))
        add("warning", "Tokens of some agents are missing", f"Only their time is counted: {names}.")
    if view.usage["unpriced_tokens"]:
        named = [
            f"{model} ({compact(row['unpriced_tokens'])})"
            for model, row in view.requests_by("model").items()
            if row["unpriced_tokens"]
        ]
        add(
            "warning",
            f"{compact(view.usage['unpriced_tokens'])} tokens have no price",
            f"They are counted as tokens and left out of the cost: {', '.join(sorted(named))}. Requests in a fast mode have"
            " no price here either.",
        )
    if t3.get("newer") and t3.get("state") == "ok":
        add(
            "info",
            "T3 Code is newer than this tool was tested with",
            f"Its database is at migration {t3['migration']}; this version was tested up to {T3_TESTED} ({T3_TESTED_ON}). The"
            " format check passed, so the numbers should be right.",
        )
    if t3.get("state") == "missing":
        add(
            "info",
            "No T3 Code database found",
            "Time per task comes from T3 Code, so this page only has tokens and cost.",
        )
    return found


class Reporter:
    """Makes the documents, and reads the facts again only when a collection or a new day changed them."""

    def __init__(self, options: Settings, demo: bool = False):
        self.options, self.demo = options, demo
        self.key: tuple | None = None
        self.facts: Facts | None = None
        self.documents: dict[tuple, dict] = {}

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(f"{database(self.options.data_dir).resolve().as_uri()}?mode=ro", uri=True, timeout=10)

    def document(self, days: int = 7, project: str | None = None, now: dt.datetime | None = None) -> dict:
        now = now or utc_now()
        connection = self._connect()
        try:
            status, failure = read_status(connection), read_failure(connection)
            if not status:
                return {"collected_at": None, "failure": failure}
            status["failure"] = failure
            key = (status["collected_at"], failure and failure["at"], now.astimezone().date())
            if key != self.key:
                self.facts = Facts(connection, now, load_prices(self.options)[0])
                self.key, self.documents = key, {}
            if (days, project) not in self.documents:
                self.documents[days, project] = self._make(connection, status, days, project)
            return self.documents[days, project]
        finally:
            connection.close()

    def _make(self, connection: sqlite3.Connection, status: dict, days: int, project: str | None) -> dict:
        facts = self.facts
        if project not in facts.titles:
            project = None
        view = View(facts, days, project)
        known = [key.day for key in facts.requests] + [run.day for run in facts.runs]
        previous = None
        if view.first - days >= 0 and known and min(known) <= view.first - days:
            previous = totals(View(facts, days, project, days))
        task_rows, task_count = tasks(view)
        session_rows, session_count = sessions(view)
        order = sorted(facts.titles.items(), key=lambda item: item[1].lower())
        return {
            "collected_at": status["collected_at"],
            "failure": status["failure"],
            "demo": self.demo,
            "platform": sys.platform,
            "prices": status.get("prices"),
            "days": days,
            "from": facts.days[view.first].isoformat(),
            "to": facts.days[view.last].isoformat(),
            "project": project,
            "projects_known": [{"key": key, "title": title} for key, title in order],
            "notices": notices(view, status, self.demo),
            "has_t3": bool(facts.runs),
            "totals": totals(view),
            "previous": previous,
            "daily": daily(view),
            "time_parts": time_parts(view),
            "between": round(
                sum(gap.seconds for gap in view.gaps if gap.is_main and gap.category not in NOT_TASK_TIME)
            ),
            "projects": projects(view),
            "models": models(view),
            "token_kinds": token_kinds(view),
            "tasks": task_rows,
            "task_count": task_count,
            "sessions": session_rows,
            "session_count": session_count,
            "limits": limits(connection, view, to_ms(status["collected_at"])),
            "findings": findings(view),
        }


def empty_hint(options: Settings) -> list[Path]:
    """Where the collector looked, for a page without data."""
    return [
        options.t3_database,
        *(f / "projects" for f in options.claude_dirs),
        *(f / "sessions" for f in options.codex_dirs),
    ]
