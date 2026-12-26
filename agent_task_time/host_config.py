"""Values that depend on the machine, for the modules that are shared with the private tool this project began as.

Here they are all neutral. Settings of a user are in settings.py."""

from __future__ import annotations

import re

# Commands that run tests on another machine. None are known here, so this matches nothing.
REMOTE_WRAPPER = re.compile(r"(?!)")
EXTRA_T3_INDEXES = ""
# The real model of a provider that answers Claude Code under Claude names. Unknown here: such requests stay unpriced.
ECHOED_CLAUDE_MODEL: str | None = None
# Unmatched share that flags a limit window, per account; the default is limit_share.FLAG_DEFAULT_PCT.
FLAG_PCT: dict[str, float] = {}
# More folders with limit readings, below the home folder.
EXTRA_LIMIT_SOURCES: dict[str, str] = {}
# T3 Code leaves `pullRequests` out of a thread that was imported from another computer. Such a thread has none.
THREADS_MAY_LACK_PULL_REQUESTS = True
# A command with `sleep` or `tail -f` is waiting only when the rest of it just looks (timemodel.LOOKS).
ONLY_PURE_WAITS = True
