"""Codex rollouts: ~/.codex/sessions/**/*.jsonl and ~/.codex/archived_sessions/*.jsonl.

Every request has one `token_usage_record` event with a unique `response_id`; those are the rows. The cumulative
`token_count.info.total_token_usage` is only a cross-check: it repeats itself and leaves out auto-compaction requests.
In a record, cached input and cache writes are part of `input_tokens`, and reasoning is part of `output_tokens`.

`token_count` events also carry the 5-hour and weekly limits. They go to `limit_obs` as source `codex-rollout`, with
the window ids T3 uses (`primary`, `secondary`). Codex moves an archived rollout to another folder; the key makes sure
it counts once.
"""

from __future__ import annotations

import copy
import datetime as dt
import sqlite3
from pathlib import Path

from .common import iso, log
from .limits import Observation, store
from .tokens import Event, JsonLines, Ledger, config_dir, count, find_files, text_to_iso

PROVIDER = "codex"
SOURCE = "codex-rollout"
META_RANK = 1
MARKERS = (
    b'"session_meta"',
    b'"turn_context"',
    b'"token_usage_record"',
    b'"token_count"',
    b'"thread_settings_applied"',
)
SPEEDS = {"priority": "fast", "fast": "fast", "ultrafast": "ultrafast"}
WINDOWS = ("primary", "secondary")
TOTALS = ("input_tokens", "output_tokens")


def default_roots(home: Path) -> list[Path]:
    # The last one holds the requests T3 makes itself, such as thread titles.
    samples = home / ".t3" / "userdata" / "usage" / "codex-samples"
    return [home / ".codex" / "sessions", home / ".codex" / "archived_sessions", samples]


def observations(payload: dict, instance: str, checked_at: str) -> list[Observation]:
    limits = payload.get("rate_limits")
    rows = []
    for window_id in WINDOWS if isinstance(limits, dict) else ():
        window = limits.get(window_id)
        if not isinstance(window, dict) or not isinstance(window.get("used_percent"), (int, float)):
            continue  # some limit ids (`premium`) have empty windows
        resets_at = window.get("resets_at")
        if resets_at is not None:
            resets_at = iso(dt.datetime.fromtimestamp(resets_at, dt.timezone.utc))
        rows.append(Observation(instance, window_id, window["used_percent"], resets_at, checked_at))
    return rows


def _follow_total(state: dict, payload: dict) -> None:
    """Sum the growth of the cumulative total: a repeat adds nothing, a drop starts a new segment."""
    info = payload.get("info")
    total = info.get("total_token_usage") if isinstance(info, dict) else None
    if not isinstance(total, dict):
        return
    now = [count(total.get(name)) for name in TOTALS]
    last = state.get("total") or [0, 0]
    if any(a < b for a, b in zip(now, last, strict=True)):
        last = [0, 0]
    state["growth"] = [g + a - b for g, a, b in zip(state.get("growth") or [0, 0], now, last, strict=True)]
    state["total"] = now


def parse(record: dict, state: dict, file: str, instance: str) -> tuple[Event | None, list[Observation]]:
    """One rollout line. `state` carries the session, model, cwd and cross-check sums from line to line."""
    kind, payload = record.get("type"), record.get("payload")
    if not isinstance(payload, dict):
        return None, []
    if kind == "session_meta":
        if "session" not in state:  # a fork repeats its parent's
            state["session"] = payload.get("id") or payload.get("session_id") or ""
            state["cwd"] = payload.get("cwd")
    elif kind == "turn_context":
        state["model"] = payload.get("model") or state.get("model")
        state["cwd"] = payload.get("cwd") or state.get("cwd")
    elif payload.get("type") == "thread_settings_applied":
        settings = payload.get("thread_settings")
        tier = settings.get("service_tier") if isinstance(settings, dict) else None
        state["speed"] = SPEEDS.get(tier, "standard")
    elif payload.get("type") == "token_count":
        _follow_total(state, payload)
        return None, observations(payload, instance, text_to_iso(record.get("timestamp")))
    elif kind == "token_usage_record":
        return _event(record, payload, state, file), []
    return None, []


def _event(record: dict, payload: dict, state: dict, file: str) -> Event:
    usage, response_id = payload.get("usage"), payload.get("response_id")
    if not isinstance(usage, dict) or not response_id:
        raise ValueError("a usage record without usage or response_id")
    total, output = count(usage.get("input_tokens")), count(usage.get("output_tokens"))
    cached, written = count(usage.get("cached_input_tokens")), count(usage.get("cache_write_input_tokens"))
    if cached + written > total:
        raise ValueError("more cached input than input")
    reasoning = usage.get("reasoning_output_tokens")
    event = Event(
        event_key=response_id,
        source=SOURCE,
        session=state.get("session", ""),
        file=file,
        config_dir=config_dir(file),
        cwd=state.get("cwd"),
        ts=text_to_iso(record.get("timestamp")),
        model=payload.get("model") or state.get("model"),
        speed=state.get("speed", "standard"),
        input=total - cached - written,
        cache_read=cached,
        cache_write_5m=written,  # OpenAI has no 5m/1h split; this is the column with the base write price
        cache_write_1h=0,
        output=output,
        reasoning=None if reasoning is None else min(output, count(reasoning)),
        meta_rank=META_RANK,
    )
    state["records"] = [a + b for a, b in zip(state.get("records") or [0, 0], (total, output), strict=True)]
    return event


def read_codex(
    connection: sqlite3.Connection, env: str, roots: list[Path], observed_at: str, instance: str = "codex"
) -> Ledger:
    ledger = Ledger(connection, env, PROVIDER, SOURCE)
    limit_rows, new_limits, behind = 0, 0, []
    for path in find_files(roots):
        events: list[Event] = []
        limits: list[Observation] = []
        try:
            lines = JsonLines(connection, env, path, MARKERS)
            if lines.unchanged:
                ledger.counts["files_unchanged"] += 1
                continue
            for record in lines:
                try:
                    event, seen = parse(record, lines.state, str(path), instance)
                except (ValueError, OverflowError, OSError):
                    lines.malformed += 1
                    continue
                events += [event] if event else []
                limits += seen
            last = lines.last_line()
            if last:
                try:  # on a copy of the state: the next run reads this line again
                    event, seen = parse(last, copy.deepcopy(lines.state), str(path), instance)
                    events += [event] if event else []
                    limits += seen
                except (ValueError, OverflowError, OSError):
                    pass
        except OSError as error:
            ledger.counts["files_failed"] += 1
            log(f"skipped {path}: {error}")
            continue
        new_limits += store(connection, env, SOURCE, limits, observed_at)
        limit_rows += len(limits)
        with connection:
            ledger.add(events)
            lines.save()
        ledger.counts["files_read"] += 1
        ledger.counts["rows_malformed"] += lines.malformed
        records, growth = lines.state.get("records") or [0, 0], lines.state.get("growth")
        if growth and records != growth:
            behind.append([a - b for a, b in zip(records, growth, strict=True)])
    if behind:
        log(
            f"{SOURCE}: in {len(behind)} changed rollouts the records differ from the growth of total_token_usage, by"
            f" {sum(row[0] for row in behind)} input and {sum(row[1] for row in behind)} output tokens"
            " (more in the records: auto-compaction; less: requests without a record, not counted)"
        )
    if compressed := find_files(roots, ".jsonl.zst"):
        log(f"{SOURCE}: {len(compressed)} compressed rollouts not read (no zstd in the standard library)")
    log(f"{SOURCE}: {limit_rows} limit windows, {new_limits} new rows in limit_obs")
    return ledger
