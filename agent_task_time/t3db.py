"""Copy the facts that the statistics need from T3's database.

T3's statev2.sqlite is large and in production, so it is opened read-only, read by thread through indexes, and only in
short transactions. A thread's `updated_at` moves with nearly every change below it: that is the watermark. The two
exceptions are handled apart: pull-request links are read for all threads on every run, and threads with something
active at the previous run are read again.

Rows are only added or updated, never removed. T3 erases the runs, items and messages of a deleted thread within a
second, so what was collected before is all that is left of it.

Not copied: prompts, messages and command output. Commands go through redact.py.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import sqlite3
import subprocess
import time
from collections import Counter
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit

from .common import iso, log, utc_now
from .host_config import EXTRA_T3_INDEXES, THREADS_MAY_LACK_PULL_REQUESTS
from .limits import open_database
from .redact import RULES, clean_stored, redact_tokens, sanitize_command
from .triggers import classify

SCHEMA = """
CREATE TABLE IF NOT EXISTS t3_projects (
    env            TEXT NOT NULL,
    project_id     TEXT NOT NULL,
    project_key    TEXT NOT NULL,     -- host/owner/repo of origin, else the folder name
    key_source     TEXT NOT NULL,     -- origin or folder
    title          TEXT NOT NULL,
    workspace_root TEXT NOT NULL,
    created_at     TEXT NOT NULL,
    updated_at     TEXT NOT NULL,
    deleted_at     TEXT,
    PRIMARY KEY (env, project_id)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS t3_project_paths (
    env        TEXT NOT NULL,
    path       TEXT NOT NULL,
    project_id TEXT NOT NULL,
    kind       TEXT NOT NULL,         -- workspace or worktree
    first_seen TEXT NOT NULL,
    last_seen  TEXT NOT NULL,
    PRIMARY KEY (env, path, project_id)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS t3_threads (
    env                        TEXT NOT NULL,
    thread_id                  TEXT NOT NULL,
    project_id                 TEXT NOT NULL,
    title                      TEXT NOT NULL,
    parent_thread_id           TEXT,
    relationship               TEXT,  -- subagent or fork
    root_thread_id             TEXT NOT NULL,
    forked_from_thread_id      TEXT,
    delegated_from_environment TEXT,  -- set on a thread that another environment delegated to this one
    delegated_from_thread      TEXT,
    created_by                 TEXT NOT NULL,
    creation_source            TEXT NOT NULL,
    provider_instance_id       TEXT,
    branch                     TEXT,
    worktree_path              TEXT,
    created_at                 TEXT NOT NULL,
    updated_at                 TEXT NOT NULL,
    archived_at                TEXT,
    deleted_at                 TEXT,
    PRIMARY KEY (env, thread_id)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS t3_threads_root ON t3_threads (env, root_thread_id);
CREATE TABLE IF NOT EXISTS t3_runs (
    env                  TEXT NOT NULL,
    run_id               TEXT NOT NULL,
    thread_id            TEXT NOT NULL,
    ordinal              INTEGER NOT NULL,
    provider_thread_id   TEXT,
    provider_instance_id TEXT,
    model                TEXT NOT NULL,
    effort               TEXT,
    status               TEXT NOT NULL,
    requested_at         TEXT NOT NULL,
    started_at           TEXT,
    completed_at         TEXT,
    trigger_message_id   TEXT NOT NULL,
    trigger_category     TEXT NOT NULL,  -- see triggers.py
    trigger_detail       TEXT,
    PRIMARY KEY (env, run_id)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS t3_runs_thread ON t3_runs (env, thread_id, ordinal);
CREATE TABLE IF NOT EXISTS t3_messages (   -- role user only; assistant messages are items
    env               TEXT NOT NULL,
    message_id        TEXT NOT NULL,
    thread_id         TEXT NOT NULL,
    run_id            TEXT,
    role              TEXT NOT NULL,
    created_by        TEXT NOT NULL,
    creation_source   TEXT NOT NULL,
    sender_thread_id  TEXT,
    category          TEXT NOT NULL,       -- classify() of this message, also when it only joined a run
    category_detail   TEXT,
    created_at        TEXT NOT NULL,
    PRIMARY KEY (env, message_id)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS t3_messages_run ON t3_messages (env, run_id);
CREATE TABLE IF NOT EXISTS t3_items (
    env                TEXT NOT NULL,
    item_id            TEXT NOT NULL,
    thread_id          TEXT NOT NULL,
    run_id             TEXT,               -- NULL in native subagent threads, which have no runs
    driver             TEXT,
    type               TEXT NOT NULL,
    tool_name          TEXT,
    status             TEXT NOT NULL,
    started_at         TEXT,
    completed_at       TEXT,
    command            TEXT,               -- redacted, at most 500 characters
    command_form       TEXT,               -- full, truncated or program
    command_programs   TEXT,               -- every program in the whole command, separated by spaces
    command_timeout_s  REAL,               -- the agent's own `timeout N`
    exit_code          INTEGER,            -- Codex only
    timed_out          INTEGER,            -- 1: the output starts with a Bash timeout marker
    timeout_form       TEXT,               -- moved_to_background or killed
    timeout_cap_s      REAL,
    background_form    TEXT,               -- timeout, requested or by_user
    background_id      TEXT,
    file_path          TEXT,
    path_count         INTEGER,
    lines_added        INTEGER,            -- NULL: the payload has no usable diff
    lines_removed      INTEGER,
    failure_class      TEXT,
    failure_code       TEXT,               -- oom_kill, mcp_timeout, api_error_500, …: T3's code, see failure_code()
    PRIMARY KEY (env, item_id)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS t3_items_thread ON t3_items (env, thread_id, started_at);
CREATE TABLE IF NOT EXISTS t3_subagents (
    env                   TEXT NOT NULL,
    subagent_id           TEXT NOT NULL,
    thread_id             TEXT NOT NULL,   -- the parent
    run_id                TEXT,
    child_thread_id       TEXT,
    provider_thread_id    TEXT,
    remote_environment_id TEXT,
    remote_thread_id      TEXT,
    origin                TEXT NOT NULL,
    driver                TEXT,            -- `remote` for a delegate in another environment
    provider_instance_id  TEXT,
    model                 TEXT,
    effort                TEXT,
    executed_model        TEXT,
    native_task_id        TEXT,
    status                TEXT NOT NULL,
    started_at            TEXT,
    completed_at          TEXT,
    PRIMARY KEY (env, subagent_id)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS t3_subagents_thread ON t3_subagents (env, thread_id);
CREATE INDEX IF NOT EXISTS t3_subagents_child ON t3_subagents (env, child_thread_id);
CREATE TABLE IF NOT EXISTS t3_provider_threads (
    env                  TEXT NOT NULL,
    provider_thread_id   TEXT NOT NULL,
    thread_id            TEXT,
    driver               TEXT NOT NULL,
    provider_instance_id TEXT NOT NULL,    -- decides the account
    native_id            TEXT,             -- the provider's own session id; not unique, T3 can list one twice
    first_run_ordinal    INTEGER,
    last_run_ordinal     INTEGER,
    updated_at           TEXT NOT NULL,
    PRIMARY KEY (env, provider_thread_id)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS t3_provider_threads_native ON t3_provider_threads (env, native_id);
CREATE TABLE IF NOT EXISTS t3_pull_requests (
    env           TEXT NOT NULL,
    thread_id     TEXT NOT NULL,
    host          TEXT NOT NULL,
    repository    TEXT NOT NULL,
    number        INTEGER NOT NULL,
    url           TEXT NOT NULL,
    source        TEXT NOT NULL,           -- created, agent, … : how the link was made
    linked        INTEGER NOT NULL,        -- 0: the link was removed from a thread that still exists
    linked_at     TEXT NOT NULL,
    state         TEXT,
    is_draft      INTEGER,
    head_branch   TEXT,
    base_branch   TEXT,
    additions     INTEGER,
    deletions     INTEGER,
    changed_files INTEGER,
    merged_at     TEXT,
    closed_at     TEXT,
    synced_at     TEXT,
    PRIMARY KEY (env, thread_id, host, repository, number)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS t3_state (
    env   TEXT NOT NULL,
    key   TEXT NOT NULL,                   -- watermark, last_success_at, last_error; redaction_rules has env ''
    value TEXT,
    PRIMARY KEY (env, key)
) WITHOUT ROWID;
"""
KEYS = {
    "t3_projects": ("env", "project_id"),
    "t3_threads": ("env", "thread_id"),
    "t3_runs": ("env", "run_id"),
    "t3_messages": ("env", "message_id"),
    "t3_items": ("env", "item_id"),
    "t3_subagents": ("env", "subagent_id"),
    "t3_provider_threads": ("env", "provider_thread_id"),
    "t3_pull_requests": ("env", "thread_id", "host", "repository", "number"),
    "t3_state": ("env", "key"),
}

OVERLAP = dt.timedelta(minutes=10)
BATCH = 20  # threads per commit in our own database
SAMPLE_THREADS = 5
SAMPLE_ROWS = 50
P = "orchestration_v2_projection_"
PROJECT_INDEX = f"{P}threads_project_updated_idx"

# What this module reads from T3. A column that is missing here stops the source.
PROJECT_COLUMNS = ("project_id", "title", "workspace_root", "created_at", "updated_at", "deleted_at")
THREAD_COLUMNS = (
    "thread_id",
    "project_id",
    "title",
    "provider_instance_id",
    "created_at",
    "updated_at",
    "archived_at",
    "deleted_at",
    "payload_json",
)
CHILD_COLUMNS = {
    "messages": ("message_id", "thread_id", "run_id", "role", "created_at", "payload_json"),
    "runs": (
        "run_id",
        "thread_id",
        "ordinal",
        "provider_thread_id",
        "provider_instance_id",
        "status",
        "requested_at",
        "completed_at",
        "payload_json",
    ),
    "turn_items": ("turn_item_id", "thread_id", "run_id", "type", "status", "payload_json"),
    "subagents": (
        "subagent_id",
        "thread_id",
        "run_id",
        "child_thread_id",
        "provider_thread_id",
        "origin",
        "driver",
        "provider_instance_id",
        "status",
        "started_at",
        "completed_at",
        "payload_json",
    ),
    "provider_threads": (
        "provider_thread_id",
        "thread_id",
        "driver",
        "provider_instance_id",
        "first_run_ordinal",
        "last_run_ordinal",
        "updated_at",
        "payload_json",
    ),
}
CHILD_QUERIES = {
    table: f"SELECT {', '.join(columns)} FROM {P}{table} WHERE thread_id = ?"
    + (" AND role = 'user'" if table == "messages" else "")
    for table, columns in CHILD_COLUMNS.items()
}
THREAD_QUERY = f"SELECT {', '.join(THREAD_COLUMNS)} FROM {P}threads WHERE thread_id = ?"
MESSAGE_QUERY = f"SELECT payload_json FROM {P}messages WHERE message_id = ?"
# The WHERE clause must stay equal to that of threads_pull_requests_idx, or SQLite scans the table.
PULL_REQUEST_QUERY = (
    f"SELECT thread_id, json_extract(payload_json, '$.pullRequests') FROM {P}threads WHERE deleted_at IS NULL"
    " AND (CASE WHEN json_valid(payload_json) THEN json_type(payload_json, '$.pullRequests[0]') END) IS NOT NULL"
)

ACTIVE = ("queued", "pending", "preparing", "starting", "running", "waiting")
SCHEMA += EXTRA_T3_INDEXES
# As literals, so that the partial indexes below serve `active_threads`: without them each run read all of t3_runs.
IS_ACTIVE = f"status IN ({', '.join(repr(status) for status in ACTIVE)})"
SCHEMA += "".join(
    f"CREATE INDEX IF NOT EXISTS {table}_active ON {table} (env, thread_id) WHERE {IS_ACTIVE};\n"
    for table in ("t3_runs", "t3_subagents")
)
STATUSES = {*ACTIVE, "idle", "completed", "interrupted", "failed", "cancelled", "rolled_back"}
ITEM_TYPES = {
    "approval_request",
    "assistant_message",
    "checkpoint",
    "command_execution",
    "compaction",
    "dynamic_tool",
    "error",
    "file_change",
    "file_search",
    "handoff",
    "handoff_request",
    "link_request",
    "notification",
    "reasoning",
    "run_interrupt_request",
    "run_interrupt_result",
    "secret_request",
    "subagent",
    "system_notice",
    "todo_list",
    "user_input_request",
    "user_message",
    "web_search",
}
CREATED_BY = {"user", "agent"}
CREATION_SOURCES = {"web", "mobile", "server", "mcp", "provider"}
RELATIONSHIPS = {None, "subagent", "fork"}
ORIGINS = {"app_owned", "provider_native"}
NOTIFICATION_KINDS = {None, "monitor", "background_command", "background_task", "delegated_task", "system"}

# Only at the start of the output: further on it is the content of a file or log.
MOVED = re.compile(r"Command did not complete within its (\d+)s timeout and was moved to the background \(ID: (\w+)\)")
KILLED = re.compile(r"(?:Error: )?(?:Exit code \d+\n)?Command timed out after (?:(\d+)h ?)?(?:(\d+)m ?)?(?:([\d.]+)s)?")
BACKGROUND = re.compile(r"Command (running in background|was manually backgrounded by user) with ID: (\w+)")
HUNK = re.compile(r"@@ -\d+(?:,(\d+))? \+\d+(?:,(\d+))? @@")
# T3 runs this step itself and files it as a command.
WORKSPACE_STEP = "Preparing workspace"


class SchemaMismatch(Exception):
    """T3's database is not what this module was written for."""


def _need(obj: dict, key: str, kinds: type | tuple[type, ...], where: str):
    value = obj.get(key)
    if key not in obj or not isinstance(value, kinds):
        found = type(value).__name__ if key in obj else "absent"
        raise SchemaMismatch(f"{where}.{key}: {found}, expected {kinds}")
    return value


def _one_of(value, allowed: Iterable, where: str):
    if value not in allowed:
        raise SchemaMismatch(f"{where}: unknown value {str(value)[:60]!r}")
    return value


def _payload(text: str, where: str) -> dict:
    try:
        payload = json.loads(text)
    except ValueError as error:
        raise SchemaMismatch(f"{where}: payload_json is not JSON") from error
    if not isinstance(payload, dict):
        raise SchemaMismatch(f"{where}: payload_json is not an object")
    return payload


@contextmanager
def _reading(where: str) -> Iterator[None]:
    """A value of another type than expected, somewhere in a payload, is an unknown format too."""
    try:
        yield
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError) as error:
        raise SchemaMismatch(f"{where}: unexpected value ({type(error).__name__}: {str(error)[:100]})") from error


def _checked(row: dict, where: str) -> dict:
    """The row, when every value can be stored and every moment can be read later on."""
    for name, value in row.items():
        if value is None:
            continue
        if not isinstance(value, (str, int, float)):
            raise SchemaMismatch(f"{where}.{name}: {type(value).__name__}")
        if name.endswith("_at") and dt.datetime.fromisoformat(value.replace("Z", "+00:00")).tzinfo is None:
            raise SchemaMismatch(f"{where}.{name}: a moment without a time zone")
    return row


def _effort(selection: dict | None) -> str | None:
    """Claude calls it effort, Codex reasoningEffort, Antigravity thought_level."""
    for option in (selection or {}).get("options") or []:
        if option.get("id") in ("effort", "reasoningEffort", "thought_level"):
            return option.get("value")
    return None


def canonical_remote(url: str) -> str | None:
    """host/owner/repo in lower case without .git, like T3's repositoryIdentity.canonicalKey. None if it is no such
    URL. User names and passwords in the URL are dropped."""
    url = url.strip().lower()
    if re.match(r"(?:ssh|https?|git)://", url):
        try:
            parts = urlsplit(url)
            host, path = parts.hostname, parts.path
        except ValueError:
            return None
    else:
        match = re.match(r"(?:[^-@/\\:\s][^/\\:\s]*@)?(\[[0-9a-f:.]+\]|[^@:/\\\s\[\]]{2,}):/?([^\s:][^:]*)$", url)
        if not match:
            return None
        host, path = match[1], match[2]
    segments = [quote(unquote(part).lower(), safe="!'()*").lower() for part in path.split("/") if part]
    if not host or len(segments) < 2:
        return None
    return f"{host}/{'/'.join(segments).removesuffix('.git')}"


def project_key(root: str, origins: dict[str, dict] | None = None) -> tuple[str, str] | None:
    """(key, source) of a workspace folder; None when the folder is gone, so that a known key is kept. `origins` holds
    what `git remote get-url origin` said in the folders of another computer; a folder it lacks is gone."""
    if origins is not None:
        if not isinstance(found := origins.get(root), dict):
            return None
        url = found.get("url")
        key = canonical_remote(url) if isinstance(url, str) else None
        return (key, "origin") if key else (_folder(root), "folder")
    if not os.path.isdir(root):  # Path.is_dir() raises on a folder that we may not enter
        return None
    try:
        result = subprocess.run(
            ["git", "-C", root, "remote", "get-url", "origin"],
            check=False,  # no repository or no origin is a normal answer
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        log(f"git failed in {root}: {type(error).__name__}")
        return None
    key = canonical_remote(result.stdout) if result.returncode == 0 else None
    return (key, "origin") if key else (_folder(root), "folder")


def _folder(root: str) -> str:
    return re.split(r"[/\\]", root.rstrip("/\\"))[-1].lower() or root


def count_diff(diff: str) -> tuple[int, int, int] | None:
    """(added, removed, files) of a unified diff; None when it has no hunk. Counts by the hunk header, so content
    that starts with `+++` is still content."""
    added = removed = files = old_left = new_left = 0
    hunks = False
    for line in diff.split("\n"):
        if old_left > 0 or new_left > 0:
            mark = line[:1]
            if mark == "+":
                added += 1
                new_left -= 1
            elif mark == "-":
                removed += 1
                old_left -= 1
            elif mark != "\\":
                old_left -= 1
                new_left -= 1
        elif match := HUNK.match(line):
            hunks = True
            old_left, new_left = (1 if size is None else int(size) for size in match.groups())
        elif line.startswith("+++ "):
            files += 1
    return (added, removed, max(files, 1)) if hunks else None


def output_markers(output: str) -> dict:
    """How a Bash call ended, from the start of its output."""
    if match := MOVED.match(output):
        return {
            "timed_out": 1,
            "timeout_form": "moved_to_background",
            "timeout_cap_s": float(match[1]),
            "background_form": "timeout",
            "background_id": match[2],
        }
    if match := KILLED.match(output):
        hours, minutes, seconds = (float(part or 0) for part in match.groups())
        cap = hours * 3600 + minutes * 60 + seconds
        return {"timed_out": 1, "timeout_form": "killed", "timeout_cap_s": cap or None}
    if match := BACKGROUND.match(output):
        form = "requested" if match[1].startswith("running") else "by_user"
        return {"timed_out": 0, "background_form": form, "background_id": match[2]}
    return {"timed_out": 0}


def thread_row(row: sqlite3.Row) -> dict:
    where = f"thread {row['thread_id']}"
    payload = _payload(row["payload_json"], where)
    lineage = _need(payload, "lineage", dict, where)
    if "pullRequests" in payload or not THREADS_MAY_LACK_PULL_REQUESTS:
        _need(payload, "pullRequests", list, where)
    delegated = payload.get("delegatedFrom") or {}
    return {
        "thread_id": row["thread_id"],
        "project_id": row["project_id"],
        "title": redact_tokens(row["title"]),
        "parent_thread_id": _need(lineage, "parentThreadId", (str, type(None)), where),
        "relationship": _one_of(lineage.get("relationshipToParent"), RELATIONSHIPS, f"{where} relationship"),
        "root_thread_id": _need(lineage, "rootThreadId", str, where),
        "forked_from_thread_id": (payload.get("forkedFrom") or {}).get("threadId"),
        "delegated_from_environment": _need(delegated, "environmentId", str, where) if delegated else None,
        "delegated_from_thread": _need(delegated, "threadId", str, where) if delegated else None,
        "created_by": _one_of(payload.get("createdBy"), CREATED_BY, f"{where} createdBy"),
        "creation_source": _one_of(payload.get("creationSource"), CREATION_SOURCES, f"{where} creationSource"),
        "provider_instance_id": row["provider_instance_id"],
        "branch": payload.get("branch"),
        "worktree_path": _need(payload, "worktreePath", (str, type(None)), where),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "archived_at": row["archived_at"],
        "deleted_at": row["deleted_at"],
    }


def message_row(row: sqlite3.Row, payload: dict) -> dict:
    where = f"message {row['message_id']}"
    created_by = _one_of(payload.get("createdBy"), CREATED_BY, f"{where} createdBy")
    source = _one_of(payload.get("creationSource"), CREATION_SOURCES, f"{where} creationSource")
    if notification := payload.get("notification"):
        kind = _need(notification, "source", dict, where).get("kind")
        _one_of(kind, NOTIFICATION_KINDS, f"{where} notification.source.kind")
    category, detail = classify(row["message_id"], payload)
    return {
        "message_id": row["message_id"],
        "thread_id": row["thread_id"],
        "run_id": row["run_id"],
        "role": row["role"],
        "created_by": created_by,
        "creation_source": source,
        "sender_thread_id": payload.get("senderThreadId"),
        "category": category,
        "category_detail": detail,
        "created_at": row["created_at"],
    }


def run_row(row: sqlite3.Row, payload: dict, trigger: dict | None) -> dict:
    where = f"run {row['run_id']}"
    status = _one_of(row["status"], STATUSES, f"{where} status")
    selection = _need(payload, "modelSelection", dict, where)
    message_id = _need(payload, "userMessageId", str, where)
    # A cancelled or interrupted run may never have started.
    started_at = _need(payload, "startedAt", str, where) if status == "completed" else payload.get("startedAt")
    category, detail = classify(message_id, trigger, row["ordinal"])
    return {
        "run_id": row["run_id"],
        "thread_id": row["thread_id"],
        "ordinal": row["ordinal"],
        "provider_thread_id": row["provider_thread_id"],
        "provider_instance_id": row["provider_instance_id"],
        "model": _need(selection, "model", str, where),
        "effort": _effort(selection),
        "status": status,
        "requested_at": row["requested_at"],
        "started_at": started_at,
        "completed_at": row["completed_at"],
        "trigger_message_id": message_id,
        "trigger_category": category,
        "trigger_detail": detail,
    }


ITEM_DETAILS = (
    "tool_name",
    "command",
    "command_form",
    "command_programs",
    "command_timeout_s",
    "exit_code",
    "timed_out",
    "timeout_form",
    "timeout_cap_s",
    "background_form",
    "background_id",
    "file_path",
    "path_count",
    "lines_added",
    "lines_removed",
    "failure_class",
    "failure_code",
)


def item_row(row: sqlite3.Row) -> dict:
    where = f"item {row['turn_item_id']}"
    payload = _payload(row["payload_json"], where)
    kind = _one_of(row["type"], ITEM_TYPES, f"{where} type")
    driver = (payload.get("nativeItemRef") or {}).get("driver")
    item = {
        "item_id": row["turn_item_id"],
        "thread_id": row["thread_id"],
        "run_id": row["run_id"],
        "driver": driver,
        "type": kind,
        "status": _one_of(row["status"], STATUSES, f"{where} status"),
        "started_at": _need(payload, "startedAt", (str, type(None)), where),
        "completed_at": _need(payload, "completedAt", (str, type(None)), where),
        **dict.fromkeys(ITEM_DETAILS),
    }
    # Claude always sends these two when the call is done. Without this check a renamed key would read as "no marker".
    is_done_claude_item = driver == "claudeAgent" and row["status"] == "completed"
    if kind == "command_execution":
        command = _need(payload, "input", str, where)
        output = _need(payload, "output", str, where) if is_done_claude_item else payload.get("output")
        item.update(output_markers(output if isinstance(output, str) else ""))
        item["exit_code"] = payload.get("exitCode")
        if driver is None and command == WORKSPACE_STEP:
            item["tool_name"] = WORKSPACE_STEP
        else:
            text, form, programs, timeout_s = sanitize_command(command)
            item.update(command=text, command_form=form, command_programs=programs, command_timeout_s=timeout_s)
    elif kind == "dynamic_tool":
        item["tool_name"] = redact_tokens(_need(payload, "toolName", str, where))[:120]
    elif kind == "file_change":
        item["file_path"] = redact_tokens(_need(payload, "fileName", str, where))
        item["path_count"] = 1
        diff = _need(payload, "diffStr", str, where) if is_done_claude_item else payload.get("diffStr")
        if isinstance(diff, str) and (counts := count_diff(diff)):
            item["lines_added"], item["lines_removed"], item["path_count"] = counts
    elif kind == "checkpoint":
        files = _need(payload, "files", list, where)
        item["path_count"] = len(files)
        item["lines_added"] = sum(_need(file, "additions", int, where) for file in files)
        item["lines_removed"] = sum(_need(file, "deletions", int, where) for file in files)
    elif kind == "error":
        failure = _need(payload, "failure", dict, where)
        item["failure_class"], item["failure_code"] = failure.get("class"), failure_code(failure)
    return item


def failure_code(failure: dict) -> str | None:
    """T3's own code. It gives none when Claude's MCP tools did not start in time; only that message is recognised."""
    code = failure.get("code")
    if isinstance(code, str) and re.fullmatch(r"\w{1,40}", code):
        return code
    return "mcp_timeout" if "timed out while registering its MCP tools" in str(failure.get("message")) else None


def subagent_row(row: sqlite3.Row) -> dict:
    where = f"subagent {row['subagent_id']}"
    payload = _payload(row["payload_json"], where)
    remote = payload.get("remoteChild") or {}
    if row["driver"] == "remote":
        remote = _need(payload, "remoteChild", dict, where)
    return {
        "subagent_id": row["subagent_id"],
        "thread_id": row["thread_id"],
        "run_id": row["run_id"],
        "child_thread_id": row["child_thread_id"],
        "provider_thread_id": row["provider_thread_id"],
        "remote_environment_id": _need(remote, "environmentId", str, where) if remote else None,
        "remote_thread_id": _need(remote, "threadId", str, where) if remote else None,
        "origin": _one_of(row["origin"], ORIGINS, f"{where} origin"),
        "driver": row["driver"],
        "provider_instance_id": row["provider_instance_id"],
        "model": payload.get("model"),
        "effort": _effort(payload.get("modelSelection")),
        "executed_model": payload.get("executedModel"),
        "native_task_id": (payload.get("nativeTaskRef") or {}).get("nativeId"),
        "status": _one_of(row["status"], STATUSES, f"{where} status"),
        "started_at": row["started_at"],
        "completed_at": row["completed_at"],
    }


def provider_thread_row(row: sqlite3.Row) -> dict:
    where = f"provider thread {row['provider_thread_id']}"
    payload = _payload(row["payload_json"], where)
    if not row["driver"] or not row["provider_instance_id"]:
        raise SchemaMismatch(f"{where}: no driver or provider_instance_id")
    native = _need(payload, "nativeThreadRef", (dict, type(None)), where)
    return {
        "provider_thread_id": row["provider_thread_id"],
        "thread_id": row["thread_id"],
        "driver": row["driver"],
        "provider_instance_id": row["provider_instance_id"],
        "native_id": _need(native, "nativeId", str, where) if native else None,
        "first_run_ordinal": row["first_run_ordinal"],
        "last_run_ordinal": row["last_run_ordinal"],
        "updated_at": row["updated_at"],
    }


def pull_request_row(thread_id: str, link: dict) -> dict:
    where = f"pull request of thread {thread_id}"
    snapshot = link.get("snapshot") or {}
    return {
        "thread_id": thread_id,
        "host": _need(link, "host", str, where),
        "repository": _need(link, "repository", str, where),
        "number": _need(link, "number", int, where),
        "url": _need(link, "url", str, where),
        "source": _need(link, "source", str, where),
        "linked": 1,
        "linked_at": _need(link, "linkedAt", str, where),
        "state": snapshot.get("state"),
        "is_draft": snapshot.get("isDraft"),
        "head_branch": snapshot.get("headBranch"),
        "base_branch": snapshot.get("baseBranch"),
        "additions": snapshot.get("additions"),
        "deletions": snapshot.get("deletions"),
        "changed_files": snapshot.get("changedFiles"),
        "merged_at": snapshot.get("mergedAt"),
        "closed_at": snapshot.get("closedAt"),
        "synced_at": snapshot.get("syncedAt"),
    }


class Source:
    """T3's database, read-only."""

    def __init__(self, path: Path):
        self.db = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, isolation_level=None, timeout=10)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA query_only = 1")
        self.longest_read_s = 0.0
        self.has_project_index = False

    def close(self) -> None:
        self.db.close()

    def check_schema(self) -> None:
        """Compare tables, columns, query plans, and the JSON keys and values of the newest threads."""
        expected = {"projection_projects": PROJECT_COLUMNS, f"{P}threads": THREAD_COLUMNS}
        expected |= {f"{P}{table}": columns for table, columns in CHILD_COLUMNS.items()}
        for table, columns in expected.items():
            found = {row["name"] for row in self.db.execute(f"PRAGMA table_info({table})")}
            if missing := [column for column in columns if column not in found]:
                raise SchemaMismatch(f"table {table}: " + (f"no column {', '.join(missing)}" if found else "missing"))
        for query in (THREAD_QUERY, MESSAGE_QUERY, *CHILD_QUERIES.values()):
            plan = [row["detail"] for row in self.db.execute(f"EXPLAIN QUERY PLAN {query}", ("x",))]
            if not all(step.startswith("SEARCH") for step in plan):
                raise SchemaMismatch(f"no index for: {query[:200]} ({'; '.join(plan)})")
        indexes = {row["name"] for row in self.db.execute(f"PRAGMA index_list({P}threads)")}
        self.has_project_index = PROJECT_INDEX in indexes
        if not self.has_project_index:
            log(f"index {PROJECT_INDEX} is gone; scanning the thread table instead")
        newest = []
        for project_id in self.project_ids():
            newest += self.db.execute(
                f"SELECT updated_at, thread_id FROM {P}threads WHERE project_id = ? AND deleted_at IS NULL"
                " ORDER BY updated_at DESC LIMIT 1",
                (project_id,),
            ).fetchall()
        for row in sorted(newest, key=tuple, reverse=True)[:SAMPLE_THREADS]:
            self.read_threads([row["thread_id"]], limit=SAMPLE_ROWS)

    def project_ids(self) -> list[str]:
        # A project row may be gone while its threads are not.
        query = f"SELECT project_id FROM projection_projects UNION SELECT DISTINCT project_id FROM {P}threads"
        return [row[0] for row in self.db.execute(query)]

    def projects(self) -> list[dict]:
        rows = self.db.execute(f"SELECT {', '.join(PROJECT_COLUMNS)} FROM projection_projects")
        with _reading("projects"):
            return [_checked(dict(row), f"project {row['project_id']}") for row in rows]

    def changed_threads(self, since: str) -> list[tuple[str, str]]:
        """(thread id, updated_at) of the threads changed at or after `since`; all of them for ''."""
        query = f"SELECT thread_id, updated_at FROM {P}threads WHERE updated_at >= ?"
        if not self.has_project_index:
            return [tuple(row) for row in self.db.execute(query, (since,))]
        found = []
        for project_id in self.project_ids():
            found += map(tuple, self.db.execute(f"{query} AND project_id = ?", (since, project_id)))
        return found

    def failure_codes(self, item_ids: list[str]) -> dict[str, str]:
        found = {}
        for item_id in item_ids:
            query = f"SELECT payload_json FROM {P}turn_items WHERE turn_item_id = ?"
            row = self.db.execute(query, (item_id,)).fetchone()
            code = row and failure_code(_payload(row["payload_json"], f"item {item_id}").get("failure") or {})
            if code:
                found[item_id] = code
        return found

    def _begin(self) -> float:
        self.db.execute("BEGIN")
        return time.perf_counter()

    def _end(self, started: float) -> None:
        self.db.execute("ROLLBACK")
        self.longest_read_s = max(self.longest_read_s, time.perf_counter() - started)

    def read_threads(self, thread_ids: list[str], limit: int = -1) -> dict[str, list[dict]]:
        """The rows of these threads per target table. Each thread has its own read transaction: it is complete in
        itself, and one thread can take more than a second."""
        rows: dict[str, list[dict]] = {
            table: []
            for table in ("t3_threads", "t3_runs", "t3_messages", "t3_items", "t3_subagents", "t3_provider_threads")
        }
        for thread_id in thread_ids:
            started = self._begin()
            try:
                with _reading(f"thread {thread_id}"):
                    self._read_thread(thread_id, limit, rows)
            finally:
                self._end(started)
        return rows

    def _read_thread(self, thread_id: str, limit: int, rows: dict[str, list[dict]]) -> None:
        thread = self.db.execute(THREAD_QUERY, (thread_id,)).fetchone()
        if thread is None:
            return
        rows["t3_threads"].append(_checked(thread_row(thread), f"thread {thread_id}"))
        messages = {}
        for row in self._children("messages", thread_id, limit):
            payload = _payload(row["payload_json"], f"message {row['message_id']}")
            payload.pop("text", None)
            messages[row["message_id"]] = payload
            rows["t3_messages"].append(_checked(message_row(row, payload), f"message {row['message_id']}"))
        for row in self._children("runs", thread_id, limit):
            payload = _payload(row["payload_json"], f"run {row['run_id']}")
            message_id = payload.get("userMessageId")
            run = run_row(row, payload, messages.get(message_id) or self._message(message_id))
            rows["t3_runs"].append(_checked(run, f"run {row['run_id']}"))
        for table, source, make in (
            ("t3_items", "turn_items", item_row),
            ("t3_subagents", "subagents", subagent_row),
            ("t3_provider_threads", "provider_threads", provider_thread_row),
        ):
            where = f"{source} of thread {thread_id}"
            rows[table] += (_checked(make(row), where) for row in self._children(source, thread_id, limit))

    def _children(self, table: str, thread_id: str, limit: int) -> Iterator[sqlite3.Row]:
        return self.db.execute(f"{CHILD_QUERIES[table]} LIMIT ?", (thread_id, limit))

    def _message(self, message_id: str | None) -> dict | None:
        row = self.db.execute(MESSAGE_QUERY, (message_id,)).fetchone()
        return _payload(row["payload_json"], f"message {message_id}") if row else None

    def pull_requests(self) -> tuple[list[dict], set[str]]:
        """(links of all threads that are not deleted, ids of those threads)."""
        started = self._begin()
        try:
            with _reading("pull requests"):
                rows = [
                    _checked(pull_request_row(thread_id, link), f"pull request of thread {thread_id}")
                    for thread_id, links in self.db.execute(PULL_REQUEST_QUERY)
                    for link in json.loads(links)
                ]
            live = {row[0] for row in self.db.execute(f"SELECT thread_id FROM {P}threads WHERE deleted_at IS NULL")}
        finally:
            self._end(started)
        return rows, live


def clean_stored_text(db: sqlite3.Connection) -> None:
    """After a change of the rules in redact.py: apply them once to the commands and titles that are stored already, of
    every environment. T3 is not read again for this: it no longer has the threads that were deleted there."""
    row = db.execute("SELECT value FROM t3_state WHERE env = '' AND key = 'redaction_rules'").fetchone()
    if row and int(row[0]) >= RULES:
        return
    commands = []
    for env, item_id, text, form, programs in db.execute(
        "SELECT env, item_id, command, command_form, command_programs FROM t3_items"
        " WHERE command IS NOT NULL AND command_form != 'program'"
    ):
        cleaned = clean_stored(text, programs or "")
        if cleaned is None:
            commands.append(((programs or "?").split()[0], "program", env, item_id))
        elif cleaned != text:
            commands.append((cleaned, form, env, item_id))
    titles = [
        (cleaned, env, thread_id)
        for env, thread_id, title in db.execute("SELECT env, thread_id, title FROM t3_threads")
        if (cleaned := redact_tokens(title)) != title
    ]
    db.execute("PRAGMA secure_delete = ON")  # overwrite the old text in the file, not only the row
    with db:
        db.executemany("UPDATE t3_items SET command = ?, command_form = ? WHERE env = ? AND item_id = ?", commands)
        db.executemany("UPDATE t3_threads SET title = ? WHERE env = ? AND thread_id = ?", titles)
        db.execute("INSERT OR REPLACE INTO t3_state VALUES ('', 'redaction_rules', ?)", (str(RULES),))
    db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    log(f"t3: {len(commands)} stored commands and {len(titles)} titles cleaned again")


class Store:
    """This tool's own tables, for one environment."""

    def __init__(self, path: Path, env: str):
        self.env = env
        self.db = open_database(path)
        self.db.executescript(SCHEMA)
        # Added on 2026-12-17; the errors stored before that get their code once, see _collect.
        self.codes_missing = "failure_code" not in {row[1] for row in self.db.execute("PRAGMA table_info(t3_items)")}
        if self.codes_missing:
            self.db.execute("ALTER TABLE t3_items ADD COLUMN failure_code TEXT")
        clean_stored_text(self.db)
        self.written: Counter = Counter()
        self.origins: dict[str, dict] | None = None  # see project_key

    def close(self) -> None:
        self.db.close()

    def state(self, key: str) -> str | None:
        row = self.db.execute("SELECT value FROM t3_state WHERE env = ? AND key = ?", (self.env, key)).fetchone()
        return row[0] if row else None

    def set_state(self, **values: str | None) -> None:
        with self.db:
            self.upsert("t3_state", [{"key": key, "value": value} for key, value in values.items()])

    def upsert(self, table: str, rows: list[dict], update: tuple[str, ...] | None = None) -> None:
        """Insert the rows; on a known key overwrite the other columns, or only those in `update`."""
        if not rows:
            return
        columns = ["env", *rows[0]]
        keys = KEYS[table]
        changes = ", ".join(f"{c} = excluded.{c}" for c in (update or columns) if c not in keys)
        self.db.executemany(
            f"INSERT INTO {table} ({', '.join(columns)}) VALUES (:{', :'.join(columns)})"
            f" ON CONFLICT ({', '.join(keys)}) DO UPDATE SET {changes}",
            ({"env": self.env, **row} for row in rows),
        )
        self.written[table] += len(rows)

    def write_threads(self, rows: dict[str, list[dict]]) -> None:
        threads = rows["t3_threads"]
        with self.db:
            self.upsert("t3_threads", [row for row in threads if not row["deleted_at"]])
            # T3 renames a deleted thread to "Deleted thread": keep what we know, only mark it.
            deleted = [row for row in threads if row["deleted_at"]]
            self.upsert("t3_threads", deleted, update=("updated_at", "deleted_at"))
            for table, table_rows in rows.items():
                if table != "t3_threads":
                    self.upsert(table, table_rows)
            self._see_paths(
                (row["worktree_path"], row["project_id"], "worktree", row["created_at"], row["updated_at"])
                for row in threads
                if row["worktree_path"]
            )

    def write_projects(self, projects: list[dict], now: str) -> None:
        with self.db:
            for project in projects:
                found = project_key(project["workspace_root"], self.origins)
                key, source = found or (_folder(project["workspace_root"]), "folder")
                row = {**project, "project_key": key, "key_source": source}
                # A folder that is gone says nothing about its remote: keep the key it had.
                update = None if found else tuple(project)
                self.upsert("t3_projects", [row], update=update)
            self._see_paths(
                (p["workspace_root"], p["project_id"], "workspace", p["created_at"], p["deleted_at"] or now)
                for p in projects
            )

    def _see_paths(self, rows: Iterable[tuple]) -> None:
        self.db.executemany(
            "INSERT INTO t3_project_paths (env, path, project_id, kind, first_seen, last_seen)"
            " VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT (env, path, project_id) DO UPDATE SET"
            " first_seen = min(first_seen, excluded.first_seen), last_seen = max(last_seen, excluded.last_seen)",
            ((self.env, *row) for row in rows),
        )

    def write_pull_requests(self, rows: list[dict], live_threads: set[str]) -> None:
        names = ("thread_id", "host", "repository", "number")
        seen = {tuple(row[name] for name in names) for row in rows}
        known = self.db.execute(
            f"SELECT {', '.join(names)} FROM t3_pull_requests WHERE env = ? AND linked = 1", (self.env,)
        ).fetchall()
        with self.db:
            self.upsert("t3_pull_requests", rows)
            self.db.executemany(
                "UPDATE t3_pull_requests SET linked = 0"
                " WHERE env = ? AND thread_id = ? AND host = ? AND repository = ? AND number = ?",
                [(self.env, *key) for key in known if key not in seen and key[0] in live_threads],
            )

    def fill_failure_codes(self, source: Source) -> None:
        query = "SELECT item_id FROM t3_items WHERE env = ? AND type = 'error' AND failure_code IS NULL"
        found = source.failure_codes([row[0] for row in self.db.execute(query, (self.env,))])
        with self.db:
            self.db.executemany(
                "UPDATE t3_items SET failure_code = ? WHERE env = ? AND item_id = ?",
                [(code, self.env, item_id) for item_id, code in found.items()],
            )

    def active_threads(self) -> set[str]:
        """Threads that had an active run or subagent when they were last read. T3 can close those after a restart
        without touching the thread."""
        query = " UNION ".join(
            f"SELECT thread_id FROM {table} INDEXED BY {table}_active JOIN t3_threads USING (env, thread_id)"
            f" WHERE env = ? AND {IS_ACTIVE} AND deleted_at IS NULL"
            for table in ("t3_runs", "t3_subagents")
        )
        return {row[0] for row in self.db.execute(query, (self.env, self.env))}


def _minus(moment: str, delta: dt.timedelta) -> str:
    return iso(dt.datetime.fromisoformat(moment.replace("Z", "+00:00")) - delta)


def _collect(source: Source, store: Store, full: bool, reconcile_days: int | None, pull_requests: bool) -> None:
    now = iso(utc_now())
    source.check_schema()
    store.write_projects(source.projects(), now)

    if store.codes_missing:
        store.fill_failure_codes(source)
    watermark = store.state("watermark")
    if full or not watermark:
        since = ""
    else:
        since = _minus(watermark, OVERLAP)
        if reconcile_days:
            since = min(since, _minus(now, dt.timedelta(days=reconcile_days)))
    changed = source.changed_threads(since)
    again = store.active_threads().difference(thread_id for thread_id, _ in changed)
    thread_ids = [thread_id for thread_id, _ in changed] + sorted(again)
    for start in range(0, len(thread_ids), BATCH):
        store.write_threads(source.read_threads(thread_ids[start : start + BATCH]))
    if pull_requests:
        store.write_pull_requests(*source.pull_requests())

    # Only now: a run that stopped half-way starts from the old watermark again.
    newest = max((updated_at for _, updated_at in changed), default=watermark)
    store.set_state(watermark=newest and min(newest, now), last_success_at=iso(utc_now()), last_error=None)
    log(
        f"t3: {len(changed)} changed threads since {since or 'the beginning'}, {len(again)} more that were active;"
        f" longest read transaction {source.longest_read_s:.2f} s"
    )
    written = {table: count for table, count in store.written.items() if table != "t3_state"}
    log("t3: rows written: " + ", ".join(f"{table} {count}" for table, count in written.items()))


def collect_t3(
    env: str,
    data_dir: Path,
    db_path: Path,
    full: bool = False,
    reconcile_days: int | None = None,
    origins: dict[str, dict] | None = None,
    pull_requests: bool = True,
) -> int:
    """Run one collection. On any problem with T3's database, stop this source and keep what was stored. `origins`:
    the remotes of another environment's folders, see `project_key`. `pull_requests`: also read the pull-request links
    of all threads; they do not move a thread's watermark, so that reads every thread's payload."""
    if not db_path.is_file():
        log(f"t3: no database at {db_path}")
        return 1
    store = Store(data_dir / "stats.sqlite", env)
    store.origins = origins
    try:
        marker = db_path.with_name("environment-id")  # how other environments name this one
        if marker.is_file() and (environment_id := marker.read_text().strip()):
            store.set_state(environment_id=environment_id)
        source = Source(db_path)
        try:
            _collect(source, store, full, reconcile_days, pull_requests)
        finally:
            source.close()
    except SchemaMismatch as error:
        store.set_state(last_error=f"schema: {error}")
        log(f"t3: T3's database changed, stopped; earlier data is kept. {error}")
        return 1
    except sqlite3.Error as error:
        log(f"t3: database error, stopped; earlier data is kept. {error}")
        return 1
    finally:
        store.close()
    return 0
