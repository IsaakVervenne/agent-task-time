"""Limit share: which projects filled each 5-hour and weekly window, as an estimate.

Input: the raw rows of `limit_obs` (limits.py) and the priced requests of `token_events` with their project and account
(`token_attribution`). Output: one dict per window.

1. Observations are grouped per identity (accounts.json), pool and window kind, across sources and environments. A
   window instance is matched on `resets_at` within ±2 min. A row at 0 % joins the next window that
   has use: its `resets_at` is missing (Claude) or rolls with the clock (agy, Codex).
2. A rise between two levels is spread over projects by the identity's API-equivalent cost since the level before it
   was first seen. Claude reports whole percents, so a rise lands on the spend since the previous change, not since the
   previous sample.
3. A rise with no priced spend of that identity in its interval is unmatched (outside T3?). It is a lower bound: web
   use that overlaps T3 spend lands on T3 projects. Above FLAG_PCT, or 2 % of a window elsewhere, it is flagged.
4. The level at the first observation is unobserved. Coverage is the part of the elapsed window with observations at
   most 15 min apart.
5. A window that the provider replaced before its reset (OpenAI does that) ends where the next one starts.
6. Observations newer than the last token collection are left out: their spend is not known yet. An environment that is
   not collected, or was read before a rise, is named as a possible cause of an unmatched rise.

A fall inside one window (a stale cache read after a fresh one) is ignored: the level only goes up.
"""

from __future__ import annotations

import sqlite3
from bisect import bisect_right
from collections import defaultdict
from collections.abc import Iterable
from itertools import pairwise
from typing import NamedTuple

from .accounts import identity
from .host_config import FLAG_PCT
from .timemodel import to_iso, to_ms

MINUTE = 60_000
MATCH_MS = 2 * MINUTE  # resets_at jitter across sources and samples
FRESH_MS = 15 * MINUTE  # two observations further apart leave a gap in coverage
FLAG_DEFAULT_PCT = 2.0  # unmatched share that flags a window

MINUTES = {"5h": 300, "weekly": 10080}
# window id -> (kind, pool). agy has two pools; a pool's rises go to its own models only.
WINDOWS = {
    "five_hour": ("5h", ""),
    "seven_day": ("weekly", ""),
    "primary": ("5h", ""),
    "secondary": ("weekly", ""),
    "gemini-5h": ("5h", "gemini"),
    "gemini-weekly": ("weekly", "gemini"),
    "3p-5h": ("5h", "3p"),
    "3p-weekly": ("weekly", "3p"),
}


class Obs(NamedTuple):
    identity: str
    window_id: str
    used: float
    resets_ms: int | None
    checked_ms: int


class Spend(NamedTuple):
    ms: int
    account: str
    model: str
    project: str
    cost: float | None  # None: unpriced
    role: str = ""  # main, subagent or none (no thread); see role()


def in_pool(pool: str, model: str) -> bool:
    if not pool:
        return True
    gemini = (model or "").startswith("gemini")
    return gemini if pool == "gemini" else not gemini


def group_windows(observations: Iterable[Obs]) -> dict[tuple[str, str, str], list[tuple[int, list[Obs]]]]:
    """(identity, kind, pool) -> [(resets_ms, observations sorted by time)], oldest window first."""
    series: dict[tuple, list[Obs]] = defaultdict(list)
    for obs in observations:
        if obs.window_id in WINDOWS:
            kind, pool = WINDOWS[obs.window_id]
            series[(obs.identity, kind, pool)].append(obs)
    result = {}
    for key, rows in series.items():
        rows.sort(key=lambda o: o.checked_ms)
        windows: list[list] = []  # [resets_ms, [obs]]
        waiting: list[Obs] = []  # rows without resets_at, for the next window
        for obs in rows:
            if obs.resets_ms is None or obs.used == 0:  # an idle window's resetsAt rolls with the clock
                waiting.append(obs)
                continue
            match = next((w for w in reversed(windows) if abs(w[0] - obs.resets_ms) <= MATCH_MS), None)
            if match is None:
                match = [obs.resets_ms, []]
                windows.append(match)
            match[1].extend(waiting)
            waiting = []
            match[1].append(obs)
        result[key] = [(resets, sorted(obs, key=lambda o: o.checked_ms)) for resets, obs in windows]
    return result


