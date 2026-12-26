"""Codex rollouts: ~/.codex/sessions/**/*.jsonl and ~/.codex/archived_sessions/*.jsonl.

Every request has one `token_usage_record` event with a unique `response_id`; those are the rows. The cumulative
`token_count.info.total_token_usage` is only a cross-check: it repeats itself and leaves out auto-compaction requests.
Codex before 0.153.0 wrote no records. For such a rollout every growth of that total is a row. In a newer rollout a
total that grows without any record means that the records changed: those requests are reported as not read.
In a record, cached input and cache writes are part of `input_tokens`, and reasoning is part of `output_tokens`.

`token_count` events also carry the 5-hour and weekly limits. They go to `limit_obs` as source `codex-rollout`, with
the window ids T3 uses (`primary`, `secondary`). Codex moves an archived rollout to another folder; the key makes sure
it counts once.
"""

from __future__ import annotations

import copy
import datetime as dt
import re
import sqlite3
from pathlib import Path

from .common import iso, log
from .limits import Observation, store, window_name
from .tokens import Event, JsonLines, Ledger, config_dir, count, find_files, has_counts, miss, text, text_to_iso

PROVIDER = "codex"
SOURCE = "codex-rollout"
META_RANK = 1
MARKERS = (
    b'"token_usage_record"',
    b'"session_meta"',
    b'"turn_context"',
    b'"token_count"',
    b'"thread_settings_applied"',
)
SPEEDS = {"priority": "fast", "fast": "fast", "ultrafast": "ultrafast"}
WINDOWS = ("primary", "secondary")
TOTALS = ("input_tokens", "output_tokens")
OTHERS = ("cached_input_tokens", "cache_write_input_tokens", "reasoning_output_tokens")
RECORDS_SINCE = (0, 153)
BY_TOTAL = "total:"  # start of the key of a row that comes from the total


def default_roots(home: Path) -> list[Path]:
    # The last one holds the requests T3 makes itself, such as thread titles.
    samples = home / ".t3" / "userdata" / "usage" / "codex-samples"
    return [home / ".codex" / "sessions", home / ".codex" / "archived_sessions", samples]


def observations(payload: dict, instance: str, checked_at: str) -> list[Observation]:
    limits = payload.get("rate_limits")
    rows = []
    # Other limit ids are for one model or feature; the page has no place for those.
    if not isinstance(limits, dict) or limits.get("limit_id") not in (None, "codex"):
        return rows
    for window_id in WINDOWS:
        window = limits.get(window_id)
        if not isinstance(window, dict) or not isinstance(window.get("used_percent"), (int, float)):
            continue
        window_id = window_name(window_id, window.get("window_minutes"))
        resets_at = window.get("resets_at")
        if resets_at is not None:
            resets_at = iso(dt.datetime.fromtimestamp(resets_at, dt.timezone.utc))
        rows.append(Observation(instance, window_id, window["used_percent"], resets_at, checked_at))
    return rows


def _follow_total(state: dict, payload: dict) -> list[int] | None:
    """Sum the growth of the cumulative total: a repeat adds nothing, a drop starts a new segment. Returns the growth
    of TOTALS and OTHERS."""
    info = payload.get("info")
    total = info.get("total_token_usage") if isinstance(info, dict) else None
    if not isinstance(total, dict):
        return None
    now = [count(total.get(name)) for name in TOTALS]
    others = [count(total.get(name)) for name in OTHERS]
    last, last_others = state.get("total") or [0, 0], state.get("others") or [0, 0, 0]
    if any(a < b for a, b in zip(now, last, strict=True)):
        last, last_others = [0, 0], [0, 0, 0]
    grown = [a - b for a, b in zip(now, last, strict=True)]
    state["growth"] = [g + a for g, a in zip(state.get("growth") or [0, 0], grown, strict=True)]
    state["total"], state["others"] = now, others
    return grown + [max(a - b, 0) for a, b in zip(others, last_others, strict=True)]


def _has_records(version: object) -> bool:
    """Whether this version of Codex writes `token_usage_record`. A file without a version is not taken for an old
    one: T3's own samples have none, and they have records."""
    found = re.match(r"(\d+)\.(\d+)", version) if isinstance(version, str) else None
    return not found or (int(found[1]), int(found[2])) >= RECORDS_SINCE


