"""Invented data: a home folder with a T3 Code database, transcripts, rollouts and limit readings of nobody.

The files have the same form as real ones and go through the same collector, so the demo also tests the whole tool. All
names, numbers and texts are made up here. The dates end now, and the same seed gives the same story."""

from __future__ import annotations

import datetime as dt
import json
import random
import sqlite3
from pathlib import Path

from .attribute import slug
from .collect import PRICES, T3_TESTED
from .pricing import Rates, price
from .tokens import Event

DAYS = 45
SEED = 11
P = "orchestration_v2_projection_"
# The tables, columns and indexes that t3db.py needs, named as in T3 Code. Other columns are left out.
T3_SCHEMA = f"""
CREATE TABLE effect_sql_migrations (migration_id INTEGER PRIMARY KEY NOT NULL,
    created_at DATETIME NOT NULL DEFAULT current_timestamp, name VARCHAR(255) NOT NULL);
CREATE TABLE projection_projects (project_id TEXT PRIMARY KEY, title TEXT NOT NULL, workspace_root TEXT NOT NULL,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL, deleted_at TEXT);
CREATE TABLE {P}threads (thread_id TEXT PRIMARY KEY, project_id TEXT NOT NULL, title TEXT NOT NULL,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL, archived_at TEXT, deleted_at TEXT, payload_json TEXT NOT NULL,
    provider_instance_id TEXT);
CREATE INDEX {P}threads_project_updated_idx ON {P}threads(project_id, updated_at);
CREATE TABLE {P}runs (run_id TEXT PRIMARY KEY, thread_id TEXT NOT NULL, ordinal INTEGER NOT NULL,
    provider_thread_id TEXT, status TEXT NOT NULL, requested_at TEXT NOT NULL, completed_at TEXT,
    payload_json TEXT NOT NULL, provider_instance_id TEXT);
CREATE UNIQUE INDEX {P}runs_thread_ordinal_idx ON {P}runs(thread_id, ordinal);
CREATE TABLE {P}messages (message_id TEXT PRIMARY KEY, thread_id TEXT NOT NULL, run_id TEXT, role TEXT NOT NULL,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL, payload_json TEXT NOT NULL);
CREATE INDEX {P}messages_thread_created_idx ON {P}messages(thread_id, created_at, message_id);
CREATE TABLE {P}turn_items (turn_item_id TEXT PRIMARY KEY, thread_id TEXT NOT NULL, run_id TEXT,
    ordinal INTEGER NOT NULL, type TEXT NOT NULL, status TEXT NOT NULL, payload_json TEXT NOT NULL);
CREATE INDEX {P}turn_items_thread_type_idx ON {P}turn_items(thread_id, type, status);
CREATE TABLE {P}subagents (subagent_id TEXT PRIMARY KEY, thread_id TEXT NOT NULL, run_id TEXT,
    provider_thread_id TEXT, child_thread_id TEXT, origin TEXT NOT NULL, status TEXT NOT NULL, started_at TEXT,
    completed_at TEXT, payload_json TEXT NOT NULL, driver TEXT, provider_instance_id TEXT);
CREATE INDEX {P}subagents_thread_idx ON {P}subagents(thread_id, started_at, subagent_id);
CREATE TABLE {P}provider_threads (provider_thread_id TEXT PRIMARY KEY, thread_id TEXT, first_run_ordinal INTEGER,
    last_run_ordinal INTEGER, updated_at TEXT NOT NULL, payload_json TEXT NOT NULL, driver TEXT,
    provider_instance_id TEXT);
CREATE INDEX {P}provider_threads_thread_idx ON {P}provider_threads(thread_id);
"""

# project -> how often it is worked on, and what the tasks are called
PROJECTS = {
    "harbor-map": (5, ("Tide chart on the mooring page", "Fix wrong berth after a rename", "Import depth soundings")),
    "seedling": (4, ("Watering schedule per bed", "Speed up the plant search", "Move photos to object storage")),
    "paper-lantern": (3, ("Offline mode for the reader", "Fix page order in long files", "Dark theme")),
    "tram-times": (2, ("Merge two stop lists", "Show delays next to departures")),
}
FOLLOW_UPS = ("", "", ": review round", ": loose ends", " (second try)")
UNITS = ("Data model", "Page and styles", "Tests", "Review", "Import script")
TERMINAL_PROJECT = "field-notes"  # used from a terminal only, so T3 Code does not know it
INSTANCES = {  # instance id -> driver, config folder, models with their weight, dollars per 5 hours and per week
    "claudeAgent": ("claudeAgent", ".claude", (("claude-opus-5-6", 4), ("claude-sonnet-5-6", 2)), 11.0, 95.0),
    "claudeAgent_work": ("claudeAgent", ".claude-work", (("claude-opus-5-6", 3), ("claude-haiku-5-5", 1)), 11.0, 95.0),
    "codex": ("codex", ".codex", (("gpt-6.3-astra", 1),), 14.0, 120.0),
}
WINDOW_IDS = {"claudeAgent": ("five_hour", "seven_day"), "codex": ("primary", "secondary")}
SYSTEM_TOKENS = 21_000  # instructions and tools at the start of every session

