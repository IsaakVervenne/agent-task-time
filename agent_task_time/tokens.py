"""The shared token table, and incremental reading of append-only JSONL files.

One row in `token_events` is one model request. Every reader feeds its rows through a `Ledger`, which merges copies of
the same request and counts them, so that per source

    tokens read = tokens added to the table + tokens dropped as copies

`Ledger.check` compares the two sides with a sum taken from the table itself.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import re
import sqlite3
from collections import Counter
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import NamedTuple

from .common import iso, log

# input       fresh input only; cache reads and writes are never part of it
# output      includes reasoning
# reasoning   NULL when the source does not tell (it is not 0 then)
# cost        API-equivalent USD; NULL means unpriced, never free
# meta_rank   how well the source knows time, model and session; a better copy replaces them
SCHEMA = """
CREATE TABLE IF NOT EXISTS token_events (
    env            TEXT NOT NULL,
    provider       TEXT NOT NULL,
    event_key      TEXT NOT NULL,
    source         TEXT NOT NULL,
    session        TEXT NOT NULL,
    file           TEXT NOT NULL,
    config_dir     TEXT NOT NULL,
    cwd            TEXT,
    ts             TEXT NOT NULL,
    model          TEXT,
    speed          TEXT NOT NULL,
    input          INTEGER NOT NULL,
    cache_read     INTEGER NOT NULL,
    cache_write_5m INTEGER NOT NULL,
    cache_write_1h INTEGER NOT NULL,
    output         INTEGER NOT NULL,
    reasoning      INTEGER,
    meta_rank      INTEGER NOT NULL,
    cost           REAL,
    rate_key       TEXT,
    rates_mtime    TEXT,
    UNIQUE (env, provider, event_key)
);
-- With the config folder, so the folder of each session (attribute.py) comes from the index, not from the whole table.
DROP INDEX IF EXISTS token_events_session;
CREATE INDEX IF NOT EXISTS token_events_session_dir ON token_events (env, provider, session, config_dir);
CREATE INDEX IF NOT EXISTS token_events_no_cost ON token_events (env) WHERE cost IS NULL;

-- Only requests seen under more than one session (a thread and its fork): all of those sessions.
CREATE TABLE IF NOT EXISTS token_event_sessions (
    env       TEXT NOT NULL,
    provider  TEXT NOT NULL,
    event_key TEXT NOT NULL,
    session   TEXT NOT NULL,
    PRIMARY KEY (env, provider, event_key, session)
) WITHOUT ROWID;

