"""Paths, time and the single-instance lock shared by all modules."""

from __future__ import annotations

import datetime as dt
import os
import sys
from contextlib import contextmanager
from pathlib import Path

ENV = "local"  # the shared modules can hold several computers in one database; this version has one
CACHE_KIB = 32 * 1024  # SQLite's page cache per connection
NAME = "agent-usage-stats"


class LockedError(Exception):
    """Another run holds the lock."""


def default_data_dir() -> Path:
    home = Path.home()
    if sys.platform == "win32":
        return Path(os.environ.get("LOCALAPPDATA") or home / "AppData" / "Local") / NAME
    if sys.platform == "darwin":
        return home / "Library" / "Application Support" / NAME
    return Path(os.environ.get("XDG_DATA_HOME") or home / ".local" / "share") / NAME


def utc_now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def iso(moment: dt.datetime) -> str:
    return moment.astimezone(dt.timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def log(message: str) -> None:
    """Details of a run, on stderr with `--verbose` only."""
    if log.verbose:
        print(message, file=sys.stderr, flush=True)


log.verbose = False


def _try_lock(handle) -> bool:
    try:
        if os.name == "nt":
            import msvcrt

            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    return True


@contextmanager
def single_instance(data_dir: Path):
    """Hold an OS lock on <data_dir>/collect.lock. The OS drops it when the process dies, so it never goes stale."""
    with open(data_dir / "collect.lock", "a+b") as handle:
        if not _try_lock(handle):
            raise LockedError
        yield
