"""The server gives its files and the report, only on 127.0.0.1 and only under its own name."""

import http.client
import json
import re
import socket
import threading
import unittest

from agent_task_time.report import Reporter
from agent_task_time.server import FILES, SITE, make_server

from .helpers import HomeTest, claude_line


class ServerTest(HomeTest):
    def setUp(self):
        super().setUp()
        self.write(".claude/projects/x/s1.jsonl", [claude_line("1")])
        self.collect()
        self.server = make_server(Reporter(self.options), 0)
        self.addCleanup(self.server.server_close)
        thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        self.addCleanup(self.server.shutdown)

    def ask(self, path, method="GET", host=None, body=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=10)
        self.addCleanup(connection.close)
        headers = {"Host": host} if host else {}
        connection.request(method, path, body=body, headers=headers)
        answer = connection.getresponse()
        return answer.status, answer.headers, answer.read()

    def test_it_only_listens_on_this_computer(self):
        self.assertEqual(self.server.server_address[0], "127.0.0.1")

    def test_files_and_report(self):
        for path in FILES:
            status, headers, content = self.ask(path)
            self.assertEqual((status, content), (200, (SITE / FILES[path][0]).read_bytes()), path)
            self.assertIn("default-src 'none'", headers["Content-Security-Policy"])
            self.assertNotIn("Access-Control-Allow-Origin", headers)
        status, _, content = self.ask("/api/report?days=30")
        self.assertEqual((status, json.loads(content)["days"]), (200, 30))
        self.assertEqual(self.ask("/api/report", "HEAD")[2], b"")

    def test_another_host_name_is_refused(self):
        port = self.server.server_port
        for host in (
            "evil.example",
            f"evil.example:{port}",
            "127.0.0.1",
            f"127.0.0.1.evil.example:{port}",
            "localhost:1",
        ):
            for path in ("/", "/api/report"):
                with self.subTest(host=host, path=path):
                    self.assertEqual(self.ask(path, host=host)[0], 403)
        self.assertEqual(self.ask("/api/report", host=f"localhost:{port}")[0], 200)

    def test_everything_else_is_refused(self):
        for path, expected in (
            ("/../settings.json", 404),
            ("/%2e%2e/server.py", 404),
            ("/app.js/", 404),
            ("/api/report?days=8", 400),
            ("/api/report?days=x", 400),
        ):
            with self.subTest(path=path):
                self.assertEqual(self.ask(path)[0], expected)
        self.assertEqual(self.ask("/api/report", "POST", body=b"x")[0], 501)

    def test_what_is_no_http_gives_no_error(self):
        errors = []
        self.server.handle_error = lambda *_: errors.append(True)
        self.server.RequestHandlerClass.timeout = 0.2
        for sent in (b"\x16\x03\x01\x02\x00\x01\n", b"GET\r\n\r\n", b"GET / HTTP/9\r\n\r\n", b""):
            with self.subTest(sent=sent), socket.create_connection(self.server.server_address, timeout=10) as client:
                client.sendall(sent)
                while client.recv(4096):
                    pass
        self.assertEqual(errors, [])

    def test_the_page_only_loads_its_own_files(self):
        for name in ("index.html", "app.js", "style.css"):
            text = (SITE / name).read_text(encoding="utf-8")
            links = set(re.findall(r"(?:https?:)?//[\w.-]+\.\w+[^\s\"'`]*", text))
            self.assertEqual(links - {"http://www.w3.org/2000/svg"}, set(), name)
            self.assertNotIn("innerHTML", text)


if __name__ == "__main__":
    unittest.main()