-- What was already read. `read_offset` is the end of the last complete line, `guard` a hash of the bytes before it.
CREATE TABLE IF NOT EXISTS token_files (
    env          TEXT NOT NULL,
    path         TEXT NOT NULL,
    fingerprint  TEXT NOT NULL,
    file_id      TEXT,
    read_offset  INTEGER,
    guard        TEXT,
    parser_state TEXT,
    PRIMARY KEY (env, path)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS token_runs (
    env             TEXT NOT NULL,
    run_at          TEXT NOT NULL,
    provider        TEXT NOT NULL,
    source          TEXT NOT NULL,
    files_read      INTEGER NOT NULL,
    files_unchanged INTEGER NOT NULL,
    files_failed    INTEGER NOT NULL,
    rows_read       INTEGER NOT NULL,
    rows_new        INTEGER NOT NULL,
    rows_duplicate  INTEGER NOT NULL,
    rows_malformed  INTEGER NOT NULL,
    tokens_read     INTEGER NOT NULL,
    tokens_added    INTEGER NOT NULL,
    tokens_dropped  INTEGER NOT NULL,
    conserved       INTEGER NOT NULL,
    PRIMARY KEY (env, run_at, provider, source)
);
"""

GUARD_BYTES = 4096  # transcript lines often end alike, so a few bytes would not tell them apart
# The folder that holds projects/ or sessions/, preferably a dot folder: a home may itself lie below a "projects" folder.
CONFIG_DIR = re.compile(r"(?:(.*?[\\/]\.[^\\/]+)|(.*?))[\\/](?:projects|sessions|archived_sessions)[\\/]")


class Event(NamedTuple):
    """One request as a source reports it. The fields are columns of `token_events`, in this order."""

    event_key: str
    source: str
    session: str
    file: str
    config_dir: str
    cwd: str | None
    ts: str
    model: str | None
    speed: str
    input: int
    cache_read: int
    cache_write_5m: int
    cache_write_1h: int
    output: int
    reasoning: int | None
    meta_rank: int

    @property
    def tokens(self) -> int:
        return self.input + self.cache_read + self.cache_write_5m + self.cache_write_1h + self.output


COLUMNS = ", ".join(Event._fields)
_INSERT = f"INSERT INTO token_events ({COLUMNS}, env, provider) VALUES ({', '.join('?' * (len(Event._fields) + 2))})"
# A changed row loses its price; the pricing pass at the end of the run sets it again.
_UPDATE = (
    f"UPDATE token_events SET {', '.join(f'{name} = ?' for name in Event._fields)},"
    " cost = NULL, rate_key = NULL, rates_mtime = NULL WHERE env = ? AND provider = ? AND event_key = ?"
)
_SELECT = f"SELECT {COLUMNS} FROM token_events WHERE env = ? AND provider = ? AND event_key = ?"
_TOTALS = (
    "SELECT count(*), coalesce(sum(input + cache_read + cache_write_5m + cache_write_1h + output), 0)"
    " FROM token_events WHERE env = ? AND provider = ?"
)


def config_dir(path: str) -> str:
    """The Claude or Codex config folder of a file. It does not tell the account: two can share one."""
    found = CONFIG_DIR.match(path)
    return (found[1] or found[2]) if found else ""


def count(value: object) -> int:
    """A token count from JSON; anything that is not a positive number is 0."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 < value < 1e15:
        return 0
    return int(value)


def text(value: object) -> str | None:
    """A text from JSON that can be stored, None when it is absent or empty. Raises ValueError on anything else."""
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise ValueError(f"{type(value).__name__} in place of a text")  # noqa: TRY004 - readers count a ValueError as malformed
    value.encode()  # half a surrogate pair cannot be stored; UnicodeEncodeError is a ValueError
    return value


def has_counts(usage: dict) -> bool:
    """Whether a usage has the two counts that every request has, also as 0. Under another name they would read as 0."""
    found = [usage.get(name) for name in ("input_tokens", "output_tokens")]
    return all(isinstance(value, (int, float)) and not isinstance(value, bool) for value in found)


def ms_to_iso(milliseconds: float) -> str:
    return iso(dt.datetime.fromtimestamp(milliseconds / 1000, dt.timezone.utc))


def text_to_iso(value: object) -> str:
    """Normalise an ISO timestamp, so that timestamps compare as text. Raises ValueError on anything else."""
    moment = dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))  # Python 3.10 does not know "Z"
    if moment.tzinfo is None:
        raise ValueError("timestamp without a time zone")
    try:
        return iso(moment)
    except OverflowError as error:  # the year 1 or 9999, moved to UTC
        raise ValueError("timestamp out of range") from error


def miss(state: dict, provider: str, moment: str) -> None:
    """Count a request that did not give its tokens, per hour. The count stays with what is kept of its file, because
    the next run does not see the line again."""
    hours = state.setdefault("unread", {}).setdefault(provider, {})
    hours[moment[:13]] = hours.get(moment[:13], 0) + 1


def unread(connection: sqlite3.Connection, env: str, provider: str) -> dict[str, int]:
    """Hour, such as `2030-01-01T10` in UTC -> lines of that hour with a request whose tokens are missing or too low."""
    found: Counter = Counter()
    query = "SELECT parser_state FROM token_files WHERE env = ? AND parser_state LIKE '%\"unread\"%'"
    for (state,) in connection.execute(query, (env,)):
        found.update(json.loads(state).get("unread", {}).get(provider, {}))
    return dict(sorted(found.items()))


def merge(first: Event, second: Event) -> Event:
    """Two copies of one request: the maximum per token field, the rest from the better copy (a tie keeps the first)."""
    best, other = (second, first) if second.meta_rank > first.meta_rank else (first, second)
    known = [copy.reasoning for copy in (first, second) if copy.reasoning is not None]
    return best._replace(
        cwd=best.cwd or other.cwd,
        model=best.model or other.model,
        input=max(first.input, second.input),
        cache_read=max(first.cache_read, second.cache_read),
        cache_write_5m=max(first.cache_write_5m, second.cache_write_5m),
        cache_write_1h=max(first.cache_write_1h, second.cache_write_1h),
        output=max(first.output, second.output),
        reasoning=max(known) if known else None,
    )


