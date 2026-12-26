"""collect --source attribution, part 1: which thread, task, project and account every model request belongs to.

  request -> session -> T3 provider thread -> thread -> project, and the task: the root of the thread's tree

A request that no T3 thread claims goes by its folder: `cwd`, or the folder slug when the source has no `cwd`. What is
left is UNATTRIBUTED, never dropped. Every request gets exactly one row in `token_attribution`, so the tokens before and
after must be equal; `attribution_runs` stores that comparison for each run.

A full run derives everything again and writes only the differences. So a thread that T3 links later, or a new alias,
corrects old rows too. A quick run does the same for the requests since a given moment.
"""

from __future__ import annotations

import datetime as dt
import re
import sqlite3
from bisect import bisect_right
from collections import Counter, defaultdict
from typing import NamedTuple

from .accounts import folder_account, identity, load_accounts, load_aliases
from .common import log

UNATTRIBUTED = "(unattributed)"
UNKNOWN = "(unknown)"

# method  session          a T3 thread has this session
#         fork             the request is in several sessions; this one had a run at the time, or is the oldest
#         native-subagent  an agy conversation without a thread, matched by its start time
#         cwd, slug        no thread; the working folder, or the transcript's folder name, lies in a known project
#         none             UNATTRIBUTED
# run_ordinal  the last run of the thread requested before the request. A subagent can outlive that run.
SCHEMA = """
CREATE TABLE IF NOT EXISTS thread_attribution (
    env            TEXT NOT NULL,
    thread_id      TEXT NOT NULL,
    task_thread_id TEXT NOT NULL,
    project_key    TEXT NOT NULL,      -- after load_aliases()
    PRIMARY KEY (env, thread_id)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS thread_attribution_task ON thread_attribution (env, task_thread_id);
CREATE TABLE IF NOT EXISTS token_attribution (
    env            TEXT NOT NULL,
    provider       TEXT NOT NULL,
    event_key      TEXT NOT NULL,
    session        TEXT NOT NULL,
    thread_id      TEXT,
    task_thread_id TEXT,
    run_ordinal    INTEGER,
    project_key    TEXT NOT NULL,
    account        TEXT NOT NULL,
    method         TEXT NOT NULL,
    PRIMARY KEY (env, provider, event_key)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS token_attribution_task ON token_attribution (env, task_thread_id);
CREATE INDEX IF NOT EXISTS token_events_ts ON token_events (env, ts);
CREATE TABLE IF NOT EXISTS attribution_runs (
    env                 TEXT NOT NULL,
    run_at              TEXT NOT NULL,
    provider            TEXT NOT NULL,
    since               TEXT NOT NULL,      -- the numbers are about the requests from here on; '' for all
    requests            INTEGER NOT NULL,
    tokens              INTEGER NOT NULL,   -- in token_events, before attribution
    tokens_attributed   INTEGER NOT NULL,
    tokens_unattributed INTEGER NOT NULL,
    tokens_rolled_up    INTEGER,            -- in daily_usage, over those of these days that are not frozen
    conserved           INTEGER NOT NULL,
    PRIMARY KEY (env, run_at, provider)
) WITHOUT ROWID;
"""
TOKENS = "input + cache_read + cache_write_5m + cache_write_1h + output"
PROVIDERS = {"claudeAgent": "claude", "antigravity": "agy", "codex": "codex"}  # T3 driver -> provider of token_events
BATCH = 5000
# An agy subagent's conversation starts within seconds of T3's subagent row, and ends soon after it.
START_WINDOW_S = 15
BEFORE_S, AFTER_S = 5, 60
RUN_SLACK_S = 2  # clocks of the provider and T3


class Project(NamedTuple):
    key: str
    first_seen: str
    last_seen: str


class Link(NamedTuple):
    """A T3 thread that claims a session."""

    thread_id: str
    instance: str
    method: str


class Run(NamedTuple):
    ordinal: int
    requested_at: str
    completed_at: str | None


