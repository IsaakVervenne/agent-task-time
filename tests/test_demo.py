"""The whole tool on the invented data, in a process of its own that may not open a connection or touch the home."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from .helpers import ROOT

# Every connection, name lookup and bind of the process is reported by Python itself.
PROGRAM = """
import hashlib, json, sys
from pathlib import Path

used = []
sys.addaudithook(lambda name, _: used.append(name) if name.startswith(("socket.", "urllib.", "http.client")) else None)

from agent_usage_stats import demo, settings
from agent_usage_stats.collect import collect
from agent_usage_stats.report import Reporter

home, data = Path(sys.argv[1]), Path(sys.argv[2])
demo.build(home)


def state():
    return {
        str(path.relative_to(home)): [path.stat().st_mtime_ns, hashlib.sha256(path.read_bytes()).hexdigest()]
        for path in home.rglob("*") if path.is_file()
    }


before = state()
options = settings.load(data, home)
status = [collect(options), collect(options, full=False)]
reports = {days: Reporter(options, True).document(days) for days in (1, 7, 30, 90)}
print(json.dumps({"status": status, "reports": reports, "sockets": used, "same": before == state()}))
"""


class DemoTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
            home, cls.data = Path(folder) / "home", Path(folder) / "data"
            home.mkdir()
            done = subprocess.run(
                [sys.executable, "-c", PROGRAM, home, cls.data],
                capture_output=True,
                text=True,
                encoding="utf-8",
                cwd=ROOT,
                env={**os.environ, "PYTHONIOENCODING": "utf-8"},
                check=False,
            )
            cls.mode = cls.data.joinpath("stats.sqlite").stat().st_mode if done.returncode == 0 else 0
        if done.returncode:
            raise AssertionError(done.stderr)
        cls.found = json.loads(done.stdout)

    def test_no_connection_is_opened(self):
        self.assertEqual(self.found["sockets"], [])

    def test_the_sources_are_not_changed(self):
        self.assertTrue(self.found["same"])

    @unittest.skipIf(os.name == "nt", "Windows has no such permissions")
    def test_the_results_are_only_for_this_user(self):
        self.assertEqual(self.mode & 0o077, 0)

    def test_every_source_is_read(self):
        for status in self.found["status"]:
            self.assertEqual([status[name]["state"] for name in ("t3", "claude", "codex")], ["ok"] * 3)
            self.assertTrue(status["conserved"])

    def test_the_sums_agree(self):
        for days, report in self.found["reports"].items():
            with self.subTest(days=days):
                totals = report["totals"]
                self.assertGreater(totals["agent_s"], 0)
                self.assertEqual(totals["unpriced"], 0)
                for table in ("daily", "projects", "models", "token_kinds"):
                    self.assertEqual(sum(row["tokens"] for row in report[table]), totals["tokens"], table)
                    self.assertAlmostEqual(sum(row["cost"] for row in report[table]), totals["cost"], 1, table)
                for table in ("daily", "projects"):
                    self.assertAlmostEqual(sum(r["agent_s"] for r in report[table]), totals["agent_s"], delta=50)
                self.assertAlmostEqual(sum(r["seconds"] for r in report["time_parts"]), totals["agent_s"], delta=10)

    def test_every_view_has_something_to_show(self):
        report = self.found["reports"]["30"]
        self.assertGreater(len(report["tasks"]), 20)
        self.assertGreater(len(report["sessions"]), 3)
        self.assertGreater(len(report["limits"]["ended"]), 10)
        ids = {item["id"] for item in report["findings"]}
        self.assertGreaterEqual(ids, {"long_context", "cache_rebuild", "serial_subagents", "unfinished", "poll_loops"})
        self.assertEqual(report["notices"][0]["title"], "Demo")

    def test_a_limit_is_explained(self):
        for window in self.found["reports"]["90"]["limits"]["ended"]:
            known = sum(part["percent"] for part in window["projects"]) + window["unseen"] + window["unmatched"]
            self.assertAlmostEqual(known, window["used"], delta=0.6)


if __name__ == "__main__":
    unittest.main()