class Ledger:
    """Writes the events of one source and keeps its conservation counters."""

    def __init__(self, connection: sqlite3.Connection, env: str, provider: str, source: str):
        self.connection, self.env, self.provider, self.source = connection, env, provider, source
        self.counts: Counter = Counter()
        self.before = self._totals()

    def _totals(self) -> tuple[int, int]:
        return self.connection.execute(_TOTALS, (self.env, self.provider)).fetchone()

    def drop(self, rows: int, tokens: int) -> None:
        """Count copies that a reader removed itself."""
        self.counts.update(rows_read=rows, rows_duplicate=rows, tokens_read=tokens, tokens_dropped=tokens)

    def add_sessions(self, event_key: str, sessions: Iterable[str]) -> None:
        self.connection.executemany(
            "INSERT OR IGNORE INTO token_event_sessions VALUES (?, ?, ?, ?)",
            [(self.env, self.provider, event_key, session) for session in sessions],
        )

    def _merge(self, first: Event, second: Event) -> Event:
        merged = merge(first, second)
        self.counts["rows_duplicate"] += 1
        self.counts["tokens_dropped"] += first.tokens + second.tokens - merged.tokens
        if first.session != second.session:
            self.add_sessions(first.event_key, (first.session, second.session))
        return merged

    def add(self, events: Iterable[Event]) -> None:
        """Merge events into the table. The caller owns the transaction."""
        batch: dict[str, Event] = {}
        for event in events:
            self.counts["rows_read"] += 1
            self.counts["tokens_read"] += event.tokens
            seen = batch.get(event.event_key)
            batch[event.event_key] = event if seen is None else self._merge(seen, event)
        for key, event in batch.items():
            where = (self.env, self.provider, key)
            row = self.connection.execute(_SELECT, where).fetchone()
            if row is None:
                self.connection.execute(_INSERT, (*event, self.env, self.provider))
                self.counts["rows_new"] += 1
                continue
            stored = Event(*row)
            merged = self._merge(stored, event)
            if merged != stored:
                self.connection.execute(_UPDATE, (*merged, *where))

    def finish(self, run_at: str) -> bool:
        """Compare the counters with the table, store and log them. False when tokens were lost or invented."""
        c = self.counts
        rows, tokens = (after - before for after, before in zip(self._totals(), self.before, strict=True))
        conserved = (
            c["rows_read"] == c["rows_new"] + c["rows_duplicate"]
            and rows == c["rows_new"]
            and tokens == c["tokens_read"] - c["tokens_dropped"]
        )
        names = ("files_read", "files_unchanged", "files_failed", "rows_read", "rows_new", "rows_duplicate")
        values = [c[name] for name in (*names, "rows_malformed", "tokens_read")]
        with self.connection:
            self.connection.execute(
                f"INSERT INTO token_runs VALUES ({', '.join('?' * 15)})",
                (self.env, run_at, self.provider, self.source, *values, tokens, c["tokens_dropped"], conserved),
            )
        log(
            f"{self.source} ({self.provider}): {c['files_read']} files read, {c['files_unchanged']} unchanged, {c['files_failed']} failed;"
            f" {c['rows_read']} rows = {c['rows_new']} new + {c['rows_duplicate']} duplicates,"
            f" {c['rows_malformed']} malformed; {c['tokens_read']} tokens = {tokens} added +"
            f" {c['tokens_dropped']} dropped"
        )
        if not conserved:
            log(f"{self.source} ({self.provider}): NOT CONSERVED: the table grew by {rows} rows and {tokens} tokens")
        return conserved


def fingerprint(*paths: Path) -> str:
    stats = [(path.name, os.stat(path)) for path in paths]
    return json.dumps([[name, stat.st_size, stat.st_mtime_ns] for name, stat in stats])


