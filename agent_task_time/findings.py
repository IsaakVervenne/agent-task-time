"""Findings: where time and money went, and what to change.

`save` findings name something to change and the most it could save. That is an upper bound: what the cause costs now,
not what is certain to disappear. `use` findings only say where things went. A finding is ranked by its share of all
agent time or all cost in the view, whichever is larger, times a factor for how sure it is."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Iterable

from .facts import LONG_CONTEXT
from .timemodel import MY_RESPONSE, WAITING_ON_ME

CONFIDENCE = {"high": 1.0, "medium": 0.7, "low": 0.4}
MIN_SHARE = 0.005  # a smaller saving is not worth a line
LINE = f"{LONG_CONTEXT // 1000}K"


def money(value: float) -> str:
    return f"${value:,.0f}" if value >= 100 else f"${value:.2f}" if value >= 0.01 or not value else "<$0.01"


def compact(value: float) -> str:
    for size, unit in ((1e9, "B"), (1e6, "M"), (1e3, "K")):
        if value >= size:
            return f"{value / size:.1f}{unit}" if value < 10 * size else f"{value / size:,.0f}{unit}"
    return f"{value:.0f}"


def duration(seconds: float) -> str:
    if seconds < 60:
        return f"{seconds:.0f} s"
    return f"{seconds / 60:.0f} min" if seconds < 5400 else f"{seconds / 3600:.1f} h"


def percent(share: float) -> str:
    return f"{100 * share:.0f}%" if share >= 0.1 or not share else f"{100 * share:.1f}%"


def plural(count: float, one: str, many: str | None = None) -> str:
    return f"{count:,.0f} {one if round(count) == 1 else many or one + 's'}"


def listing(parts: Iterable[str]) -> str:
    parts = list(parts)
    return parts[0] if len(parts) == 1 else f"{', '.join(parts[:-1])} and {parts[-1]}" if parts else "nothing"


class Finding(dict):
    def __init__(self, name: str, kind: str, title: str, confidence: str, why: str, evidence: list[str], **size):
        """`size`: `seconds` and `cost` in the whole range, and `suggestion`."""
        super().__init__(id=name, kind=kind, title=title, confidence=confidence, why=why, evidence=evidence)
        self.update({"seconds": size.get("seconds"), "cost": size.get("cost"), "suggestion": size.get("suggestion")})


def _top_tasks(view, value: str, count: int = 3) -> list[tuple[str, dict]]:
    """(title, sums) of the tasks and sessions with most of a value."""
    rows = sorted(view.requests_by("work").items(), key=lambda item: -item[1][value])
    return [(view.work_title(work), row) for work, row in rows[:count] if row[value] > 0]


def long_context(view) -> Finding | None:
    row = view.usage
    if not row["long_cost"]:
        return None
    evidence = [
        f"{percent(row['long_requests'] / row['requests'])} of the requests had more than {LINE} tokens of context.",
        *(
            f"{title}: {money(r['long_cost'])}, {compact(r['context'] / r['requests'])} tokens of context on average."
            for title, r in _top_tasks(view, "long_cost")
        ),
    ]
    return Finding(
        "long_context",
        "save",
        f"Reading context above {LINE} tokens cost {money(row['long_cost'])}",
        "medium",
        "The reads are measured. A summary costs something too, and some of the context is needed.",
        evidence,
        cost=row["long_cost"],
        suggestion=f"Compact a long thread when a step is done, or go on in a new one with a short summary. Every request"
        f" reads the whole context again, so the part above {LINE} tokens is paid for each time.",
    )


def cache_rebuild(view) -> Finding | None:
    row = view.usage
    if not row["rebuilds"]:
        return None
    evidence = [
        f"{compact(row['rebuild_tokens'] / row['rebuilds'])} tokens each on average.",
        *(
            f"{title}: {plural(r['rebuilds'], 'time')}, {money(r['rebuild_cost'])}."
            for title, r in _top_tasks(view, "rebuild_cost")
        ),
    ]
    return Finding(
        "cache_rebuild",
        "save",
        f"After a pause the whole context was written to the cache again {plural(row['rebuilds'], 'time')},"
        f" for {money(row['rebuild_cost'])}",
        "medium",
        "Seen as a large cache write after a pause longer than the cache lives: 60 or 5 minutes, by the kind of the last"
        " write. Compacting before the pause costs something too.",
        evidence,
        cost=row["rebuild_cost"],
        suggestion="Compact a long thread before you leave it, or come back in a new thread with a short summary.",
    )


def unfinished(view) -> Finding | None:
    runs = [run for run in view.runs if run.status in ("failed", "interrupted", "cancelled")]
    if not runs:
        return None
    statuses: dict[str, int] = defaultdict(int)
    reasons: dict[str, int] = defaultdict(int)
    for run in runs:
        statuses[run.status] += 1
    for _day, _project, reason in view.errors:
        reasons[reason] += 1
    seconds, cost = sum(run.seconds for run in runs), view.usage["cost_unfinished"]
    evidence = [
        f"{listing(f'{count} {status}' for status, count in statuses.items())}: {duration(seconds)} of work and {money(cost)}."
    ]
    if reasons:
        named = sorted(reasons.items(), key=lambda item: -item[1])
        evidence.append(f"Errors by reason: {listing(f'{name.replace(chr(95), chr(32))} {n}' for name, n in named)}.")
    on_limit = reasons.get("usage_limit", 0) >= 0.5 * len(runs)
    return Finding(
        "unfinished",
        "save",
        f"{plural(len(runs), 'run')} did not finish",
        "medium",
        "The runs are counted. Part of their work was often kept, and a run that you stopped on purpose is in it too.",
        evidence,
        seconds=seconds,
        cost=cost,
        suggestion="Look at the limits before you start several agents: most of these runs hit one."
        if on_limit
        else "Open these runs and look for one common cause. Stop a run early when its task was described wrongly.",
    )


def serial_subagents(view) -> Finding | None:
    alone, together = sum(w.alone_s for w in view.waits), sum(w.together_s for w in view.waits)
    if alone + together < 600 or not alone:
        return None
    tasks: dict[str, float] = defaultdict(float)
    for wait in view.waits:
        tasks[wait.root] += wait.alone_s
    most = sorted(tasks.items(), key=lambda item: -item[1])[:3]
    return Finding(
        "serial_subagents",
        "save",
        f"Main threads waited {duration(alone)} while only one subagent was at work",
        "low",
        "The waiting is measured. Whether the work could have run side by side is not recorded; two at a time would save"
        " half, and that is the size given here.",
        [
            (
                f"All waiting for subagents: {duration(alone + together)}, of which"
                f" {percent(alone / (alone + together))} with one at work."
            ),
            *(f"{view.facts.task_title(root)}: {duration(seconds)}." for root, seconds in most if seconds >= 60),
        ],
        seconds=alone / 2,
        suggestion="Start subagents together when they do not need each other's result.",
    )


def waiting_on_you(view) -> Finding | None:
    seconds = view.categories.get(WAITING_ON_ME, 0)
    if seconds < 300:
        return None
    return Finding(
        "waiting_on_you",
        "save",
        f"Running agents waited {duration(seconds)} for your answer to a question or approval",
        "medium",
        "The open questions are measured. Some of them needed you.",
        [f"Between runs, until your next message: {duration(view.categories.get(MY_RESPONSE, 0))}. Not counted here."],
        seconds=seconds,
        suggestion="Let agents continue with the option they recommend and collect their questions for the end, except"
        " before something that cannot be undone.",
    )


def poll_loops(view) -> Finding | None:
    requests = view.usage["requests"]
    if len(view.loops) < 3 or not requests:
        return None
    each = view.usage["cost"] / requests
    seconds = sum(loop.seconds for loop in view.loops)
    return Finding(
        "poll_loops",
        "save",
        f"Agents ran {plural(len(view.loops), 'shell command')} to wait for something (`sleep`, `tail -f`)",
        "medium",
        "The commands are counted. The cost is the average cost of a request times their number.",
        [
            f"{duration(seconds)} together, {duration(seconds / len(view.loops))} each.",
            f"Each one needs at least one more request with the whole context: {money(each)} on average.",
        ],
        cost=len(view.loops) * each,
        suggestion="Let the agent start slow commands in the background and end its turn. It is woken when they are done.",
    )


def subagent_cost(view) -> Finding | None:
    roles = view.requests_by("role")
    if not (sub := roles.get("subagent")) or not sub["cost"]:
        return None
    models: dict[str, float] = defaultdict(float)
    for key, row in view.requests_by("role", "model").items():
        if key[0] == "subagent":
            models[key[1]] += row["cost"]
    ranked = sorted(models.items(), key=lambda item: -item[1])
    return Finding(
        "subagent_cost",
        "use",
        f"Subagents used {percent(sub['cost'] / view.usage['cost'])} of the cost",
        "high",
        "Every request belongs to a main thread, a subagent or a session without a thread.",
        [f"On {model}: {money(cost)}, {percent(cost / sub['cost'])} of it." for model, cost in ranked[:3]],
        cost=sub["cost"],
        suggestion=None,
    )


def cost_parts(view) -> Finding | None:
    row = view.usage
    names = {
        "cost_read": "reading context from the cache",
        "cost_write": "writing new context to the cache",
        "cost_output": "output, with the thinking",
        "cost_input": "input that was not cached",
    }
    known = sum(row[name] for name in names)
    if not known:
        return None
    parts = sorted(((label, row[name]) for name, label in names.items()), key=lambda item: -item[1])
    return Finding(
        "cost_parts",
        "use",
        f"{percent(parts[0][1] / known)} of the cost is {parts[0][0]}",
        "high",
        "The tokens of each request times the list price of that kind.",
        [f"{label[0].upper()}{label[1:]}: {money(cost)}, {percent(cost / known)}." for label, cost in parts],
        cost=parts[0][1],
        suggestion=None,
    )


def costliest_tasks(view) -> Finding | None:
    rows = _top_tasks(view, "cost", 5)
    total = view.usage["cost"]
    count = len(view.requests_by("work"))
    if count < 6 or not total:
        return None
    cost = sum(row["cost"] for _, row in rows)
    return Finding(
        "costliest_tasks",
        "use",
        f"The 5 costliest of {count} tasks and sessions used {percent(cost / total)} of the cost",
        "high",
        "Every request is counted once, with the task of its thread.",
        [f"{title}: {money(row['cost'])}, {plural(row['requests'], 'request')}." for title, row in rows],
        cost=cost,
        suggestion=None,
    )


RULES: tuple[Callable, ...] = (
    long_context,
    cache_rebuild,
    unfinished,
    serial_subagents,
    waiting_on_you,
    poll_loops,
    subagent_cost,
    cost_parts,
    costliest_tasks,
)


def findings(view) -> list[Finding]:
    """Savings first, then where things went, each with the largest first."""
    found = []
    for rule in RULES:
        if not (item := rule(view)):
            continue
        shares = [
            (item["seconds"] or 0) / view.agent_s if view.agent_s else 0,
            (item["cost"] or 0) / view.usage["cost"] if view.usage["cost"] else 0,
        ]
        item["share"] = round(max(shares), 4)
        if item["kind"] == "use" or item["share"] >= MIN_SHARE:
            found.append(item)
    return sorted(found, key=lambda f: (f["kind"] != "save", -f["share"] * CONFIDENCE[f["confidence"]]))
