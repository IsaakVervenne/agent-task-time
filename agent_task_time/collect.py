"""One collection: read every source into stats.sqlite, then work out time, projects and accounts.

A source that fails does not stop the others. What was stored before stays, and the page says what failed."""

from __future__ import annotations

import datetime as dt
import json
import sqlite3
import sys
import time
from collections import Counter
from pathlib import Path
from subprocess import SubprocessError

from . import power, settings, tokens_claude, tokens_codex
from .attribute import TOKENS, attribute
from .common import ENV, iso, log, single_instance, utc_now
from .folders import add_folders
from .limits import open_database, read_source, store
from .pricing import NAME as RATES_NAME
from .pricing import Rates, load_rates, price_events
from .settings import Settings
from .t3db import SCHEMA as T3_SCHEMA
from .t3db import clean_stored_text, collect_t3
from .timemodel import compute_time
from .tokens import SCHEMA as TOKEN_SCHEMA
from .tokens import Ledger, unread

# The highest migration number of a T3 Code database that this version was tested with, and when.
T3_TESTED = 187
T3_TESTED_ON = "2026-12-26"
PRICES = Path(__file__).with_name("prices.json")
QUICK = dt.timedelta(days=3)  # a repeated run gives only the requests since then a project again

SCHEMA = """
CREATE TABLE IF NOT EXISTS app_state (key TEXT PRIMARY KEY, value TEXT NOT NULL) WITHOUT ROWID;
-- attribute.py also knows the conversations of an agent that this version does not read; the table stays empty.
CREATE TABLE IF NOT EXISTS agy_conversations (
    env TEXT NOT NULL, conversation TEXT NOT NULL, started_at TEXT NOT NULL, first_request TEXT, last_request TEXT,
    PRIMARY KEY (env, conversation)
) WITHOUT ROWID;
"""


def database(data_dir: Path) -> Path:
    return data_dir / "stats.sqlite"


def prepare(data_dir: Path) -> None:
    """Make the data folder and the database, both only for this user."""
    data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    connection = open_database(database(data_dir))
    try:
        connection.execute("PRAGMA journal_mode = WAL")  # the page can read while a collection writes
        for schema in (T3_SCHEMA, TOKEN_SCHEMA, SCHEMA):
            connection.executescript(schema)
    finally:
        connection.close()


def read_status(connection: sqlite3.Connection) -> dict:
    row = connection.execute("SELECT value FROM app_state WHERE key = 'status'").fetchone()
    return json.loads(row[0]) if row else {}


def record_failure(data_dir: Path, error: Exception) -> None:
    """Keep the reason that a collection stopped, for the page. The next one that succeeds removes it."""
    reason = {"at": iso(utc_now()), "error": f"{type(error).__name__}: {error}"[:300]}
    try:
        connection = sqlite3.connect(database(data_dir), timeout=10)
        try:
            with connection:
                connection.execute("INSERT OR REPLACE INTO app_state VALUES ('failure', ?)", (json.dumps(reason),))
        finally:
            connection.close()
    except sqlite3.Error as second:
        log(f"the failure could not be kept: {second}")


def read_failure(connection: sqlite3.Connection) -> dict | None:
    row = connection.execute("SELECT value FROM app_state WHERE key = 'failure'").fetchone()
    return json.loads(row[0]) if row else None


def t3_migration(path: Path) -> int | None:
    """The number of T3 Code's newest database migration, None when it cannot be told."""
    try:
        connection = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=10)
        try:
            return connection.execute("SELECT max(migration_id) FROM effect_sql_migrations").fetchone()[0]
        finally:
            connection.close()
    except sqlite3.Error:
        return None


def read_t3(options: Settings) -> dict:
    path = options.t3_database
    if not path.is_file():
        return {"state": "missing"}
    migration = t3_migration(path)
    found = {"migration": migration, "newer": migration is not None and migration > T3_TESTED}
    code = collect_t3(ENV, options.data_dir, path)
    connection = open_database(database(options.data_dir))
    try:
        known = dict(connection.execute("SELECT key, value FROM t3_state WHERE env = ?", (ENV,)).fetchall())
    finally:
        connection.close()
    found["last_success_at"] = known.get("last_success_at")
    if not code:
        return found | {"state": "ok"}
    if error := known.get("last_error"):
        return found | {"state": "unknown_format", "detail": error}
    return found | {"state": "failed", "detail": "The database could not be read. Is it locked or damaged?"}


def read_limits(connection: sqlite3.Connection, options: Settings, run_at: str) -> None:
    """The last usage-limit readings that T3 Code cached. Reading them more often than T3 Code asks adds nothing."""
    counts: Counter = Counter()
    rows = list(read_source(options.t3_dir / "caches", counts))
    store(connection, ENV, "t3-cache", rows, run_at)