def coverage(times: list[int], start: int, end: int) -> float:
    """Part of [start, end] with observations at most FRESH_MS apart; a time outside is clipped to it."""
    if end <= start:
        return 0.0
    points = sorted({min(max(t, start), end) for t in times})
    covered = sum(b - a for a, b in pairwise(points) if b - a <= FRESH_MS)
    if points and end - points[-1] <= FRESH_MS:  # the open end of a window still being sampled
        covered += end - points[-1]
    return covered / (end - start)


def share_window(
    key: tuple[str, str, str],
    resets_ms: int,
    end_ms: int,
    rows: list[Obs],
    spend: list[Spend],
    times: list[int],
    now_ms: int,
    synced: dict[str, int],
    parts: list[tuple[int, Spend | None, float]] | None = None,
) -> dict:
    """`spend` is sorted by time (`times`) and holds the requests of every account. `end_ms` is before `resets_ms` when
    another window replaced this one. `synced`: environment with this identity -> when its spend was last read.
    `parts`, when given, gets every piece of a rise: (when, request or None for outside T3, points)."""
    who, kind, pool = key
    start = resets_ms - MINUTES[kind] * MINUTE
    end = min(end_ms, now_ms)
    # Of the idle time before the window only the last observation says something: 0 % at the start.
    rows = [
        o for i, o in enumerate(rows) if o.checked_ms >= start or i + 1 == len(rows) or rows[i + 1].checked_ms >= start
    ]
    projects: dict[str, float] = defaultdict(float)
    project_cost: dict[str, float] = defaultdict(float)
    unmatched = 0.0
    causes: set[str] = set()
    first = rows[0]
    unobserved = first.used
    level = first.used
    # The interval of the first level starts at the window's start when nothing was used yet.
    since = start if first.used == 0 else first.checked_ms
    previous_ms = first.checked_ms
    rises = 0
    for obs in rows[1:]:
        if obs.used > level:
            delta = obs.used - level
            rises += 1
            low, high = bisect_right(times, since), bisect_right(times, obs.checked_ms)
            mine = [s for s in spend[low:high] if s.account == who and in_pool(pool, s.model)]
            costs: dict[str, float] = defaultdict(float)
            for s in mine:
                if s.cost:
                    costs[s.project] += s.cost
            total = sum(costs.values())
            if total > 0:
                for project, cost in costs.items():
                    projects[project] += delta * cost / total
                    project_cost[project] += cost
                if parts is not None:
                    parts.extend((s.ms, s, delta * s.cost / total) for s in mine if s.cost)
            else:
                unmatched += delta
                if parts is not None:
                    parts.append((obs.checked_ms, None, delta))
                if any(s.cost is None for s in mine):
                    causes.add("unpriced")
                if any(who in s.account.split(" or ") and s.account != who for s in spend[low:high]):
                    causes.add("ambiguous account")
                if obs.checked_ms - previous_ms > FRESH_MS:
                    causes.add("collection gap")
                for env, read_ms in synced.items():
                    if read_ms < obs.checked_ms:
                        causes.add(f"{env} not read" if read_ms else f"{env} not collected")
            level = obs.used
            since = obs.checked_ms
        previous_ms = obs.checked_ms
    limit = FLAG_PCT.get(who, FLAG_DEFAULT_PCT)
    return {
        "identity": who,
        "kind": kind,
        "pool": pool,
        "start": to_iso(start),
        "end": to_iso(end_ms),
        "open": end_ms > now_ms,
        "replaced": end_ms < resets_ms,
        "observed": level,
        "unobserved": unobserved,
        "unmatched": round(unmatched, 3),
        "flagged": unmatched > limit,
        "causes": sorted(causes),
        "rises": rises,
        "observations": len(rows),
        "first_seen": to_iso(max(first.checked_ms, start)),
        "last_seen": to_iso(rows[-1].checked_ms),
        "coverage": round(coverage([o.checked_ms for o in rows], start, end), 4),
        "coverage_since_seen": round(coverage([o.checked_ms for o in rows], max(first.checked_ms, start), end), 4),
        "projects": [
            {"project": project, "percent": round(share, 3), "cost": round(project_cost[project], 4)}
            for project, share in sorted(projects.items(), key=lambda item: -item[1])
        ],
    }