def environment_names(connection: sqlite3.Connection) -> dict[str, str]:
    """T3's environment id -> our name for it, as each collected environment reported its own (t3db.collect_t3)."""
    try:
        query = "SELECT value, env FROM t3_state WHERE key = 'environment_id' AND value IS NOT NULL"
        return dict(connection.execute(query).fetchall())
    except sqlite3.OperationalError:  # no t3 source ran yet
        return {}


def delegate_roots(connection: sqlite3.Connection) -> dict[tuple[str, str], tuple[str, str]]:
    """(env, root thread) of a task that another environment delegated -> (env, root thread) of the task there.

    Where it runs, a delegate is its own root and carries `delegatedFrom`; the task it belongs to is the one of that
    thread in the other environment, which may itself be a delegate. A parent that was not collected leaves the task
    where it is."""
    names = environment_names(connection)
    try:
        tasks = {
            (env, thread_id): task
            for env, thread_id, task in connection.execute(
                "SELECT env, thread_id, task_thread_id FROM thread_attribution"
            )
        }
        rows = connection.execute(
            "SELECT env, thread_id, delegated_from_environment, delegated_from_thread FROM t3_threads"
            " WHERE delegated_from_environment IS NOT NULL"
        ).fetchall()
    except sqlite3.OperationalError:
        return {}
    parents = {}
    for env, thread_id, from_environment, from_thread in rows:
        other = names.get(from_environment)
        is_root = tasks.get((env, thread_id), thread_id) == thread_id
        if other and other != env and is_root and (other, from_thread) in tasks:
            parents[env, thread_id] = (other, tasks[other, from_thread])
    found = {}
    for key, parent in parents.items():
        seen = {key}
        while parent in parents and parent not in seen:
            seen.add(parent)
            parent = parents[parent]
        found[key] = parent
    return found


def seconds(moment: str) -> float:
    return dt.datetime.fromisoformat(moment.replace("Z", "+00:00")).timestamp()


def normal_path(path: str) -> str:
    """Forward slashes, no slash at the end; a Windows path in lower case."""
    path = path.replace("\\", "/").rstrip("/")
    return path.lower() if re.match(r"[A-Za-z]:", path) else path


def slug(path: str) -> str:
    """The name Claude Code gives the transcript folder of a working folder."""
    return re.sub(r"[^A-Za-z0-9]", "-", path)


class Paths:
    """Project folders and worktrees, also those that no longer exist."""

    def __init__(self, connection: sqlite3.Connection, env: str, keys: dict[str, str], aliases: dict[str, str]):
        self.paths: dict[str, list[Project]] = defaultdict(list)
        rows = connection.execute(
            "SELECT path, project_id, first_seen, last_seen FROM t3_project_paths WHERE env = ?", (env,)
        )
        for path, project_id, first_seen, last_seen in rows:
            if project_id in keys:
                self.paths[normal_path(path)].append(Project(keys[project_id], first_seen, last_seen))
        for path, key in aliases.items():
            self.paths.setdefault(path, [Project(key, "", "9")])
        self.slugs: dict[str, set[str]] = defaultdict(set)
        for path, projects in self.paths.items():
            self.slugs[slug(path)].update(project.key for project in projects)

    def find(self, path: str, moment: str) -> str | None:
        """The project of the longest known folder that is `path` or contains it."""
        path = normal_path(path)
        while path:
            if projects := self.paths.get(path):
                # One path can have had two projects: the one that used it at the time, else the latest.
                best = max(projects, key=lambda p: (p.first_seen <= moment <= p.last_seen, p.last_seen))
                return best.key
            path = path.rpartition("/")[0]
        return None

    def find_slug(self, name: str) -> str | None:
        """Like `find` for a folder slug. A slug does not show where a folder name ends, so `app-2` also matches `app`
        when `app-2` itself is not known. A slug of two projects matches none. Windows paths are known in lower case."""
        if re.match(r"[A-Za-z]--", name):
            name = name.lower()
        while name:
            if keys := self.slugs.get(name):
                return next(iter(keys)) if len(keys) == 1 else None
            name = name.rpartition("-")[0]
        return None