Moment = dt.datetime


def _iso(moment: Moment) -> str:
    return moment.isoformat(timespec="milliseconds").replace("+00:00", "Z")


class _Session:
    """One conversation with a provider: its file, its context and what the cache still holds."""

    def __init__(self, story: Story, instance: str, model: str, cwd: str, moment: Moment):
        self.story, self.instance, self.model, self.cwd = story, instance, model, cwd
        self.id = story.name("session")
        self.context, self.cached, self.last = 0, 0, None
        self.compact_at = story.rng.choice((110_000, 150_000, 260_000, 400_000))
        self.lines: list[dict] = []
        folder = story.home / INSTANCES[instance][1]
        if instance == "codex":
            self.file = folder / "sessions" / f"{moment:%Y/%m/%d}" / f"rollout-{self.id}.jsonl"
            self._codex("session_meta", moment, id=self.id, cwd=cwd)
            self._codex("turn_context", moment, model=model, cwd=cwd)
        else:
            self.file = folder / "projects" / slug(cwd) / f"{self.id}.jsonl"

    def _codex(self, kind: str, moment: Moment, **payload) -> None:
        self.lines.append({"type": kind, "timestamp": _iso(moment), "payload": payload})

    def request(self, moment: Moment, grown: int, output: int) -> None:
        """One model request that adds `grown` tokens to the context."""
        rng = self.story.rng
        if not self.context:
            grown += SYSTEM_TOKENS
        elif self.context > self.compact_at:
            self.context = self.cached = SYSTEM_TOKENS
            grown += 9_000  # the summary
        claude = self.instance != "codex"
        if self.last and moment - self.last > dt.timedelta(minutes=60 if claude else 30):
            self.cached = 0  # the cache is gone after a pause
        read, written = self.cached, self.context + grown - self.cached
        self.context += grown + output
        self.cached, self.last = read + written, moment
        fresh = rng.randint(4, 40)
        key = self.story.name("msg" if claude else "resp")
        if claude:
            usage = {
                "input_tokens": fresh,
                "cache_read_input_tokens": read,
                "cache_creation_input_tokens": written,
                "cache_creation": {"ephemeral_5m_input_tokens": 0, "ephemeral_1h_input_tokens": written},
                "output_tokens": output,
            }
            line = {
                "type": "assistant",
                "timestamp": _iso(moment),
                "sessionId": self.id,
                "requestId": key.replace("msg", "req"),
                "cwd": self.cwd,
                "message": {"id": key, "model": self.model, "usage": usage},
            }
            self.lines.append(line)
            tokens = (fresh, read, 0, written, output)
        else:
            total = fresh + read + written
            usage = {"input_tokens": total, "cached_input_tokens": read, "output_tokens": output}
            usage["reasoning_output_tokens"] = output // 3
            self._codex("token_usage_record", moment, response_id=key, model=self.model, usage=usage)
            tokens = (fresh + written, read, 0, 0, output)
        event = Event(key, "", self.id, "", "", None, "", self.model, "standard", *tokens, None, 1)
        cost, _ = price(event, "claude" if claude else "codex", self.story.rates)
        self.story.spent[self.instance].append((moment, cost, self))