def window_ends(windows: list[tuple[int, list[Obs]]]) -> list[int]:
    """When each window ended: at its reset, or at the start of the window that replaced it."""
    ends = [resets for resets, _ in windows]
    for index, (resets, rows) in enumerate(windows[:-1]):
        following, later = windows[index + 1]
        kind = WINDOWS[rows[0].window_id][0]
        replaced = max(following - MINUTES[kind] * MINUTE, rows[-1].checked_ms)
        if later[-1].checked_ms > rows[-1].checked_ms and replaced < resets - MATCH_MS:
            ends[index] = replaced
    return ends


def limit_shares(
    observations: Iterable[Obs],
    spend: Iterable[Spend],
    now_ms: int,
    since_ms: int = 0,
    synced: dict[str, dict[str, int]] | None = None,
    parts: dict[tuple[str, str, str], list] | None = None,
    grouped: dict[tuple[str, str, str], list[tuple[int, list[Obs]]]] | None = None,
) -> list[dict]:
    """Every window that ends at or after `since_ms`, per identity, kind and pool, oldest first. `synced`: identity ->
    environment -> when its spend was last read, 0 for never. `parts`, when given, gets the pieces of every rise per
    (identity, kind, pool), see share_window. `grouped`: group_windows(observations), when the caller has it."""
    spend = sorted(spend, key=lambda s: s.ms)
    times = [s.ms for s in spend]
    result = []
    for key, windows in sorted((grouped if grouped is not None else group_windows(observations)).items()):
        for (resets_ms, rows), end_ms in zip(windows, window_ends(windows), strict=True):
            if end_ms >= since_ms:
                known = (synced or {}).get(key[0], {})
                found = None if parts is None else parts.setdefault(key, [])
                result.append(share_window(key, resets_ms, end_ms, rows, spend, times, now_ms, known, found))
    return result


def read_observations(connection: sqlite3.Connection, since_ms: int) -> list[Obs]:
    rows = []
    cutoff = to_iso(since_ms - 7 * 24 * 60 * MINUTE)  # a weekly window that ends after since_ms began a week before
    for env, instance, window_id, used, resets_at, checked_at in connection.execute(
        "SELECT env, provider_instance_id, window_id, used_percent, resets_at, checked_at FROM limit_obs"
        " WHERE checked_at >= ?",
        (cutoff,),
    ):
        who = identity(env, instance)
        if who is None or window_id not in WINDOWS:
            continue
        rows.append(Obs(who, window_id, used, to_ms(resets_at) if resets_at else None, to_ms(checked_at)))
    return rows


def role(method: str | None, thread: str | None, task: str | None, file: str | None) -> str:
    """main: the task's own thread. subagent: a thread below it (subagent, delegate, fork), an agy subagent, or a
    Claude subagent transcript. none: a request without a thread."""
    if method == "native-subagent" or "/subagents/" in (file or "").replace("\\", "/"):
        return "subagent"
    if not thread:
        return "none"
    return "main" if not task or thread == task else "subagent"


def read_spend(connection: sqlite3.Connection, since_ms: int) -> list[Spend]:
    cutoff = to_iso(since_ms - 7 * 24 * 60 * MINUTE)
    columns = {row[1] for row in connection.execute("PRAGMA table_info(token_attribution)")}
    extra = "a.thread_id, a.task_thread_id, a.method, e.file" if "method" in columns else "NULL, NULL, NULL, NULL"
    return [
        Spend(to_ms(ts), account, model or "", project, cost, role(method, thread, task, file))
        for ts, account, model, project, cost, thread, task, method, file in connection.execute(
            f"SELECT e.ts, a.account, e.model, a.project_key, e.cost, {extra} FROM token_events e"
            " JOIN token_attribution a USING (env, provider, event_key) WHERE e.ts >= ?",
            (cutoff,),
        )
    ]
