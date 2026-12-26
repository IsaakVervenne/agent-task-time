"""API-equivalent cost from T3's copy of the LiteLLM price table (usage-model-rates.json).

A model without a rate stays unpriced (cost NULL) and is logged; it is never free. Rows keep the price of the day they
were read: only rows without a cost are priced, so a later rate change does not rewrite history.
"""

from __future__ import annotations

import datetime as dt
import json
import re
import sqlite3
from collections import Counter
from pathlib import Path

from .common import iso, log
from .host_config import ECHOED_CLAUDE_MODEL
from .tokens import COLUMNS, Event

NAME = "usage-model-rates.json"
# Names the sources use -> names in the table.
ALIASES = {
    "gemini-4-neon": "gemini/gemini-4-neon",
    "gemini-4-hydrogen": "gemini/gemini-4-hydrogen",
    # agy's variants of one model: `-n` has the same upstream model number as gemini-3.8-flash, `-tiered` has its own.
    "gemini-3.8-flash-n": "gemini-3.8-flash",
    "gemini-3.8-flash-tiered": "gemini-3.8-flash",
}
PREFIXES = ("", "anthropic/", "openai/", "gemini/", "deepseek/")
VARIANT = re.compile(r"\[[^\]]*\]$")  # claude-opus-5-5[1m]
EFFORT = re.compile(r"-(?:minimal|low|medium|high|xhigh|max|thinking)$")
TIER = re.compile(r"input_cost_per_token_above_(\d+)k_tokens")
COST_FIELDS = {
    "input": "input_cost_per_token",
    "output": "output_cost_per_token",
    "cache_read": "cache_read_input_token_cost",
    "cache_write_5m": "cache_creation_input_token_cost",
    "cache_write_1h": "cache_creation_input_token_cost_above_1hr",
}


class Rates:
    def __init__(self, document: dict, mtime: str):
        self.document, self.mtime = document, mtime

    def find(self, model: str) -> str | None:
        """The key of a model in the price table. The name as given wins over the name without its effort suffix."""
        name = VARIANT.sub("", model.strip().lower())
        for base in (name, EFFORT.sub("", name)):
            base = ALIASES.get(base, base)
            for prefix in PREFIXES:
                rate = self.document.get(prefix + base)
                if isinstance(rate, dict) and "input_cost_per_token" in rate and "output_cost_per_token" in rate:
                    return prefix + base
        return None


def load_rates(path: Path) -> Rates | None:
    try:
        document = dict(json.loads(path.read_bytes())["document"])
        mtime = iso(dt.datetime.fromtimestamp(path.stat().st_mtime, dt.timezone.utc))
    except (OSError, ValueError, KeyError, TypeError) as error:
        log(f"no prices from {path}: {error!r}")
        return None
    return Rates(document, mtime)


def rates_for(rate: dict, prompt_tokens: int) -> tuple[dict[str, float], str]:
    """Price per token of each field, and the name of the context tier. The whole request pays the tier's price."""
    prices = {name: rate.get(field) for name, field in COST_FIELDS.items()}
    # As T3 does: what the table does not list costs the same as the next simpler kind.
    for name, fallback in (("cache_read", "input"), ("cache_write_5m", "input"), ("cache_write_1h", "cache_write_5m")):
        if prices[name] is None:
            prices[name] = prices[fallback]
    thresholds = [int(match[1]) for field in rate if (match := TIER.fullmatch(field))]
    reached = [threshold for threshold in thresholds if prompt_tokens > threshold * 1000]
    if not reached:
        return prices, ""
    tier = f"above_{max(reached)}k_tokens"
    factor = rate[f"{COST_FIELDS['input']}_{tier}"] / prices["input"] if prices["input"] else 1
    tiered = {
        name: prices[name] * factor if (price := rate.get(f"{field}_{tier}")) is None else price
        for name, field in COST_FIELDS.items()
    }
    return tiered, f"#{tier}"


def rate_model(event: Event, provider: str) -> str | None:
    """Another provider can answer Claude Code under Claude names; only Anthropic's message ids start with `msg_`."""
    if provider == "claude" and event.model and event.model.startswith("claude"):
        return event.model if event.event_key.startswith("msg_") else ECHOED_CLAUDE_MODEL
    return event.model


def price(event: Event, provider: str, rates: Rates) -> tuple[float, str] | None:
    """(cost in USD, rate key), or None when there is no rate."""
    model = rate_model(event, provider)
    key = rates.find(model) if model and event.speed == "standard" else None
    if key is None:
        return None
    prompt = event.input + event.cache_read + event.cache_write_5m + event.cache_write_1h
    prices, tier = rates_for(rates.document[key], prompt)
    return sum(getattr(event, name) * prices[name] for name in COST_FIELDS), key + tier


def price_events(connection: sqlite3.Connection, env: str, rates: Rates | None) -> None:
    """Price every row of this environment that has no cost yet, and log what stays unpriced."""
    unpriced: Counter = Counter()
    tokens: Counter = Counter()
    updates = []
    rows = connection.execute(
        f"SELECT rowid, provider, {COLUMNS} FROM token_events WHERE env = ? AND cost IS NULL", (env,)
    )
    for rowid, provider, *fields in rows:
        event = Event(*fields)
        result = price(event, provider, rates) if rates else None
        if result:
            updates.append((*result, rates.mtime, rowid))
        else:
            name = (provider, event.model or "(no model name)", event.speed)
            unpriced[name] += 1
            tokens[name] += event.tokens
    with connection:
        connection.executemany(
            "UPDATE token_events SET cost = ?, rate_key = ?, rates_mtime = ? WHERE rowid = ?", updates
        )
    log(f"pricing: {len(updates)} rows priced, {sum(unpriced.values())} unpriced")
    for name, rows_without in sorted(unpriced.items()):
        log(f"  unpriced: {' '.join(name)}: {rows_without} rows, {tokens[name]} tokens")
