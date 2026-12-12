from datetime import datetime, timedelta, timezone
import unittest

from richi.sanitizer_growth import observe, window_seconds


class DirectoryGrowthTests(unittest.TestCase):
    def setUp(self):
        self.start = datetime(2026, 1, 1, tzinfo=timezone.utc)

    def scan(self, old, minute, size, *, identity=(1, 2), complete=True, partial=False, threshold=100, interval=1):
        stamp = (self.start + timedelta(minutes=minute)).isoformat()
        rows = [dict(path="/tmp/run", directory_id=list(identity), bytes_allocated=size, size_complete=complete)]
        return observe(old, rows, stamp, threshold, partial=partial, window=window_seconds(interval))

    def test_long_intervals_keep_the_last_sample_when_an_earlier_minimum_expires(self):
        samples, _, _ = self.scan({}, 0, 100, interval=47)
        samples, _, _ = self.scan(samples, 90, 101, interval=47)
        samples, changes, compared = self.scan(samples, 90 + 47 * 60, 201, interval=47)
        self.assertEqual(compared, 1)
        self.assertEqual(changes[0]["before_bytes"], 101)
        self.assertEqual(changes[0]["elapsed_seconds"], 47 * 3600)
        # A partial scan after shortening the interval cannot confirm the old finding.
        _, changes, _ = self.scan(samples, 91 + 47 * 60, 0, complete=False, partial=True)
        self.assertFalse(changes)

    def test_frequent_manual_checks_keep_bounded_history_after_interval_changes(self):
        samples = {}
        for minute in range(500):
            samples, _, _ = self.scan(samples, minute, minute, interval=1 if minute < 120 else 5)
            self.assertLessEqual(len(samples["/tmp/run"]["points"]), 26)

    def test_accumulated_growth_is_measured_in_bytes_over_a_bounded_window(self):
        samples, changes, compared = self.scan({}, 0, 1000)
        self.assertEqual((changes, compared), ([], 0))
        samples, changes, _ = self.scan(samples, 20, 1070)
        self.assertFalse(changes)
        samples, changes, _ = self.scan(samples, 60, 1100)
        change, = changes
        self.assertEqual((change["before_bytes"], change["after_bytes"], change["elapsed_seconds"]), (1000, 1100, 3600))
        samples, changes, _ = self.scan(samples, 61, 1101)
        self.assertEqual(changes[0]["first_seen"], change["first_seen"])
        _, changes, _ = self.scan(samples, 190, 2000)
        self.assertFalse(changes)

    def test_incomplete_replaced_or_clock_reversed_measurements_do_not_create_alerts(self):
        first, _, _ = self.scan({}, 1, 0)
        for kwargs in ({"identity": (1, 3)}, {"complete": False, "partial": True}, {"threshold": 0}):
            self.assertFalse(self.scan(first, 5, 2000, **kwargs)[1])
        self.assertFalse(self.scan(first, 0, 2000)[1])
        second, _, _ = self.scan(first, 10, 2000)
        self.assertTrue(self.scan(second, 20, 0, complete=False, partial=True)[1])
        self.assertFalse(self.scan(second, 20, 0, identity=(1, 3), complete=False, partial=True)[1])
        self.assertFalse(self.scan(second, 200, 0, complete=False, partial=True)[1])

    def test_complete_agent_scan_resolves_previously_observed_agent_paths(self):
        row = dict(path="/sample/cache", directory_id=[1, 2], bytes_allocated=1, size_complete=True)
        history, _, _ = observe({}, [row], self.start.isoformat(), 100, scope="agents")
        row["bytes_allocated"] = 200
        history, changes, _ = observe(history, [row], (self.start + timedelta(minutes=3)).isoformat(), 100, scope="local")
        self.assertEqual(len(changes), 1)
        history, changes, _ = observe(history, [], (self.start + timedelta(minutes=5)).isoformat(), 100, scope="agents")
        self.assertFalse(history)
        self.assertFalse(changes)
