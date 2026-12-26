"""The command line: collect and serve (without a command), `collect` once, or `demo`."""

from __future__ import annotations

import argparse
import sys
import tempfile
import threading
import traceback
import webbrowser
from pathlib import Path

from . import __version__, settings
from .collect import collect, database, record_failure
from .common import LockedError, default_data_dir, log
from .report import Reporter, empty_hint
from .server import ADDRESS, PORT, make_server
from .settings import Settings, SettingsError

EVERY_MINUTES = 15


def summary(status: dict) -> str:
    labels = {"t3": "T3 Code", "claude": "Claude Code", "codex": "Codex"}
    states = {"ok": "read", "missing": "not found", "failed": "FAILED", "unknown_format": "UNKNOWN FORMAT, not read"}
    found = []
    for name, label in labels.items():
        lines = sum(status[name].get("unread", {}).values())
        missed = f" ({lines} lines without usable token counts)" if lines else ""
        found.append(f"{label}: {states[status[name]['state']]}{missed}")
    return ", ".join(found)


def run_once(options: Settings, full: bool = True) -> bool:
    """One collection with a line about it. False when a source failed."""
    status = collect(options, full)
    print(f"Collected in {status['seconds']} s. {summary(status)}", flush=True)
    if all(status[name]["state"] == "missing" for name in ("t3", "claude", "codex")):
        print("Nothing was found in:", *(f"  {place}" for place in empty_hint(options)), sep="\n")
    return status["conserved"] and all(status[name]["state"] in ("ok", "missing") for name in ("t3", "claude", "codex"))


def attempt(options: Settings, full: bool = True) -> bool:
    """run_once() that survives every error. The files belong to other programs, so anything can be in them; the page
    keeps what it had and says that the collection failed."""
    if not database(options.data_dir).exists():
        print("Reading your files for the first time. This can take several minutes.", flush=True)
    try:
        return run_once(options, full)
    except LockedError:
        raise
    except Exception as error:  # noqa: BLE001 - see above
        print(f"The collection failed: {error!r}. `collect --verbose` shows where.", file=sys.stderr, flush=True)
        if log.verbose:
            traceback.print_exc()
        record_failure(options.data_dir, error)
        return False


def keep_collecting(options: Settings, minutes: float, stop: threading.Event) -> None:
    while not stop.wait(minutes * 60):
        try:
            attempt(options, full=False)
        except LockedError:
            continue  # another process is at it


def serve(options: Settings, port: int, open_browser: bool, every: float | None, demo: bool = False) -> int:
    """Until Ctrl+C. `every`: minutes between collections, None for none and the page as it is."""
    try:
        server = make_server(Reporter(options, demo), port)
    except OSError as error:
        print(f"Port {port} cannot be used ({error.strerror}). Choose another one with --port.", file=sys.stderr)
        return 1
    stop = threading.Event()
    try:
        if every:  # only now: a port that is taken must not come to light after minutes of reading
            first_collection(options)
            threading.Thread(target=keep_collecting, args=(options, every, stop), daemon=True).start()
        url = f"http://{ADDRESS}:{server.server_port}/"
        print(f"The page is at {url} (Ctrl+C to stop)", flush=True)
        if open_browser:
            webbrowser.open(url)
        try:
            server.serve_forever()
        except KeyboardInterrupt:  # the normal way to stop it
            pass
    finally:
        stop.set()
        server.server_close()
    return 0


def first_collection(options: Settings) -> None:
    try:
        attempt(options)
    except LockedError:
        print("Another run is collecting. The page shows what it has.", flush=True)


def run_demo(port: int, open_browser: bool) -> int:
    from . import demo

    with tempfile.TemporaryDirectory(prefix="agent-task-demo-", ignore_cleanup_errors=True) as folder:
        home = Path(folder)
        demo.build(home)
        options = settings.load(home / "data", home)
        run_once(options)
        return serve(options, port, open_browser, None, demo=True)


def port_number(text: str) -> int:
    if not text.isdecimal() or int(text) > 65535:
        raise argparse.ArgumentTypeError(f"{text!r} is not a number from 0 to 65535")
    return int(text)


def parser() -> argparse.ArgumentParser:
    top = argparse.ArgumentParser(
        prog="agent-task-time",
        description="Local statistics of T3 Code, Claude Code and Codex. Without a command: collect, show the page on"
        f" this computer, and collect again every {EVERY_MINUTES} minutes.",
    )
    top.add_argument("command", nargs="?", choices=("serve", "collect", "demo"), default="serve")
    top.add_argument("--port", type=port_number, default=PORT, help=f"port of the page (default {PORT})")
    top.add_argument("--open", action="store_true", help="open the page in the browser")
    top.add_argument("--data-dir", type=Path, help=f"where the results are kept (default {default_data_dir()})")
    top.add_argument("--verbose", action="store_true", help="print what each step did")
    top.add_argument("--version", action="version", version=__version__)
    return top


def main(arguments: list[str] | None = None) -> int:
    given = parser().parse_args(arguments)
    log.verbose = given.verbose
    try:
        return run(given)
    except KeyboardInterrupt:  # what was read so far stays, and the next run goes on from there
        print("Stopped.", file=sys.stderr)
        return 130


def run(given: argparse.Namespace) -> int:
    if given.command == "demo":
        return run_demo(given.port, given.open)
    try:
        options = settings.load(given.data_dir or default_data_dir())
    except SettingsError as error:
        print(error, file=sys.stderr)
        return 2
    if given.command == "collect":
        try:
            return 0 if attempt(options) else 1
        except LockedError:
            print("Another run is collecting.", file=sys.stderr)
            return 1
    return serve(options, given.port, given.open, EVERY_MINUTES)
