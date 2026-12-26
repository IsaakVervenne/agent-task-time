"""Claude Code transcripts: <config folder>/projects/<cwd slug>/<session>.jsonl and <session>/subagents/agent-*.jsonl.

A message spans several lines, and a forked session copies the history of its parent, so one request can be in a file
many times and in several files. Its key is `message.id:requestId`, the same text T3's scan cache uses. `sessionId` in a
subagent file is the parent session. A copy made by a fork names the original session in `forkedFrom`.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from pathlib import Path

from .common import log
from .tokens import Event, JsonLines, Ledger, config_dir, count, find_files, has_counts, text, text_to_iso

PROVIDER = "claude"
SOURCE = "claude-transcript"
META_RANK = 1  # above t3-cache
MARKERS = (b'"usage"', b'"assistant"')


def default_roots(home: Path) -> list[Path]:
    return sorted(home.glob(".claude*/projects"))


def _tokens(usage: dict) -> dict:
    written = count(usage.get("cache_creation_input_tokens"))
    split = usage.get("cache_creation")
    # The total is 5m + 1h. Without a split the write had the default lifetime, 5 minutes.
    hour = min(written, count(split.get("ephemeral_1h_input_tokens"))) if isinstance(split, dict) else 0
    output = count(usage.get("output_tokens"))
    details = usage.get("output_tokens_details")
    thinking = details.get("thinking_tokens") if isinstance(details, dict) else None
    return {
        "input": count(usage.get("input_tokens")),
        "cache_read": count(usage.get("cache_read_input_tokens")),
        "cache_write_5m": written - hour,
        "cache_write_1h": hour,
        "output": output,
        "reasoning": None if thinking is None else min(output, count(thinking)),
    }


def parse(record: dict, file: str) -> Iterator[Event]:
    """The requests in one transcript line. Raises ValueError when a usage line lacks its ids or its time."""
    message = record.get("message")
    if record.get("type") != "assistant" or not isinstance(message, dict) or not isinstance(message.get("usage"), dict):
        return
    usage, model = message["usage"], text(message.get("model"))
    if not model or model == "<synthetic>":  # Claude Code's own notices, not a request
        return
    message_id, request_id = message.get("id") or "", record.get("requestId") or ""
    if not message_id and not request_id:
        raise ValueError("usage without a message id or request id")
    fork = record.get("forkedFrom")
    session = fork.get("sessionId") if isinstance(fork, dict) else None
    key = f"{message_id}:{request_id}"
    event = Event(
        event_key=key,
        source=SOURCE,
        session=text(session) or text(record.get("sessionId")) or "",
        file=file,
        config_dir=config_dir(file),
        cwd=text(record.get("cwd")),
        ts=text_to_iso(record.get("timestamp")),
        model=model,
        speed=text(usage.get("speed")) or "standard",
        meta_rank=META_RANK,
        **_tokens(usage),
    )
    yield event
    # An advisor is a second model called inside the request. Its tokens are not in the totals above.
    iterations = usage.get("iterations")
    for index, step in enumerate(iterations if isinstance(iterations, list) else []):
        if isinstance(step, dict) and step.get("type") == "advisor_message" and text(step.get("model")):
            yield event._replace(event_key=f"{key}:advisor:{index}", model=step["model"], **_tokens(step))


def lacks_counts(record: dict) -> bool:
    """Whether this line is a request without the counts that parse() needs, as after a change of the format. A session
    that is empty, just started or stopped early has no such line, and a notice of Claude Code itself is no request."""
    message = record.get("message")
    is_request = record.get("type") == "assistant"
    if not isinstance(message, dict):
        return is_request
    usage, model = message.get("usage"), message.get("model")
    if model == "<synthetic>":
        return False
    if not is_request:  # only a request has a usage
        return isinstance(usage, dict)
    return not model or not isinstance(usage, dict) or not has_counts(usage)


def read_claude(connection: sqlite3.Connection, env: str, roots: list[Path]) -> Ledger:
    ledger = Ledger(connection, env, PROVIDER, SOURCE)
    for path in find_files(roots):
        try:
            lines = JsonLines(connection, env, path, PROVIDER, MARKERS)
            if lines.unchanged:
                ledger.counts["files_unchanged"] += 1
                continue
            events: list[Event] = []
            for record in lines:
                try:
                    events.extend(parse(record, str(path)))
                    missed = lacks_counts(record)
                except ValueError:
                    lines.malformed += 1
                    missed = True
                if missed:
                    lines.miss(record.get("timestamp"))
            last = lines.last_line()
            if last:
                try:
                    events.extend(parse(last, str(path)))
                except ValueError:
                    pass  # read again, and counted, once the line is finished
        except OSError as error:
            ledger.counts["files_failed"] += 1
            log(f"skipped {path}: {error}")
            continue
        with connection:
            ledger.add(events)
            lines.save()
        ledger.counts["files_read"] += 1
        ledger.counts["rows_malformed"] += lines.malformed
    return ledger
