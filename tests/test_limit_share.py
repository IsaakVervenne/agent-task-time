import unittest

from agent_usage_stats.limit_share import Obs, Spend, coverage, group_windows, limit_shares
from agent_usage_stats.timemodel import to_ms

T0 = to_ms("2030-01-01T10:00:00Z")  # a 5-hour window from 10:00 to 15:00
END = T0 + 300 * 60_000


def at(minutes: float) -> int:
    return T0 + int(minutes * 60_000)


def obs(who, minutes, used, resets=END, window="five_hour"):
    return Obs(who, window, used, resets, at(minutes))


def spend(who, minutes, project, cost, model="claude-opus-5-5"):
    return Spend(at(minutes), who, model, project, cost)


class LimitShareTest(unittest.TestCase):
    def window(self, observations, spending, now=None, **match):
        windows = limit_shares(observations, spending, now or END + 60_000)
        found = [w for w in windows if all(w[k] == v for k, v in match.items())]
        self.assertEqual(len(found), 1, windows)
        return found[0]

    def test_rise_is_split_by_cost_since_the_previous_change(self):
        rows = [obs("first", 5, 0), obs("first", 10, 0), obs("first", 15, 4), obs("first", 20, 4), obs("first", 25, 10)]
        # 10:00-10:15 spend: a 3, b 1 -> the 4 % go 3:1. 10:15-10:25: only b -> the 6 % go to b.
        spending = [spend("first", 2, "a", 3.0), spend("first", 12, "b", 1.0), spend("first", 22, "b", 2.0)]
        spending.append(spend("second", 22, "a", 50.0))  # another account never counts
        window = self.window(rows, spending, identity="first")
        shares = {p["project"]: p["percent"] for p in window["projects"]}
        self.assertEqual(shares, {"a": 3.0, "b": 7.0})
        self.assertEqual((window["observed"], window["unobserved"], window["unmatched"]), (10, 0, 0))
        self.assertFalse(window["flagged"])

    def test_known_unmatched_rise_is_flagged(self):
        rows = [obs("first", 5, 0), obs("first", 10, 3), obs("first", 15, 8)]
        spending = [spend("first", 7, "a", 1.0)]  # the rise to 8 % in 10:10-10:15 has no spend
        window = self.window(rows, spending, identity="first")
        self.assertEqual(window["unmatched"], 5)
        self.assertTrue(window["flagged"])
        self.assertEqual(window["causes"], [])

    def test_unmatched_causes_are_named(self):
        rows = [obs("first", 5, 0), obs("first", 40, 4)]  # 35 min without a sample
        spending = [spend("first", 20, "a", None), Spend(at(30), "first or other", "m", "b", 1.0)]
        window = self.window(rows, spending, identity="first")
        self.assertEqual(window["causes"], ["ambiguous account", "collection gap", "unpriced"])

    def test_first_level_is_unobserved(self):
        rows = [obs("third", 60, 40), obs("third", 65, 45)]
        spending = [spend("third", 30, "early", 9.0), spend("third", 62, "late", 1.0)]
        window = self.window(rows, spending, identity="third")
        self.assertEqual(window["unobserved"], 40)
        self.assertEqual(window["projects"], [{"project": "late", "percent": 5.0, "cost": 1.0}])

    def test_a_fall_inside_a_window_is_ignored(self):
        rows = [obs("first", 5, 0), obs("first", 10, 6), obs("first", 12, 5), obs("first", 15, 6)]
        window = self.window(rows, [spend("first", 8, "a", 1.0)], identity="first")
        self.assertEqual((window["rises"], window["observed"]), (1, 6))

    def test_windows_match_within_two_minutes_and_zero_joins_the_next(self):
        later = END + 5 * 3600_000
        rows = [
            obs("second", 5, 1, END + 59_000),
            obs("second", 10, 2, END - 50_000),
            obs("second", 301, 0, None),  # after the reset, no resetsAt yet
            obs("second", 310, 3, later),
        ]
        groups = group_windows(rows)[("second", "5h", "")]
        self.assertEqual([(len(o), o[0].used) for _, o in groups], [(2, 1), (2, 0)])

    def test_idle_windows_with_a_rolling_reset_are_not_windows(self):
        rows = [obs("codex", m, 0, at(m + 300), "primary") for m in (0, 5, 10)]  # idle: resetsAt = now + 5 h
        rows += [obs("codex", 15, 3, at(312), "primary"), obs("codex", 20, 5, at(312), "primary")]
        [(resets, found)] = group_windows(rows)[("codex", "5h", "")]
        self.assertEqual((resets, len(found)), (at(312), 5))

    def test_pools_take_their_own_models(self):
        rows = [obs("antigravity", 5, 0, window="gemini-5h"), obs("antigravity", 10, 4, window="gemini-5h")]
        rows += [obs("antigravity", 5, 0, window="3p-5h"), obs("antigravity", 10, 2, window="3p-5h")]
        spending = [
            spend("antigravity", 7, "a", 1.0, "gemini-4-neon"),
            spend("antigravity", 8, "b", 1.0, "claude-opus-5-5-high"),
        ]
        gemini = self.window(rows, spending, pool="gemini")
        third = self.window(rows, spending, pool="3p")
        self.assertEqual([p["project"] for p in gemini["projects"]], ["a"])
        self.assertEqual([p["project"] for p in third["projects"]], ["b"])

    def test_coverage(self):
        self.assertEqual(coverage([at(0), at(10), at(20)], at(0), at(20)), 1.0)
        self.assertEqual(coverage([at(0), at(10), at(40)], at(0), at(40)), 0.25)  # 30 min gap not covered
        self.assertEqual(coverage([at(30)], at(0), at(40)), 0.25)  # last 10 min to the open end
        self.assertEqual(coverage([], at(0), at(40)), 0.0)

    def test_a_replaced_window_ends_where_the_next_starts(self):
        day = 24 * 60
        first, second = at(7 * day), at(8 * day)  # the second week starts a day into the first
        rows = [obs("codex", 5, 0, first, "secondary"), obs("codex", 60, 9, first, "secondary")]
        rows += [obs("codex", day + 5, 1, second, "secondary"), obs("codex", day + 10, 2, second, "secondary")]
        old, new = limit_shares(rows, [], at(day + 15))
        self.assertEqual((to_ms(old["end"]), old["open"], old["replaced"]), (at(day), False, True))
        self.assertEqual((to_ms(new["end"]), new["open"], new["replaced"]), (second, True, False))

    def test_idle_time_before_a_window_is_not_in_it(self):
        rows = [obs("first", m, 0, None) for m in (-60, -30, -5)] + [obs("first", 5, 2)]
        window = self.window(rows, [spend("first", 1, "a", 1.0)], now=at(10), identity="first")
        self.assertEqual((window["observations"], to_ms(window["first_seen"]), window["coverage"]), (2, T0, 1.0))
        self.assertEqual(window["unobserved"], 0)

    def test_an_environment_that_was_not_read_is_a_cause(self):
        rows = [obs("first", 5, 0), obs("first", 10, 3)]
        synced = {"first": {"desktop": 0, "laptop": at(7)}, "third": {"elsewhere": 0}}
        [window] = limit_shares(rows, [], END, synced=synced)
        self.assertEqual(window["causes"], ["desktop not collected", "laptop not read"])
        synced = {"first": {"laptop": at(11)}}
        self.assertEqual(limit_shares(rows, [], END, synced=synced)[0]["causes"], [])


if __name__ == "__main__":
    unittest.main()
