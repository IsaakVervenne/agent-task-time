"""When a Windows laptop did not run: standby, hibernation and power-off, from its event log.

T3 does not record standby: a command that was running when the lid closed seems to take hours. `read_events` runs on
that laptop; `store_standby`, which can run elsewhere, turns the events into `host_standby`, and the time model leaves
those stretches out.

  Kernel-Power 507             the end of a Modern Standby session. Its first part is the screen-off phase, in which
                               programs go on; the last `SleepDurationInUs` is the sleep phase, in which they are suspended.
                               Only the sleep phase counts. (Measured on one laptop over 24 days: of the items that T3
                               started during such sessions, none was in a sleep phase.)
  Power-Troubleshooter 1       the end of classic sleep or hibernation, with `SleepTime` and `WakeTime`
  Kernel-General 13 and 12     shutdown and start of Windows

A crash or power cut has no event for its start. EventLog 6008 gives a time, but it can be minutes too early: T3 still
did things after it. So that stretch is not removed.

The log is a ring of about 24 days. What was stored before stays, and `standby_from` in `t3_state` says since when it is
known without a hole; times before that still contain standby.
"""

from __future__ import annotations

import datetime as dt
import json
import re
import sqlite3
import subprocess
from bisect import bisect_right
from collections.abc import Iterable
from pathlib import Path
from xml.etree import ElementTree

from .common import iso, log, utc_now

SCHEMA = """
CREATE TABLE IF NOT EXISTS host_standby (   -- disjoint stretches in which the machine of an environment did not run
    env        TEXT NOT NULL,
    started_at TEXT NOT NULL,
    ended_at   TEXT NOT NULL,
    kind       TEXT NOT NULL,               -- standby, sleep (classic or hibernation) or off
    PRIMARY KEY (env, started_at)
) WITHOUT ROWID;
"""
EVENTS = {  # provider -> event id -> the fields that are kept
    "Microsoft-Windows-Kernel-Power": {507: ("SleepDurationInUs", "DurationInUs")},
    "Microsoft-Windows-Power-Troubleshooter": {1: ("SleepTime", "WakeTime")},
    "Microsoft-Windows-Kernel-General": {12: (), 13: ()},
}
NAMESPACE = "{http://schemas.microsoft.com/win/2004/08/events/event}"
SHORT_MS = 1000  # shorter stretches are not worth a row
_EPOCH = dt.datetime(1970, 1, 1, tzinfo=dt.timezone.utc)

Span = tuple[int, int]


# On Windows