def is_unchanged(connection: sqlite3.Connection, env: str, path: Path, current: str) -> bool:
    row = connection.execute("SELECT fingerprint FROM token_files WHERE env = ? AND path = ?", (env, str(path)))
    return row.fetchone() == (current,)


def mark_read(connection: sqlite3.Connection, env: str, path: Path, current: str) -> None:
    """Remember a file that is always read whole."""
    connection.execute(
        "INSERT OR REPLACE INTO token_files (env, path, fingerprint) VALUES (?, ?, ?)", (env, str(path), current)
    )


class JsonLines:
    """The lines added to one JSONL file since the last run, as parsed objects.

    An unfinished last line is not stored, because it holds conversation text: the offset stays in front of it and the
    next run reads it again. `last_line()` gives it when it happens to be complete JSON without a newline.

    Only lines with one of the `markers` are parsed. The first marker is that of a line with token counts.
    """

    def __init__(self, connection: sqlite3.Connection, env: str, path: Path, provider: str, markers: tuple[bytes, ...]):
        self.connection, self.env, self.path, self.provider, self.markers = connection, env, path, provider, markers
        stat = os.stat(path)
        self.file_id = f"{stat.st_dev}:{stat.st_ino}"  # text: both can exceed SQLite's 64-bit integers
        self.fingerprint = json.dumps([self.file_id, stat.st_size, stat.st_mtime_ns])
        self.size, self.changed_at = stat.st_size, ms_to_iso(stat.st_mtime * 1000)
        self.saved = connection.execute(
            "SELECT fingerprint, file_id, read_offset, guard, parser_state FROM token_files WHERE env = ? AND path = ?",
            (env, str(path)),
        ).fetchone()
        self.unchanged = self.saved is not None and self.saved[0] == self.fingerprint
        self.offset, self.state, self.malformed, self._tail = 0, {}, 0, b""

    def miss(self, moment: object = None) -> None:
        """Count a line that did not give its tokens. Without a usable time it goes to that of the file."""
        try:
            moment = text_to_iso(moment)
        except ValueError:
            moment = self.changed_at
        miss(self.state, self.provider, moment)

    def _guard(self, handle, offset: int) -> str:
        start = max(0, offset - GUARD_BYTES)
        handle.seek(start)
        return hashlib.sha256(handle.read(offset - start)).hexdigest()

    def _parse(self, line: bytes) -> dict | None:
        if not any(marker in line for marker in self.markers):
            return None
        record = json.loads(line)
        return record if isinstance(record, dict) else None

    def __iter__(self) -> Iterator[dict]:
        with open(self.path, "rb") as handle:
            if self.saved:
                _, file_id, offset, guard, state = self.saved
                # Shrunk, replaced or rewritten: read again from the start. The ledger drops what it already has.
                if file_id == self.file_id and offset <= self.size and self._guard(handle, offset) == guard:
                    self.offset, self.state = offset, json.loads(state)
            handle.seek(self.offset)
            for line in handle:
                if not line.endswith(b"\n"):
                    self._tail = line
                    break
                self.offset += len(line)
                try:
                    record = self._parse(line)
                except ValueError:
                    self.malformed += 1
                    if self.markers[0] in line:
                        self.miss()
                    continue
                if record is not None:
                    yield record
            self.guard = self._guard(handle, self.offset)

    def last_line(self) -> dict | None:
        try:
            return self._parse(self._tail)
        except ValueError:
            return None

    def save(self) -> None:
        self.connection.execute(
            "INSERT OR REPLACE INTO token_files VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                self.env,
                str(self.path),
                self.fingerprint,
                self.file_id,
                self.offset,
                self.guard,
                json.dumps(self.state),
            ),
        )


def find_files(roots: Iterable[Path], suffix: str = ".jsonl") -> list[Path]:
    """The files below the roots, oldest change first. Linked roots and nested roots give each file once."""
    found: dict[str, float] = {}
    for root in {os.path.realpath(root) for root in roots}:
        for directory, _, names in os.walk(root):
            for name in names:
                if name.endswith(suffix):
                    path = os.path.join(directory, name)
                    try:
                        found[path] = os.stat(path).st_mtime
                    except OSError:
                        continue  # deleted since the listing
    return [Path(path) for path in sorted(found, key=lambda path: (found[path], path))]