class Resolver:
    """Answers for one environment, from the t3_* tables."""

    def __init__(self, connection: sqlite3.Connection, env: str):
        self.connection, self.env = connection, env
        self.aliases = {normal_path(a["path"]): a["project_key"] for a in load_aliases() if a["env"] == env}
        self.keys = {
            project_id: self._alias(root) or key
            for project_id, key, root in self._rows("project_id, project_key, workspace_root", "t3_projects")
        }
        self.paths = Paths(connection, env, self.keys, self.aliases)
        self.threads = {
            row[0]: row[1:]
            for row in self._rows(
                "thread_id, project_id, parent_thread_id, root_thread_id, created_at, provider_instance_id",
                "t3_threads",
            )
        }
        self.runs: dict[str, list[Run]] = defaultdict(list)
        for thread_id, *run in self._rows("thread_id, ordinal, requested_at, completed_at", "t3_runs"):
            self.runs[thread_id].append(Run(*run))
        for runs in self.runs.values():
            runs.sort(key=lambda run: (run.requested_at, run.ordinal))
        self.links = self._links()
        self._link_agy_subagents()
        self.folder_accounts = self._folder_accounts()

    def _rows(self, columns: str, table: str, where: str = "") -> sqlite3.Cursor:
        return self.connection.execute(f"SELECT {columns} FROM {table} WHERE env = ? {where}", (self.env,))

    def _alias(self, path: str) -> str | None:
        path = normal_path(path)
        return next(
            (key for folder, key in self.aliases.items() if path == folder or path.startswith(folder + "/")), None
        )

    # Threads

    def project(self, thread_id: str) -> str:
        return self.keys.get(self.threads[thread_id][0], UNATTRIBUTED)

    def task(self, thread_id: str) -> str:
        """The top of the thread's tree in this environment. T3's own root id is the answer when a parent is not known.
        A root delegated from another environment joins the task there on the page, see `delegate_roots`."""
        seen = set()
        current = thread_id
        while current in self.threads and current not in seen:
            seen.add(current)
            _, parent, root, *_ = self.threads[current]
            if parent is None:
                return current
            if parent not in self.threads:
                return root
            current = parent
        return self.threads[thread_id][2]

    def run_at(self, thread_id: str, moment: str) -> Run | None:
        """The last run requested at or before the moment."""
        runs = self.runs.get(thread_id, [])
        index = bisect_right(runs, moment, key=lambda run: run.requested_at)
        return runs[index - 1] if index else None

    def was_running(self, thread_id: str, moment: str) -> bool:
        at = seconds(moment)
        return any(
            seconds(run.requested_at) - RUN_SLACK_S <= at
            and (run.completed_at is None or at <= seconds(run.completed_at) + RUN_SLACK_S)
            for run in self.runs.get(thread_id, [])
        )

    # Sessions

    def _links(self) -> dict[tuple[str, str], list[Link]]:
        """(provider, session) -> threads. T3 can list one pair twice; that stays one link."""
        links: dict[tuple[str, str], list[Link]] = defaultdict(list)
        rows = self._rows(
            "driver, native_id, thread_id, provider_instance_id",
            "t3_provider_threads",
            "AND native_id IS NOT NULL ORDER BY first_run_ordinal IS NULL, provider_thread_id",
        )
        for driver, native_id, thread_id, instance in rows:
            found = links[PROVIDERS.get(driver, driver), native_id]
            if thread_id in self.threads and thread_id not in {link.thread_id for link in found}:
                found.append(Link(thread_id, instance, "session"))
        return links

    def _link_agy_subagents(self) -> None:
        """T3 keeps no link for a native agy subagent. Pair each conversation without a thread with the subagent that
        started at the same moment, the closest pair first, each subagent once. Between parallel siblings the choice can
        be wrong; their task is the same."""
        conversations = [
            row
            for row in self._rows("conversation, started_at, first_request, last_request", "agy_conversations")
            if not self.links.get(("agy", row[0]))
        ]
        subagents = [
            row
            for row in self._rows(
                "child_thread_id, provider_instance_id, started_at, completed_at",
                "t3_subagents",
                "AND driver = 'antigravity' AND origin = 'provider_native' AND started_at IS NOT NULL",
            )
            if row[0] in self.threads
        ]
        pairs = []
        for conversation, started_at, first, last in conversations:
            start = seconds(started_at)
            for child, instance, sub_start, sub_end in subagents:
                offset = abs(start - seconds(sub_start))
                inside = (first is None or seconds(first) >= seconds(sub_start) - BEFORE_S) and (
                    last is None or sub_end is None or seconds(last) <= seconds(sub_end) + AFTER_S
                )
                if offset <= START_WINDOW_S and inside:
                    pairs.append((offset, conversation, child, instance))
        used = set()
        for _, conversation, child, instance in sorted(pairs):
            if conversation not in used and child not in used:
                used |= {conversation, child}
                self.links["agy", conversation] = [Link(child, instance, "native-subagent")]

    def _folder_accounts(self) -> dict[str, str]:
        """Config folder -> account, as seen on the sessions that do have a thread: `A or B` for a shared folder."""
        seen: dict[str, set[str]] = defaultdict(set)
        for provider, session, folder in self._rows("DISTINCT provider, session, config_dir", "token_events"):
            for link in self.links.get((provider, session), ()):
                seen[folder].add(self.account(link.instance))
        order = list(load_accounts().get(self.env, {}).values())
        return {
            folder: " or ".join(sorted(accounts, key=lambda a: (order.index(a) if a in order else len(order), a)))
            for folder, accounts in seen.items()
        }

    def account(self, instance: str | None) -> str:
        return (instance and identity(self.env, instance)) or UNKNOWN

    def pick(self, provider: str, sessions: list[str], moment: str) -> tuple[str, Link | None]:
        """The session that made a request. A fork copies the history of its original, so the original had a run at that
        time and the fork did not. If that does not decide, the thread that is oldest."""
        claims = [(session, link) for session in sessions for link in self.links.get((provider, session), ())]
        if not claims:
            return sessions[0], None
        if len(claims) == 1 and len(sessions) == 1:
            return claims[0]
        running = [claim for claim in claims if self.was_running(claim[1].thread_id, moment)]
        session, link = min(running or claims, key=lambda claim: (self.threads[claim[1].thread_id][3], claim[0]))
        return session, link._replace(method="fork")