class _Thread:
    """A T3 Code thread: a main one, or a subagent with `parent`."""

    def __init__(self, story: Story, project: str, title: str, instance: str, start: Moment, parent=None):
        self.story, self.project, self.title, self.instance = story, project, title, instance
        self.id, self.parent = story.name("thread"), parent
        self.root = parent.root if parent else self.id
        self.now = self.start = start
        self.runs = 0
        models, weights = zip(*INSTANCES[instance][2], strict=True)
        self.model = story.rng.choices(models, weights)[0]
        self.session = _Session(story, instance, self.model, str(story.home / "code" / project), start)

    def run(self, steps: int, trigger: str = "user", subagents: tuple[int, bool] | None = None, status="completed"):
        """A run with `steps` requests. `subagents`: how many it starts at the end, and whether all at once."""
        story, rng = self.story, self.story.rng
        requested = self.now
        self.now += dt.timedelta(seconds=rng.uniform(1, 9))
        run, started = story.name("run"), self.now
        self.runs += 1
        for _ in range(steps):
            if self.now >= story.now:
                break
            self._step(run)
        children = self._delegate(run, *subagents) if subagents else []
        if status != "completed":
            reason = "usage_limit" if rng.random() < 0.4 else "provider_error"
            self._item(run, "error", 1, status="failed", failure={"class": reason, "message": ""})
        running = self.now >= story.now
        self._store_run(
            run, requested, started, None if running else self.now, "running" if running else status, trigger
        )
        return children

    def _step(self, run: str) -> None:
        rng = self.story.rng
        self._item(run, "reasoning", rng.uniform(6, 55))
        output = int(rng.lognormvariate(6.6, 0.7))
        self.session.request(self.now, int(rng.lognormvariate(7.6, 0.8)), min(output, 9000))
        kind = rng.random()
        if kind < 0.30:
            self._item(
                run, "dynamic_tool", rng.uniform(1, 12), toolName=rng.choice(("Read", "Grep", "mcp__docs__search"))
            )
        elif kind < 0.52:
            added, removed = rng.randint(2, 60), rng.randint(0, 25)
            diff = f"--- a\n+++ b\n@@ -1,{removed} +1,{added} @@\n" + "-x\n" * removed + "+x\n" * added
            self._item(run, "file_change", rng.uniform(1, 4), fileName="src/part.ts", diffStr=diff)
        elif kind < 0.70:
            command = rng.choice(("npm test", "npm run lint", "uv run pytest -q", "npx playwright test"))
            self._item(run, "command_execution", rng.uniform(15, 260), input=command, output="ok")
        elif kind < 0.86:
            command = rng.choice(("git diff --stat", "npm run build", "rg -n 'import' src", "git push"))
            self._item(run, "command_execution", rng.uniform(1, 70), input=command, output="ok")
        elif kind < 0.89:
            command = "until grep -q done build.log; do sleep 10; done"
            self._item(run, "command_execution", rng.uniform(60, 420), input=command, output="")
        elif kind < 0.90 and not self.parent:
            self._item(run, "user_input_request", rng.uniform(60, 1500))
        else:
            self._item(run, "assistant_message", rng.uniform(5, 40))

    def _delegate(self, run: str, count: int, together: bool) -> list[_Thread]:
        story, rng = self.story, self.story.rng
        children, start = [], self.now
        for unit in rng.sample(UNITS, count):
            if start >= story.now:
                break
            instance = self.instance if rng.random() < 0.6 else rng.choice(list(INSTANCES))
            child = _Thread(story, self.project, f"{unit}: {self.title}", instance, start, self)
            child.run(rng.randint(8, 34), "delegate")
            child.close()
            story.subagent(self, run, child)
            children.append(child)
            if not together:
                start = child.now + dt.timedelta(seconds=rng.uniform(20, 90))
        return children

    def _item(self, run: str, kind: str, seconds: float, status: str = "completed", **payload) -> None:
        start = self.now
        self.now += dt.timedelta(seconds=seconds)
        done = self.now < self.story.now
        payload |= {
            "startedAt": _iso(start),
            "completedAt": _iso(self.now) if done else None,
            "nativeItemRef": {"driver": INSTANCES[self.instance][0]},
        }
        self.story.insert(
            f"{P}turn_items",
            payload,
            turn_item_id=self.story.name("item"),
            thread_id=self.id,
            run_id=run,
            ordinal=1,
            type=kind,
            status=status if done else "running",
        )

    def _store_run(self, run, requested, started, completed, status, trigger) -> None:
        story = self.story
        message = story.name("message")
        document = {"createdBy": "user", "creationSource": "web", "text": ""}
        if trigger == "delegate":
            message = f"message:delegated-task:{message}"
            document |= {"createdBy": "agent", "creationSource": "mcp"}
        elif trigger == "subagents done":
            document |= {"createdBy": "agent", "creationSource": "server", "delegatedCompletion": {"taskIds": []}}
        moment = {"created_at": _iso(requested), "updated_at": _iso(requested)}
        story.insert(f"{P}messages", document, message_id=message, thread_id=self.id, run_id=run, role="user", **moment)
        selection = {"instanceId": self.instance, "model": self.model, "options": [{"id": "effort", "value": "high"}]}
        story.insert(
            f"{P}runs",
            {"userMessageId": message, "modelSelection": selection, "startedAt": _iso(started)},
            run_id=run,
            thread_id=self.id,
            ordinal=self.runs,
            status=status,
            requested_at=_iso(requested),
            completed_at=completed and _iso(completed),
            provider_instance_id=self.instance,
        )

    def close(self) -> None:
        """Write the thread and its transcript."""
        story, now = self.story, _iso(min(self.now, self.story.now))
        lineage = {
            "parentThreadId": self.parent and self.parent.id,
            "relationshipToParent": "subagent" if self.parent else None,
            "rootThreadId": self.root,
        }
        by = {"createdBy": "agent", "creationSource": "mcp"} if self.parent else {}
        story.insert(
            f"{P}threads",
            {"createdBy": "user", "creationSource": "web", "worktreePath": None, "pullRequests": [], "lineage": lineage}
            | by,
            thread_id=self.id,
            project_id=self.project,
            title=self.title,
            created_at=_iso(self.start),
            updated_at=now,
            provider_instance_id=self.instance,
        )
        story.insert(
            f"{P}provider_threads",
            {"nativeThreadRef": {"nativeId": self.session.id}},
            provider_thread_id=story.name("provider-thread"),
            thread_id=self.id,
            first_run_ordinal=1,
            last_run_ordinal=self.runs,
            updated_at=now,
            driver=INSTANCES[self.instance][0],
            provider_instance_id=self.instance,
        )
        story.sessions.append(self.session)


