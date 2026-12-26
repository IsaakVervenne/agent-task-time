"""The page on 127.0.0.1. It gives out four files of the package and the report, only to this computer.

A website that you visit could point its own host name at 127.0.0.1 (DNS rebinding) and then read the page as if it
were its own. So a request must carry the name that the page is served under."""

from __future__ import annotations

import json
import os
import threading
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from .common import log
from .report import RANGES, Reporter

ADDRESS = "127.0.0.1"
PORT = 8790
SITE = Path(__file__).with_name("site")
FILES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
    "/icon.svg": ("icon.svg", "image/svg+xml"),
}
REPORT = "/api/report"
HEADERS = {
    "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self';"
    " connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
    "Cross-Origin-Opener-Policy": "same-origin",
    "Cross-Origin-Resource-Policy": "same-origin",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version, sys_version = "agent-task-time", ""
    timeout = 30
    reporter: Reporter
    lock: threading.Lock

    def _allowed(self) -> bool:
        port = self.server.server_port
        names = {f"{name}:{port}" for name in ("127.0.0.1", "localhost")}
        hosts = self.headers.get_all("Host") or []
        return len(hosts) == 1 and hosts[0].lower() in names

    def do_GET(self) -> None:
        url = urlsplit(self.path)
        if not self._allowed():
            self._text(HTTPStatus.FORBIDDEN, "Open this page as http://127.0.0.1 or http://localhost.")
        elif url.path == REPORT:
            self._report(parse_qs(url.query))
        elif url.path in FILES:
            name, kind = FILES[url.path]
            self._answer(HTTPStatus.OK, kind, (SITE / name).read_bytes())
        else:
            self._text(HTTPStatus.NOT_FOUND, "Not found")

    do_HEAD = do_GET

    def _report(self, query: dict[str, list[str]]) -> None:
        days = query.get("days", ["7"])[0]
        if days not in map(str, RANGES):
            self._text(HTTPStatus.BAD_REQUEST, f"days must be one of {', '.join(map(str, RANGES))}")
            return
        try:
            with self.lock:  # the facts are read once, not once per request
                document = self.reporter.document(int(days), query.get("project", [None])[0])
        except Exception as error:  # noqa: BLE001 - the page must hear that it failed; the terminal gets the reason
            print(f"The report could not be made: {error!r}", flush=True)
            self._text(HTTPStatus.INTERNAL_SERVER_ERROR, "The report could not be made. See the terminal.")
            return
        text = json.dumps(document, ensure_ascii=False, separators=(",", ":"))
        self._answer(HTTPStatus.OK, "application/json; charset=utf-8", text.encode())

    def send_error(self, code: int, message: str | None = None, explain: str | None = None) -> None:
        """Also for what http.server refuses itself, so that every answer has the headers above."""
        self.close_connection = True  # a body that was sent along is not read
        self._text(HTTPStatus(code), HTTPStatus(code).phrase)

    def _text(self, status: HTTPStatus, text: str) -> None:
        self._answer(status, "text/plain; charset=utf-8", f"{text}\n".encode())

    def _answer(self, status: HTTPStatus, kind: str, content: bytes) -> None:
        self.send_response(status)
        for name, value in {**HEADERS, "Content-Type": kind, "Content-Length": str(len(content))}.items():
            self.send_header(name, value)
        if self.close_connection:
            self.send_header("Connection", "close")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(content)

    def log_message(self, format: str, *args: object) -> None:
        # A request that was cut off or is no HTTP has no command or path yet.
        command, path = getattr(self, "command", None) or "-", getattr(self, "path", "-")
        log(f"{command} {path} {args[1] if len(args) > 1 else ''}")


class Server(ThreadingHTTPServer):
    daemon_threads = True
    # On Windows this option would let a second server take the port of the first one.
    allow_reuse_address = os.name != "nt"


def make_server(reporter: Reporter, port: int = PORT) -> Server:
    handler = type("PageHandler", (Handler,), {"reporter": reporter, "lock": threading.Lock()})
    return Server((ADDRESS, port), handler)
