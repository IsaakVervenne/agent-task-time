"""The name of an account: from settings.json, else made from the provider instance or the config folder."""

from __future__ import annotations

import re

from . import settings
from .common import ENV

DRIVERS = {"claudeagent": "Claude", "claude": "Claude", "codex": "Codex", "antigravity": "Antigravity"}


def _name(text: str) -> str:
    """`claudeAgent_work` and `.claude-work` are both `Claude work`: T3 Code and Claude Code then share one account."""
    base, _, rest = re.sub(r"[-_]+", " ", text.lstrip(".")).partition(" ")
    return f"{DRIVERS.get(base.lower(), base)} {rest}".strip()


def identity(env: str, provider_instance_id: str) -> str | None:
    names = current.account_names if (current := settings.current()) else {}
    return names.get(provider_instance_id) or _name(provider_instance_id)


def folder_account(config_dir: str) -> str | None:
    """The account of a config folder in which no T3 Code thread ever ran."""
    names = current.account_names if (current := settings.current()) else {}
    return names.get(config_dir) or _name(re.split(r"[\\/]", config_dir)[-1]) or None


def load_accounts() -> dict[str, dict[str, str]]:
    """The private tool lists its accounts per computer here. Without a list, names sort by the alphabet."""
    return {}


def load_aliases() -> list[dict[str, str]]:
    projects = current.projects if (current := settings.current()) else {}
    return [{"env": ENV, "path": path, "project_key": key} for path, key in projects.items()]