def _wevtutil(*arguments: str) -> ElementTree.Element:
    hidden = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    command = ["wevtutil", "qe", "System", "/f:xml", "/e:events", *arguments]
    done = subprocess.run(command, check=True, capture_output=True, timeout=120, creationflags=hidden)
    text = done.stdout.decode("utf-8", errors="replace")
    return ElementTree.fromstring(re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", text))


def parse_events(root: ElementTree.Element) -> list[dict]:
    found = []
    for event in root.iter(f"{NAMESPACE}Event"):
        system = event.find(f"{NAMESPACE}System")
        provider, number = system.find(f"{NAMESPACE}Provider").get("Name"), int(system.find(f"{NAMESPACE}EventID").text)
        row = {"time": system.find(f"{NAMESPACE}TimeCreated").get("SystemTime"), "provider": provider, "id": number}
        wanted = EVENTS.get(provider, {}).get(number, ())
        data = {item.get("Name"): item.text for item in event.iter(f"{NAMESPACE}Data") if item.get("Name") in wanted}
        found.append(row | data)
    return found


def read_events() -> dict:
    """The power events in Windows' System log, and since when that log goes back."""
    read_at = iso(utc_now())
    select = " or ".join(
        f"(Provider[@Name='{provider}'] and ({' or '.join(f'EventID={number}' for number in numbers)}))"
        for provider, numbers in EVENTS.items()
    )
    oldest = _wevtutil("/c:1").find(f".//{NAMESPACE}TimeCreated").get("SystemTime")
    events = parse_events(_wevtutil(f"/q:*[System[{select}]]"))
    return {"from": oldest, "read_at": read_at, "events": events}


# Where the statistics are kept


def _ms(moment: str) -> int:
    """Windows writes seven decimals, more than Python 3.10 reads."""
    parsed = dt.datetime.fromisoformat(re.sub(r"(\.\d{3})\d*", r"\1", moment).replace("Z", "+00:00"))
    return (parsed - _EPOCH) // dt.timedelta(milliseconds=1)


def _iso(ms: int) -> str:
    return iso(_EPOCH + dt.timedelta(milliseconds=ms))


def standby_spans(events: list[dict]) -> list[tuple[int, int, str]]:
    """Disjoint (start, end, kind) in milliseconds, oldest first."""
    spans = []
    stopped = None
    for event in sorted(events, key=lambda event: _ms(event["time"])):
        at, number = _ms(event["time"]), event["id"]
        if number == 507:
            slept = event.get("SleepDurationInUs") or event.get("DurationInUs") or 0  # older Windows has no phases
            spans.append((at - int(slept) // 1000, at, "standby"))
        elif number == 1 and event.get("SleepTime") and event.get("WakeTime"):
            spans.append((_ms(event["SleepTime"]), _ms(event["WakeTime"]), "sleep"))
        elif number == 13:
            stopped = at
        elif number == 12:
            if stopped is not None:
                spans.append((stopped, at, "off"))
            stopped = None  # no shutdown before this start: a crash
    return _merge(spans)


def _merge(spans: Iterable[tuple[int, int, str]]) -> list[tuple[int, int, str]]:
    merged: list[tuple[int, int, str]] = []
    for start, end, kind in sorted(spans):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end), merged[-1][2])
        elif end - start >= SHORT_MS:
            merged.append((start, end, kind))
    return merged


def store_standby(connection: sqlite3.Connection, env: str, document: dict) -> int:
    """Replace what is known from the start of the log on; older rows stay. Returns the number of stretches. Raises
    ValueError or KeyError on a document that it cannot read."""
    first, read_at = _ms(document["from"]), _ms(document["read_at"])
    connection.executescript(SCHEMA)
    again = (env, _iso(first))
    # A stretch that the log now starts in the middle of: its first events are gone, so keep the start it had.
    old = connection.execute(
        "SELECT started_at, ended_at, kind FROM host_standby WHERE env = ? AND ended_at >= ? AND started_at < ?",
        (*again, again[1]),
    ).fetchall()
    spans = _merge([*((_ms(start), _ms(end), kind) for start, end, kind in old), *standby_spans(document["events"])])
    rows = [(env, _iso(start), _iso(end), kind) for start, end, kind in spans]
    known = dict(connection.execute("SELECT key, value FROM t3_state WHERE env = ?", (env,)).fetchall())
    since, until = known.get("standby_from"), known.get("standby_until")
    if not since or not until or _ms(until) < first:  # the first time, or the log lost events since the last time
        since = _iso(first)
    with connection:
        connection.execute("DELETE FROM host_standby WHERE env = ? AND ended_at >= ?", again)
        connection.executemany("INSERT OR REPLACE INTO host_standby VALUES (?, ?, ?, ?)", rows)
        connection.executemany(
            "INSERT OR REPLACE INTO t3_state (env, key, value) VALUES (?, ?, ?)",
            [(env, "standby_from", since), (env, "standby_until", _iso(read_at))],
        )
    return len(rows)


def collect_standby(env: str, data_dir: Path, path: Path) -> int:
    """Read the events that came with a bundle. Exit code 1 when they cannot be read; what was stored stays."""
    from .t3db import Store  # here, so that the t3 tables exist

    store = Store(data_dir / "stats.sqlite", env)
    try:
        count = store_standby(store.db, env, json.loads(path.read_bytes()))
    except FileNotFoundError:
        log(f"{env}: no power events; standby counts as work")
        return 0
    except (OSError, ValueError, KeyError, TypeError) as error:
        log(f"{env}: power events not read: {error!r}")
        return 1
    finally:
        store.close()
    log(f"{env}: {count} stretches of standby or power-off in the event log")
    return 0


class Standby:
    """The stretches of one environment, for the time model and the page."""

    def __init__(self, connection: sqlite3.Connection, env: str):
        try:
            rows = connection.execute(
                "SELECT started_at, ended_at FROM host_standby WHERE env = ? ORDER BY started_at", (env,)
            ).fetchall()
        except sqlite3.OperationalError:  # only some environments have the table
            rows = []
        self.spans: list[Span] = [(_ms(start), _ms(end)) for start, end in rows]
        self.ends = [end for _, end in self.spans]

    def within(self, start: int, end: int) -> Iterable[Span]:
        for index in range(bisect_right(self.ends, start), len(self.spans)):
            first, last = self.spans[index]
            if first >= end:
                return
            yield max(first, start), min(last, end)

    def overlap(self, start: int, end: int) -> int:
        """Milliseconds of standby in a stretch."""
        return sum(last - first for first, last in self.within(start, end))

    def cut(self, start: int, end: int) -> Iterable[Span]:
        """What is left of a stretch without the standby in it."""
        for first, last in self.within(start, end):
            if start < first:
                yield start, first
            start = last
        if start < end:
            yield start, end