def codex_instance(folder: Path) -> str:
    """The instance id that T3 Code gives the default folder; for another one its own name."""
    return "codex" if folder.name == ".codex" else folder.name.lstrip(".") or "codex"


def load_prices(options: Settings) -> tuple[Rates | None, dict]:
    """T3 Code's copy of LiteLLM's table when it is newer than the excerpt in this package."""
    bundled = json.loads(PRICES.read_bytes())
    path = options.t3_dir / "userdata" / RATES_NAME
    try:
        fetched = dt.datetime.fromtimestamp(json.loads(path.read_bytes())["fetchedAtMs"] / 1000, dt.timezone.utc)
    except (OSError, ValueError, KeyError, TypeError, OverflowError):
        fetched = None
    if fetched and fetched.date().isoformat() >= bundled["date"] and (rates := load_rates(path)):
        return rates, {"from": "T3 Code's copy", "date": fetched.date().isoformat()}
    return load_rates(PRICES), {"from": "this package", "date": bundled["date"]}


def _finish(ledger: Ledger, run_at: str) -> dict:
    conserved = ledger.finish(run_at)
    counts = ledger.counts
    files = counts["files_read"] + counts["files_unchanged"]
    state = "ok" if conserved and not counts["files_failed"] else "failed"
    detail = "" if state == "ok" else f"{counts['files_failed']} files could not be read" if conserved else "miscounted"
    return {"state": state if files or state != "ok" else "missing", "files": files, "detail": detail}


def read_tokens(connection: sqlite3.Connection, options: Settings, run_at: str) -> dict[str, dict]:
    roots = [folder / "projects" for folder in options.claude_dirs]
    found = {"claude": _finish(tokens_claude.read_claude(connection, ENV, roots), run_at)}
    found["codex"] = {"state": "missing", "files": 0, "detail": ""}
    codex = {codex_instance(f): [f / "sessions", f / "archived_sessions"] for f in options.codex_dirs}
    if "codex" in codex:  # the requests that T3 Code makes itself, such as thread titles
        codex["codex"].append(options.t3_dir / "userdata" / "usage" / "codex-samples")
    for number, (instance, folders) in enumerate(codex.items()):
        moment = iso(utc_now() + dt.timedelta(milliseconds=number))  # token_runs has one row per source and moment
        result = _finish(tokens_codex.read_codex(connection, ENV, folders, run_at, instance), moment)
        files = found["codex"]["files"] + result["files"]
        if result["state"] != "missing" and found["codex"]["state"] != "failed":
            found["codex"] = result
        found["codex"]["files"] = files
    for name, result in found.items():
        result["unread"] = unread(connection, ENV, name)
    return found


def read_standby(connection: sqlite3.Connection) -> None:
    """Windows keeps a log of standby; there the time model leaves it out."""
    try:
        power.store_standby(connection, ENV, power.read_events())
    except (OSError, ValueError, KeyError, TypeError, AttributeError, SyntaxError, SubprocessError) as error:
        log(f"standby not read: {error!r}")


def check(connection: sqlite3.Connection) -> bool:
    """Every token that was read must have exactly one place on the page."""
    query = f"SELECT count(*), coalesce(sum({TOKENS}), 0) FROM token_events"
    everything = connection.execute(f"{query} WHERE env = ?", (ENV,)).fetchone()
    placed = connection.execute(
        f"{query} JOIN token_attribution a USING (env, provider, event_key) WHERE env = ?", (ENV,)
    ).fetchone()
    return everything == placed


def collect(options: Settings, full: bool = True) -> dict:
    """Run one collection and return its status. `full` works everything out again; a repeated run in the same process
    only looks at what is new. Raises LockedError when another process is collecting."""
    started = time.monotonic()
    settings.use(options)
    prepare(options.data_dir)
    with single_instance(options.data_dir):
        run_at = iso(utc_now())
        status: dict = {"t3": read_t3(options)}
        connection = open_database(database(options.data_dir))
        try:
            clean_stored_text(connection)  # read_t3 does it too, but not when T3 Code is gone
            read_limits(connection, options, run_at)
            if sys.platform == "win32" and options.home == Path.home():
                read_standby(connection)
            compute_time(connection, ENV)
            status |= read_tokens(connection, options, run_at)
            rates, status["prices"] = load_prices(options)
            price_events(connection, ENV, rates)
            add_folders(connection, options.home, again=full)
            attribute(connection, ENV, "" if full else iso(utc_now() - QUICK))
            status["conserved"] = check(connection)
            status |= {"collected_at": iso(utc_now()), "seconds": round(time.monotonic() - started, 1)}
            with connection:
                connection.execute("INSERT OR REPLACE INTO app_state VALUES ('status', ?)", (json.dumps(status),))
                connection.execute("DELETE FROM app_state WHERE key = 'failure'")
        finally:
            connection.close()
    return status