def attribute_threads(resolver: Resolver) -> None:
    connection, env = resolver.connection, resolver.env
    known = {row[0]: row for row in resolver._rows("thread_id, task_thread_id, project_key", "thread_attribution")}
    rows = [(thread_id, resolver.task(thread_id), resolver.project(thread_id)) for thread_id in resolver.threads]
    with connection:
        connection.executemany(
            "INSERT OR REPLACE INTO thread_attribution VALUES (?, ?, ?, ?)",
            [(env, *row) for row in rows if known.get(row[0]) != row],
        )


def attribute_tokens(resolver: Resolver, since: str = "") -> Counter:
    """Write the attribution of every request that has none yet or a different one now; count what was written."""
    connection, env = resolver.connection, resolver.env
    shared: dict[tuple[str, str], list[str]] = defaultdict(list)
    for provider, event_key, session in resolver._rows("provider, event_key, session", "token_event_sessions"):
        shared[provider, event_key].append(session)
    tasks = {row[0]: row[1:] for row in resolver._rows("thread_id, task_thread_id, project_key", "thread_attribution")}
    query = (
        "SELECT e.ts, e.rowid, e.provider, e.event_key, e.session, e.ts, e.cwd, e.file, e.config_dir, a.session,"
        " a.thread_id, a.task_thread_id, a.run_ordinal, a.project_key, a.account, a.method FROM token_events e"
        " LEFT JOIN token_attribution a USING (env, provider, event_key)"
        " WHERE e.env = ? AND (e.ts, e.rowid) > (?, ?) ORDER BY e.ts, e.rowid LIMIT ?"
    )
    written: Counter = Counter()
    last = (since, 0)
    while rows := connection.execute(query, (env, *last, BATCH)).fetchall():
        last = rows[-1][:2]
        changed = []
        for _, _, provider, event_key, session, ts, cwd, file, config_dir, *stored in rows:
            sessions = shared.get((provider, event_key)) or [session]
            session, link = resolver.pick(provider, sessions, ts)
            if link:
                run = resolver.run_at(link.thread_id, ts)
                found = (link.thread_id, tasks[link.thread_id][0], run and run.ordinal, tasks[link.thread_id][1])
                result = (session, *found, resolver.account(link.instance), link.method)
            else:
                key, method = (resolver.paths.find(cwd, ts), "cwd") if cwd else (None, "cwd")
                if key is None and (folder := re.search(r"[\\/]projects[\\/]([^\\/]+)", file)):
                    key, method = resolver.paths.find_slug(folder[1]), "slug"
                if key is None:
                    key, method = UNATTRIBUTED, "none"
                account = resolver.folder_accounts.get(config_dir) or folder_account(config_dir) or UNKNOWN
                result = (session, None, None, None, key, account, method)
            if result != tuple(stored):
                changed.append((env, provider, event_key, *result))
                written[method if not link else link.method] += 1
        with connection:
            connection.executemany(f"INSERT OR REPLACE INTO token_attribution VALUES ({', '.join('?' * 10)})", changed)
    return written


