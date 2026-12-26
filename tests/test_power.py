"""Standby from Windows' event log: which stretches count, and what stays when the log rolls over."""

import contextlib
import io
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from xml.etree import ElementTree

from agent_usage_stats import power
from agent_usage_stats.t3db import SCHEMA

EVENT = (
    "<Event xmlns='http://schemas.microsoft.com/win/2004/08/events/event'><System><Provider Name='{provider}'/>"
    "<EventID>{number}</EventID><TimeCreated SystemTime='{time}'/><Computer>private</Computer></System>"
    "<EventData>{data}</EventData></Event>"
)


def at(clock, day=10):
    return f"2030-01-{day:02}T{clock}:00.000Z"


def wake(clock, slept_s, **extra):
    return {"time": at(clock), "id": 507, "SleepDurationInUs": str(slept_s * 1_000_000), **extra}


class SpansTest(unittest.TestCase):
    def spans(self, *events):
        return [(power._iso(start), power._iso(end), kind) for start, end, kind in power.standby_spans(list(events))]

    def test_only_the_sleep_phase_of_a_modern_standby_session(self):
        event = wake("12:00", 3600, DurationInUs=str(2 * 3600 * 1_000_000))  # the screen was off for an hour before
        self.assertEqual(self.spans(event), [(at("11:00"), at("12:00"), "standby")])
        self.assertEqual(self.spans(wake("12:00", 0, DurationInUs="9000000")), [])

    def test_without_phases_the_whole_session_counts(self):
        event = {"time": at("12:00"), "id": 507, "DurationInUs": str(600 * 1_000_000)}
        self.assertEqual(self.spans(event), [(at("11:50"), at("12:00"), "standby")])

    def test_sessions_that_follow_each_other_are_one_stretch(self):
        found = self.spans(wake("13:00", 3600), wake("12:00", 3600), wake("12:30", 1200))
        self.assertEqual(found, [(at("11:00"), at("13:00"), "standby")])

    def test_hibernation_and_shutdown(self):
        hibernated = {
            "time": at("09:01"),
            "id": 1,
            "SleepTime": at("01:00"),
            "WakeTime": "2030-01-10T09:00:00.1234567Z",
        }
        found = self.spans(hibernated, {"time": at("10:00"), "id": 13}, {"time": at("10:05"), "id": 12})
        self.assertEqual(found[0], (at("01:00"), "2030-01-10T09:00:00.123Z", "sleep"))
        self.assertEqual(found[1:], [(at("10:00"), at("10:05"), "off")])

    def test_a_start_without_a_shutdown_is_a_crash_and_removes_nothing(self):
        events = [{"time": at(clock), "id": number} for clock, number in (("10:00", 13), ("10:05", 12), ("15:00", 12))]
        self.assertEqual(self.spans(*events), [(at("10:00"), at("10:05"), "off")])


class EventsTest(unittest.TestCase):
    def test_only_the_fields_that_are_needed(self):
        data = "<Data Name='SleepDurationInUs'>5</Data><Data Name='DurationInUs'>6</Data><Data Name='Reason'>7</Data>"
        row = {"provider": "Microsoft-Windows-Kernel-Power", "time": "2030-01-10T12:00:00.1234567Z"}
        text = EVENT.format(**row, number=507, data=data)
        [event] = power.parse_events(ElementTree.fromstring(f"<events>{text}</events>"))
        self.assertEqual(event, {**row, "id": 507, "SleepDurationInUs": "5", "DurationInUs": "6"})

    @unittest.skipUnless(sys.platform == "win32", "reads the event log of Windows")
    def test_the_log_of_this_machine(self):
        document = power.read_events()
        self.assertLess(document["from"], document["read_at"])
        self.assertTrue(document["events"])
        power.standby_spans(document["events"])


class StoreTest(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.executescript(SCHEMA)

    def store(self, first, read_at, *events):
        power.store_standby(self.db, "here", {"from": first, "read_at": read_at, "events": list(events)})
        return [row[:2] for row in self.db.execute("SELECT started_at, ended_at FROM host_standby ORDER BY 1")]

    def state(self):
        return dict(self.db.execute("SELECT key, value FROM t3_state"))

    def test_the_log_rolls_over(self):
        first, second, third = wake("05:00", 3600), wake("06:00", 3600), wake("12:00", 600)
        self.store(at("00:00"), at("07:00"), first, second)  # 04:00 to 06:00 is one stretch
        found = self.store(at("05:30"), at("13:00"), second, third)  # the first event is gone from the log
        self.assertEqual(found, [(at("04:00"), at("06:00")), (at("11:50"), at("12:00"))])
        self.assertEqual(self.state()["standby_from"], at("00:00"))
        self.assertEqual(self.store(at("08:00"), at("14:00"), third), found)  # older rows stay
        self.assertEqual(self.store(at("08:00"), at("14:00"), third), found)

    def test_a_hole_between_two_reads_moves_the_start(self):
        self.store(at("00:00", 1), at("07:00", 1))
        self.store(at("00:00", 5), at("07:00", 6))
        self.assertEqual(self.state()["standby_from"], at("00:00", 5))

    def test_cut_and_overlap(self):
        self.store(at("00:00"), at("23:00"), wake("02:00", 3600), wake("04:00", 3600))
        standby = power.Standby(self.db, "here")
        self.assertEqual(standby.overlap(power._ms(at("01:30")), power._ms(at("03:30"))), 3600_000)
        left = standby.cut(power._ms(at("00:00")), power._ms(at("05:00")))
        expected = [(at("00:00"), at("01:00")), (at("02:00"), at("03:00")), (at("04:00"), at("05:00"))]
        self.assertEqual([(power._iso(start), power._iso(end)) for start, end in left], expected)
        self.assertEqual(list(standby.cut(power._ms(at("01:10")), power._ms(at("01:50")))), [])
        self.assertEqual(power.Standby(self.db, "elsewhere").spans, [])

    def test_a_document_that_cannot_be_read_changes_nothing(self):
        with tempfile.TemporaryDirectory() as folder, contextlib.redirect_stderr(io.StringIO()):
            data = Path(folder)
            path = data / "power-events.json"
            self.assertEqual(power.collect_standby("here", data, path), 0)  # not in the bundle yet
            for text in ("{", "{}", json.dumps({"from": "x", "read_at": "y", "events": []})):
                path.write_text(text)
                self.assertEqual(power.collect_standby("here", data, path), 1)


if __name__ == "__main__":
    unittest.main()