class Story:
    def __init__(self, home: Path, now: Moment, seed: int = SEED):
        self.home, self.now, self.rng = home, now, random.Random(seed)
        self.rates = Rates(json.loads(PRICES.read_bytes())["document"], "")
        self.sessions: list[_Session] = []
        self.spent: dict[str, list[tuple[Moment, float, _Session]]] = {name: [] for name in INSTANCES}
        self.count = 0
        path = home / ".t3" / "userdata" / "statev2.sqlite"
        path.parent.mkdir(parents=True)
        self.t3 = sqlite3.connect(path)
        self.t3.executescript(T3_SCHEMA)
        self.t3.execute("INSERT INTO effect_sql_migrations (migration_id, name) VALUES (?, 'Demo')", (T3_TESTED,))

    def name(self, kind: str) -> str:
        self.count += 1
        return f"{kind}_{self.count:06}"

    def insert(self, table: str, payload: dict | None = None, **columns) -> None:
        if payload is not None:
            columns["payload_json"] = json.dumps(payload)
        marks = ", ".join("?" * len(columns))
        self.t3.execute(f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({marks})", (*columns.values(),))

    def subagent(self, parent: _Thread, run: str, child: _Thread) -> None:
        done = child.now < self.now
        self.insert(
            f"{P}subagents",
            {"model": child.model},
            subagent_id=self.name("subagent"),
            thread_id=parent.id,
            run_id=run,
            child_thread_id=child.id,
            origin="app_owned",
            status="completed" if done else "running",
            started_at=_iso(child.start),
            completed_at=_iso(child.now) if done else None,
            driver=INSTANCES[child.instance][0],
            provider_instance_id=child.instance,
        )

    def tell(self) -> None:
        start = self.now - dt.timedelta(days=DAYS)
        for project in PROJECTS:
            root = str(self.home / "code" / project)
            moment = {"created_at": _iso(start), "updated_at": _iso(start)}
            self.insert("projection_projects", project_id=project, title=project, workspace_root=root, **moment)
        today = self.now.astimezone().date()
        for back in range(DAYS - 1, -1, -1):
            day = today - dt.timedelta(days=back)
            midnight = dt.datetime.combine(day, dt.time()).astimezone(dt.timezone.utc)
            for _ in range(self.rng.randint(0, 2) if day.weekday() >= 5 else self.rng.randint(2, 5)):
                self._task(midnight + dt.timedelta(hours=self.rng.uniform(8.5, 20)))
            if self.rng.random() < 0.4:
                self._terminal(midnight + dt.timedelta(hours=self.rng.uniform(9, 22)))
        # So that today is not empty, whatever the hour. Only in the first minutes of a day there is little to show.
        today_starts = dt.datetime.combine(today, dt.time()).astimezone(dt.timezone.utc)
        start = max(self.now - dt.timedelta(minutes=95), today_starts)
        self._task(start, "harbor-map", "Tide chart on the mooring page: loose ends")
        self.t3.commit()
        self.t3.close()
        self._limits()
        for session in self.sessions:
            session.file.parent.mkdir(parents=True, exist_ok=True)
            text = "".join(json.dumps(line) + "\n" for line in session.lines)
            session.file.write_text(text, encoding="utf-8", newline="\n")

    def _task(self, start: Moment, project: str | None = None, title: str | None = None) -> None:
        rng = self.rng
        if start >= self.now:
            return
        project = project or rng.choices(list(PROJECTS), [weight for weight, _ in PROJECTS.values()])[0]
        title = title or rng.choice(PROJECTS[project][1]) + rng.choice(FOLLOW_UPS)
        thread = _Thread(self, project, title, rng.choices(list(INSTANCES), (5, 3, 2))[0], start)
        large = rng.random() < 0.3
        for number in range(rng.randint(2, 5) if large else rng.randint(1, 3)):
            if number:
                thread.now += dt.timedelta(minutes=rng.choice((2, 4, 9, 25, 80, 150)) * rng.uniform(0.6, 1.4))
            if thread.now >= self.now:
                break
            wave = (rng.randint(2, 4), rng.random() < 0.45) if large and rng.random() < 0.6 else None
            status = rng.choices(("completed", "failed", "interrupted"), (93, 4, 3))[0] if not wave else "completed"
            children = thread.run(rng.randint(4, 26), subagents=wave, status=status)
            if children and (done := max(child.now for child in children)) < self.now:
                thread.now = max(thread.now, done)
                thread.run(rng.randint(3, 12), "subagents done")
        thread.close()

    def _terminal(self, moment: Moment) -> None:
        """A Claude Code session outside T3 Code: only a transcript."""
        if moment >= self.now:
            return
        session = _Session(self, "claudeAgent", "claude-sonnet-5-6", str(self.home / "code" / TERMINAL_PROJECT), moment)
        for _ in range(self.rng.randint(6, 30)):
            moment += dt.timedelta(seconds=self.rng.uniform(15, 120))
            if moment >= self.now:
                break
            session.request(moment, int(self.rng.lognormvariate(7.4, 0.7)), int(self.rng.lognormvariate(6.4, 0.6)))
        if session.lines:
            self.sessions.append(session)

    def _limits(self) -> None:
        """Readings that follow what was spent: T3 Code's cache files, and the numbers in Codex' own rollouts. Real
        cache files hold one reading each; the demo writes one file per moment to have a history."""
        caches = self.home / ".t3" / "caches"
        caches.mkdir(parents=True)
        for instance, (driver, _, _, per_session, per_week) in INSTANCES.items():
            budgets = ((dt.timedelta(hours=5), per_session), (dt.timedelta(days=7), per_week))
            ends: list[Moment | None] = [None, None]
            used, last = [0.0, 0.0], None
            for moment, cost, session in sorted(self.spent[instance], key=lambda item: item[0]):
                for index, (length, budget) in enumerate(budgets):
                    if ends[index] is None or moment >= ends[index]:
                        ends[index], used[index] = moment.replace(second=0, microsecond=0) + length, 0.0
                    used[index] = min(used[index] + 100 * cost / budget, 100.0)
                if last and moment - last < dt.timedelta(minutes=5):
                    continue
                last = moment
                windows = list(zip(WINDOW_IDS[driver], used, ends, strict=True))
                if driver == "codex":
                    limits = {
                        name: {"used_percent": round(share, 1), "resets_at": int(end.timestamp())}
                        for name, share, end in windows
                    }
                    session._codex("event_msg", moment, type="token_count", rate_limits=limits)
                    continue
                readings = [
                    {"id": name, "usedPercent": int(share), "resetsAt": _iso(end)} for name, share, end in windows
                ]
                document = {"instanceId": instance, "usageLimits": {"checkedAt": _iso(moment), "windows": readings}}
                (caches / f"{self.name(instance)}.json").write_text(json.dumps(document), encoding="utf-8")


def build(home: Path, now: Moment | None = None, seed: int = SEED) -> None:
    """Fill an empty folder that stands in for a home folder."""
    now = now or dt.datetime.now(dt.timezone.utc)
    Story(home, now.astimezone(dt.timezone.utc), seed).tell()
