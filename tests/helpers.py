"""A home folder for one test, and a small T3 Code database to put in it. Everything is invented."""

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from agent_usage_stats import settings
from agent_usage_stats.collect import collect, database
from agent_usage_stats.demo import T3_SCHEMA, P

ROOT = Path(__file__).resolve().parent.parent


def at(minute: float, hour: int = 10) -> str:
    """A moment on 1 January 2025, in UTC."""
    return f"2025-01-01T{hour + int(minute // 60):02}:{int(minute % 60):02}:{round(minute % 1 * 60):02}.000Z"


def claude_line(key, session="s1", moment=None, cwd="/work/app", model="claude-opus-5-6", **usage):
    usage = {"input_tokens": 10, "output_tokens": 100, **usage}
    message = {"id": f"msg_{key}", "model": model, "usage": usage, "content": "PROMPT TEXT"}
    line = {"type": "assistant", "timestamp": moment or at(0), "sessionId": session, "requestId": f"req_{key}"}
    return line | {"cwd": cwd, "message": message}


class HomeTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve() / "home"
        self.data = Path(temp.name).resolve() / "data"
        self.home.mkdir()

    def write(self, path, lines):
        path = self.home / path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(json.dumps(line) + "\n" for line in lines), encoding="utf-8")
        return path

    def collect(self, full=True):
        self.options = settings.load(self.data, self.home)
        return collect(self.options, full)

    def query(self, sql, *values):
        connection = sqlite3.connect(database(self.data))
        try:
            return connection.execute(sql, values).fetchall()
        finally:
            connection.close()


class T3Home(HomeTest):
    """With a T3 Code database: `thread`, `message`, `run_` and `item` add rows."""

    def setUp(self):
        super().setUp()
        self.folder = self.home / "code" / "Example_App"
        self.folder.mkdir(parents=True)
        path = self.home / ".t3" / "userdata" / "statev2.sqlite"
        path.parent.mkdir(parents=True)
        self.t3 = sqlite3.connect(path, isolation_level=None)
        self.addCleanup(self.t3.close)
        self.t3.executescript(T3_SCHEMA)
        self.migrate(1)
        moment = {"created_at": at(0), "updated_at": at(0)}
        self.insert("projection_projects", project_id="p1", title="Example", workspace_root=str(self.folder), **moment)

    def migrate(self, number):
        self.t3.execute("INSERT INTO effect_sql_migrations (migration_id, name) VALUES (?, 'x')", (number,))

    def insert(self, table, payload=None, **columns):
        if payload is not None:
            columns["payload_json"] = json.dumps(payload)
        marks = ", ".join("?" * len(columns))
        self.t3.execute(f"INSERT OR REPLACE INTO {table} ({', '.join(columns)}) VALUES ({marks})", (*columns.values(),))

    def thread(self, name, updated_at=None, deleted_at=None, title="A title", instance="claudeAgent", **payload):
        lineage = {"parentThreadId": None, "relationshipToParent": None, "rootThreadId": name}
        base = {"createdBy": "user", "creationSource": "web", "worktreePath": None, "pullRequests": []}
        self.insert(
            f"{P}threads",
            {**base, "lineage": lineage, **payload},
            thread_id=name,
            project_id="p1",
            title=title,
            created_at=at(0),
            updated_at=updated_at or at(0),
            deleted_at=deleted_at,
            provider_instance_id=instance,
        )

    def message(self, name, thread, run, by="user", source="web", **payload):
        self.insert(
            f"{P}messages",
            {"createdBy": by, "creationSource": source, "text": "PROMPT TEXT", **payload},
            message_id=name,
            thread_id=thread,
            run_id=run,
            role="user",
            created_at=at(0),
            updated_at=at(0),
        )

    def run_(self, name, thread, ordinal, start, end, status="completed", instance="claudeAgent"):
        self.message(f"m-{name}", thread, name)
        selection = {"instanceId": instance, "model": "claude-opus-5-6", "options": []}
        self.insert(
            f"{P}runs",
            {"userMessageId": f"m-{name}", "modelSelection": selection, "startedAt": at(start)},
            run_id=name,
            thread_id=thread,
            ordinal=ordinal,
            status=status,
            requested_at=at(start),
            completed_at=None if end is None else at(end),
            provider_instance_id=instance,
        )

    def item(self, name, thread, run, kind, start, end, status="completed", driver="claudeAgent", **payload):
        times = {"startedAt": at(start), "completedAt": at(end), "nativeItemRef": {"driver": driver}}
        self.insert(
            f"{P}turn_items",
            {**times, **payload},
            turn_item_id=name,
            thread_id=thread,
            run_id=run,
            ordinal=1,
            type=kind,
            status=status,
        )

    def session(self, thread, native, instance="claudeAgent"):
        self.insert(
            f"{P}provider_threads",
            {"nativeThreadRef": {"nativeId": native}},
            provider_thread_id=f"pt-{thread}",
            thread_id=thread,
            updated_at=at(0),
            driver=instance.partition("_")[0],
            provider_instance_id=instance,
        )

    def simple_thread(self, name, updated_at=None, **payload):
        self.thread(name, updated_at, **payload)
        self.run_(f"r-{name}", name, 1, 0, 5)
