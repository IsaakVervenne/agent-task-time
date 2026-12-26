"""Store raw usage-limit observations from local cache files. No network.

Every source has the same outer shape, {"usageLimits": {"checkedAt", "windows": [{"id", "usedPercent", "resetsAt"}]}}:

  t3-cache    ~/.t3/caches/<instance>.json: has `instanceId`; a window at 0 % has no `resetsAt`. The folder also holds
              probe files without `usageLimits` and disabled or unmetered providers with an empty `windows`.
  others      host_config.EXTRA_LIMIT_SOURCES. A file without `instanceId` has the id as its name, and `resetsAt` may be
              null at 0 %.

Values are stored as they are. Identity, pool and window matching are derived later, so a change in those rules never
loses data.
"""

from __future__ import annotations

import json
import math
import os
import sqlite3
from collections import Counter
from collections.abc import Iterator
from pathlib import Path
from typing import NamedTuple

from .common import CACHE_KIB, iso, log, utc_now
from .host_config import EXTRA_LIMIT_SOURCES

SCHEMA = """
CREATE TABLE IF NOT EXISTS limit_obs (
    env                  TEXT NOT NULL,
    provider_instance_id TEXT NOT NULL,
    source               TEXT NOT NULL,
    window_id            TEXT NOT NULL,
    used_percent         REAL NOT NULL,
    resets_at            TEXT,
    checked_at           TEXT NOT NULL,
    observed_at          TEXT NOT NULL,
    UNIQUE (env, provider_instance_id, source, window_id, checked_at)
)
"""


# `primary` and `secondary` are places, not lengths: on most plans of Codex they are 5 hours and a week.
PLACES = ("primary", "secondary")
PLACE_OF_MINUTES = {300: "primary", 10080: "secondary"}


def window_name(window_id: str, minutes: object) -> str:
    """The id under which a window is stored. One of another length gets a name that no later step reads as 5 hours or
    a week, so that it is kept and does no harm."""
    if window_id not in PLACES or isinstance(minutes, bool) or not isinstance(minutes, (int, float)):
        return window_id
    return PLACE_OF_MINUTES.get(minutes) or f"{window_id}-{minutes:g}m"


class ShapeError(ValueError):
    """A cache file does not look like the two shapes above."""


class Observation(NamedTuple):
    provider_instance_id: str
    window_id: str
    used_percent: float
    resets_at: str | None
    checked_at: str


def default_sources(home: Path) -> dict[str, Path]:
    return {"t3-cache": home / ".t3" / "caches"} | {name: home / path for name, path in EXTRA_LIMIT_SOURCES.items()}


def _text(value: object, field: str) -> str:
    if not isinstance(value, str) or not value:
        raise ShapeError(f"{field} is not a non-empty string")
    return value


def parse_limits(document: object, fallback_instance: str) -> list[Observation]:
    """Return the observations of one cache file; [] when it has no limits. Raises ShapeError on an unknown shape."""
    if not isinstance(document, dict):
        raise ShapeError("not a JSON object")
    limits = document.get("usageLimits")
    if limits is None:
        return []
    if not isinstance(limits, dict) or not isinstance(limits.get("windows"), list):
        raise ShapeError("usageLimits has no windows list")
    if not limits["windows"]:
        return []
    instance = _text(document.get("instanceId") or fallback_instance, "instanceId")
    checked_at = _text(limits.get("checkedAt"), "usageLimits.checkedAt")
    observations = []
    for window in limits["windows"]:
        if not isinstance(window, dict):
            raise ShapeError("a window is not an object")
        used = window.get("usedPercent")
        if isinstance(used, bool) or not isinstance(used, (int, float)) or not math.isfinite(used):
            raise ShapeError("usedPercent is not a number")
        resets_at = window.get("resetsAt")
        if resets_at is not None:
            resets_at = _text(resets_at, "resetsAt")
        window_id = window_name(_text(window.get("id"), "window id"), window.get("windowDurationMins"))
        observations.append(Observation(instance, window_id, used, resets_at, checked_at))
    return observations


def read_source(directory: Path, counts: Counter) -> Iterator[Observation]:
    for path in sorted(directory.glob("*.json")):
        try:
            observations = parse_limits(json.loads(path.read_bytes()), path.stem)
        except (OSError, ValueError, RecursionError) as error:  # JSON and UTF-8 errors are ValueErrors
            counts["skipped"] += 1
            log(f"skipped {path}: {error}")
            continue
        counts["with_windows" if observations else "without_windows"] += 1
        yield from observations


def open_database(path: Path) -> sqlite3.Connection:
    # Create the file ourselves: sqlite3 would use the umask, and journal files copy the database's mode.
    os.close(os.open(path, os.O_CREAT | os.O_RDWR, 0o600))
    os.chmod(path, 0o600)
    connection = sqlite3.connect(path, timeout=10)
    connection.execute(f"PRAGMA cache_size = -{CACHE_KIB}")
    connection.execute(SCHEMA)
    return connection


def store(connection: sqlite3.Connection, env: str, source: str, rows: list[Observation], observed_at: str) -> int:
    """Insert the rows whose checked_at is new for their window; return how many were."""
    before = connection.total_changes
    with connection:
        connection.executemany(
            "INSERT INTO limit_obs (env, provider_instance_id, source, window_id, used_percent, resets_at, checked_at,"
            " observed_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
            " ON CONFLICT (env, provider_instance_id, source, window_id, checked_at) DO NOTHING",
            [
                (
                    env,
                    o.provider_instance_id,
                    source,
                    o.window_id,
                    o.used_percent,
                    o.resets_at,
                    o.checked_at,
                    observed_at,
                )
                for o in rows
            ],
        )
    return connection.total_changes - before


def sample_limits(env: str, data_dir: Path, sources: dict[str, Path]) -> int:
    """Run one sample. Exit code 1 when no source gave a single window, so that a dead source is noticed."""
    observed_at = iso(utc_now())
    seen = 0
    connection = open_database(data_dir / "stats.sqlite")
    try:
        for source, directory in sources.items():
            counts: Counter = Counter()
            rows = list(read_source(directory, counts))
            new = store(connection, env, source, rows, observed_at)
            seen += len(rows)
            log(
                f"{source}: {len(rows)} windows in {counts['with_windows']} files, {new} new rows;"
                f" {counts['without_windows']} files without windows, {counts['skipped']} skipped"
            )
    finally:
        connection.close()
    if not seen:
        log("no limit windows found in any source")
        return 1
    return 0
