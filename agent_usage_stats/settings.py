"""Where the sources are, and the optional settings.json in the data folder.

    {
      "account_names": {"claudeAgent": "Work", "~/.claude-private": "Private"},
      "projects": {"~/code/old-name": "new-name"},
      "t3_dir": "~/.t3",
      "claude_dirs": ["~/.claude"],
      "codex_dirs": ["~/.codex"]
    }

Every key is optional. `account_names` takes a provider instance id of T3 Code or a config folder. `projects` puts a
folder, with everything below it, in the project of that name.
"""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

FILE = "settings.json"
KEYS = {"account_names": dict, "projects": dict, "t3_dir": str, "claude_dirs": list, "codex_dirs": list}


class SettingsError(ValueError):
    """settings.json cannot be used."""


@dataclass
class Settings:
    data_dir: Path
    home: Path
    t3_dir: Path
    claude_dirs: list[Path]
    codex_dirs: list[Path]
    account_names: dict[str, str] = field(default_factory=dict)
    projects: dict[str, str] = field(default_factory=dict)

    @property
    def t3_database(self) -> Path:
        return self.t3_dir / "userdata" / "statev2.sqlite"


def _read(path: Path) -> dict:
    try:
        document = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as error:
        raise SettingsError(f"{path}: {error}") from error
    if not isinstance(document, dict):
        raise SettingsError(f"{path}: not a JSON object")
    for key, value in document.items():
        if key not in KEYS:
            raise SettingsError(f"{path}: unknown setting {key!r}; known are {', '.join(KEYS)}")
        texts = value if KEYS[key] is list else value.values() if isinstance(value, dict) else [value]
        if not isinstance(value, KEYS[key]) or not all(isinstance(text, str) and text for text in texts):
            raise SettingsError(f"{path}: {key} has the wrong form")
    return document


def load(data_dir: Path, home: Path | None = None, environ: Mapping[str, str] = os.environ) -> Settings:
    """`home` other than None is a folder that stands in for the home folder (the demo and the tests)."""
    if home is not None:
        environ = {}
    home = home or Path.home()
    found = _read(data_dir / FILE)

    def path(text: str) -> Path:
        return home / text[2:] if text.startswith(("~/", "~\\")) else Path(text)

    claude = [path(text) for text in found.get("claude_dirs", ())]
    if not claude:
        claude = sorted(folder for folder in home.glob(".claude*") if folder.is_dir())
        claude += [Path(text) for text in environ.get("CLAUDE_CONFIG_DIR", "").split(",") if text]
        claude = claude or [home / ".claude"]  # so that a message can name the place
    codex = [path(text) for text in found.get("codex_dirs", ())]
    if not codex:
        codex = [Path(environ["CODEX_HOME"]) if environ.get("CODEX_HOME") else home / ".codex"]
    return Settings(
        data_dir=data_dir,
        home=home,
        t3_dir=path(found.get("t3_dir", "~/.t3")),
        claude_dirs=claude,
        codex_dirs=codex,
        account_names={
            str(path(name)) if name.startswith("~") else name: label
            for name, label in found.get("account_names", {}).items()
        },
        projects={str(path(folder)): name for folder, name in found.get("projects", {}).items()},
    )


_current: Settings | None = None


def use(settings: Settings) -> None:
    """The settings that accounts.py answers with. One process has one set."""
    global _current
    _current = settings


def current() -> Settings | None:
    return _current