def parse(record: dict, state: dict, file: str, instance: str) -> tuple[Event | None, list[Observation]]:
    """One rollout line. `state` carries the session, model, cwd and cross-check sums from line to line."""
    kind, payload = record.get("type"), record.get("payload")
    if not isinstance(payload, dict):
        return None, []
    if kind == "session_meta":
        if "session" not in state:  # a fork repeats its parent's
            state["session"] = text(payload.get("id")) or text(payload.get("session_id")) or ""
            state["cwd"] = text(payload.get("cwd"))
            state["by_total"] = not _has_records(payload.get("cli_version"))
            state["forked"] = bool(payload.get("forked_from_id"))
    elif kind == "turn_context":
        state["model"] = text(payload.get("model")) or state.get("model")
        state["cwd"] = text(payload.get("cwd")) or state.get("cwd")
    elif payload.get("type") == "thread_settings_applied":
        settings = payload.get("thread_settings")
        tier = settings.get("service_tier") if isinstance(settings, dict) else None
        state["speed"] = SPEEDS.get(tier, "standard")
    elif payload.get("type") == "token_count":
        moment = text_to_iso(record.get("timestamp"))
        grown = _follow_total(state, payload)
        event = None
        if grown and any(grown[:2]):
            if state.get("by_total"):
                event = _event_of_total(moment, grown, state, file)
            elif "records" not in state and not state.get("forked"):  # a fork starts with the total of its parent
                miss(state, PROVIDER, moment)
        return event, observations(payload, instance, moment)
    elif kind == "token_usage_record":
        state["by_total"] = False  # a newer version went on with an old session
        state.setdefault("records", [0, 0])
        return _event(record, payload, state, file), []
    return None, []


def _event_of_total(moment: str, grown: list[int], state: dict, file: str) -> Event:
    total, output, cached, written, reasoning = grown
    cached = min(cached, total)
    written = min(written, total - cached)
    return Event(
        # A copy of a session has the same moments and totals, so it counts once.
        event_key=f"{BY_TOTAL}{moment}:{':'.join(map(str, state['total']))}",
        source=SOURCE,
        session=state.get("session", ""),
        file=file,
        config_dir=config_dir(file),
        cwd=state.get("cwd"),
        ts=moment,
        model=state.get("model"),
        speed=state.get("speed", "standard"),
        input=total - cached - written,
        cache_read=cached,
        cache_write_5m=written,
        cache_write_1h=0,
        output=output,
        reasoning=min(output, reasoning),
        meta_rank=META_RANK,
    )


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
        event_key=text(response_id),
        source=SOURCE,
        session=state.get("session", ""),
        file=file,
        config_dir=config_dir(file),
        cwd=state.get("cwd"),
        ts=text_to_iso(record.get("timestamp")),
        model=text(payload.get("model")) or state.get("model"),
        speed=state.get("speed", "standard"),
        input=total - cached - written,
        cache_read=cached,
        cache_write_5m=written,  # OpenAI has no 5m/1h split; this is the column with the base write price
        cache_write_1h=0,
        output=output,
        reasoning=None if reasoning is None else min(output, count(reasoning)),
        meta_rank=META_RANK,
    )
    state["records"] = [a + b for a, b in zip(state["records"], (total, output), strict=True)]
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
            lines = JsonLines(connection, env, path, PROVIDER, MARKERS)
            if lines.unchanged:
                ledger.counts["files_unchanged"] += 1
                continue
            for record in lines:
                try:
                    event, seen = parse(record, lines.state, str(path), instance)
                except (ValueError, OverflowError, OSError):
                    lines.malformed += 1
                    if record.get("type") == "token_usage_record":  # the other lines hold no tokens, or a running total
                        lines.miss(record.get("timestamp"))
                    continue
                if record.get("type") == "token_usage_record" and not (
                    event and has_counts(record["payload"]["usage"])
                ):
                    lines.miss(record.get("timestamp"))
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
        if growth and records != growth and not lines.state.get("by_total"):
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