def attribute(connection: sqlite3.Connection, env: str, since: str = "") -> tuple[Resolver, str]:
    """Returns the resolver and the moment from which requests were looked at: '' when a quick run was not enough."""
    connection.executescript(SCHEMA)
    resolver = Resolver(connection, env)
    attribute_threads(resolver)
    written = attribute_tokens(resolver, since)
    if since:
        events, rows = (
            connection.execute(f"SELECT count(*) FROM {table} WHERE env = ?", (env,)).fetchone()[0]
            for table in ("token_events", "token_attribution")
        )
        if events != rows:  # older requests came in
            since = ""
            written += attribute_tokens(resolver)
    log(
        f"attribution: {sum(written.values())} requests since {since or 'the beginning'} new or changed:"
        f" {dict(sorted(written.items()))}"
    )
    return resolver, since


def check_conservation(
    connection: sqlite3.Connection, env: str, run_at: str, since: str, rolled_up: dict[str, tuple[int, int]]
) -> bool:
    """Compare the tokens before and after attribution and in the daily table; store and log them per provider.
    `rolled_up` has (tokens in token_events, tokens in daily_usage) per provider for the days that were built."""
    before = connection.execute(
        f"SELECT provider, count(*), sum({TOKENS}) FROM token_events WHERE env = ? AND ts >= ? GROUP BY provider",
        (env, since),
    ).fetchall()
    after = {
        (provider, bool(attributed)): tokens
        for provider, attributed, tokens in connection.execute(
            f"SELECT provider, a.project_key != ?, sum({TOKENS}) FROM token_events"
            " JOIN token_attribution a USING (env, provider, event_key) WHERE env = ? AND ts >= ? GROUP BY 1, 2",
            (UNATTRIBUTED, env, since),
        )
    }
    ok = True
    for provider, requests, tokens in before:
        attributed, rest = after.get((provider, True), 0), after.get((provider, False), 0)
        facts, daily = rolled_up.get(provider, (0, 0))
        conserved = tokens == attributed + rest and facts == daily
        ok &= conserved
        with connection:
            connection.execute(
                f"INSERT OR REPLACE INTO attribution_runs VALUES ({', '.join('?' * 10)})",
                (env, run_at, provider, since, requests, tokens, attributed, rest, daily, conserved),
            )
        log(
            f"attribution ({provider}): {tokens} tokens = {attributed} attributed + {rest} unattributed"
            f" ({100 * rest / max(tokens, 1):.4f} %); {daily} in the daily table"
        )
        if not conserved:
            log(f"attribution ({provider}): NOT CONSERVED: {tokens} != {attributed + rest}, or {facts} != {daily}")
    return ok
