from datetime import datetime, timedelta, timezone
import unittest

from richi.sanitizer_growth import observe, window_seconds


class DirectoryGrowthTests(unittest.TestCase):
    def setUp(self):
        self.start = datetime(2026, 1, 1, tzinfo=timezone.utc)

    def scan(self, old, minute, size, *, identity=(1, 2), complete=True, partial=False, threshold=100,
             interval=1, notify=False):
        stamp = (self.start + timedelta(minutes=minute)).isoformat()
        rows = [dict(path="/tmp/run", directory_id=list(identity), bytes_allocated=size, size_complete=complete)]
        return observe(old, rows, stamp, threshold, partial=partial, window=window_seconds(interval), notify=notify)

    def test_extra_manual_measurement_does_not_hide_growth_when_a_minimum_expires(self):
        for interval, baseline, extra, size, final in ((47, 90, 100, 102, 2910), (5, 10, 20, 105, 365)):
            with self.subTest(interval=interval):
                samples, _, _ = self.scan({}, 0, 100, interval=interval)
                samples, _, _ = self.scan(samples, baseline, 101, interval=interval)
                samples, _, _ = self.scan(samples, extra, size, interval=interval)
                _, changes, compared = self.scan(samples, final, 201, interval=interval)
                self.assertEqual(compared, 1)
                self.assertEqual(changes[0]["before_bytes"], 101)
                self.assertEqual(changes[0]["elapsed_seconds"], (final - baseline) * 60)

    def test_background_baseline_survives_compaction_and_incomplete_checks(self):
        samples, _, _ = self.scan({}, 0, 100, interval=47)
        samples, _, _ = self.scan(samples, 90, 101, interval=47, notify=True)
        for second in range(1, 501):
            samples, _, _ = self.scan(samples, 90 + second / 60, 105, interval=47)
            self.assertLessEqual(len(samples["/tmp/run"]["points"]), 26)
        samples, _, _ = self.scan(samples, 110, 0, complete=False, partial=True, interval=47, notify=True)
        boundary = 90 + 48 * 60
        # A new background reading must not clear the alert on the next manual scan.
        recent, changes, _ = self.scan(samples, boundary - 60, 201, interval=47, notify=True)
        self.assertEqual([change["before_bytes"] for change in changes], [101])
        for minute in (boundary - 59, boundary, boundary + 1):
            recent, changes, _ = self.scan(recent, minute, 201, interval=47)
            self.assertEqual([change["before_bytes"] for change in changes], [101] if minute <= boundary else [])
        _, changes, _ = self.scan(samples, boundary, 201, interval=47, notify=True)
        self.assertEqual(changes[0]["before_bytes"], 101)
        self.assertEqual(changes[0]["elapsed_seconds"], 48 * 3600)
        for minute, identity in ((boundary + 1, (1, 2)), (boundary, (1, 3)), (89, (1, 2))):
            with self.subTest(minute=minute, identity=identity):
                _, changes, _ = self.scan(samples, minute, 201, interval=47, identity=identity, notify=True)
                self.assertFalse(changes)

    def test_repeated_notify_checks_at_the_same_size_keep_distinct_baselines(self):
        samples, _, _ = self.scan({}, 0, 100, interval=47, notify=True)
        samples, _, _ = self.scan(samples, 90, 101, interval=47, notify=True)
        for minute in range(100, 125):
            samples, _, _ = self.scan(samples, minute, 105, interval=47, notify=True)
        _, changes, _ = self.scan(samples, 90 + 47 * 60, 201, interval=47, notify=True)
        self.assertEqual([c["delta_bytes"] for c in changes], [100])

    def test_background_readings_survive_compaction_when_an_older_minimum_expires(self):
        for count in (23, 24, 25, 26, 500):
            with self.subTest(count=count):
                samples, _, _ = self.scan({}, 0, 100, interval=5)
                samples, _, _ = self.scan(samples, 10, 101, interval=5, notify=True)
                for second in range(count):
                    samples, _, _ = self.scan(samples, 20 + second / 60, 105, interval=5)
                samples, changes, _ = self.scan(samples, 310, 201, interval=5, notify=True)
                self.assertEqual(changes[0]["before_bytes"], 100)
                for minute in (361, 370, 371):
                    for partial in (True, False):
                        _, changes, _ = self.scan(samples, minute, 201, interval=5, partial=partial, complete=not partial)
                        self.assertEqual([c["delta_bytes"] for c in changes], [100] if minute <= 370 else [])

    def test_partial_scan_keeps_growth_confirmed_by_a_newer_baseline(self):
        for size in (101, 102):
            samples, _, _ = self.scan({}, 0, 100)
            samples, _, _ = self.scan(samples, 60, size)
            samples, changes, _ = self.scan(samples, 120, 201)
            _, retained, compared = self.scan(samples, 130, 0, partial=True, complete=False)
            self.assertEqual(compared, 0)
            if size == 101:
                self.assertEqual(retained, [dict(changes[0], before_bytes=101, delta_bytes=100, elapsed_seconds=3600)])
            else:
                self.assertFalse(retained)

    def test_partial_scan_expires_the_baseline_even_if_the_window_is_expanded_later(self):
        samples, _, _ = self.scan({}, 0, 100, interval=5, notify=True)
        samples, changes, _ = self.scan(samples, 300, 201, interval=5)
        self.assertEqual(len(changes), 1)
        for legacy in (False, True):
            with self.subTest(legacy=legacy):
                if legacy:
                    samples["/tmp/run"].pop("before_at")
                _, kept, _ = self.scan(samples, 360, 0, interval=5, partial=True, complete=False)
                self.assertEqual(kept, changes)
                _, expired, _ = self.scan(samples, 361, 0, interval=5, partial=True, complete=False)
                self.assertFalse(expired)
                short, hidden, _ = self.scan(samples, 355, 0, interval=1, partial=True, complete=False)
                self.assertFalse(hidden)
                for complete in (False, True):
                    _, found, _ = self.scan(short, 359, 201, interval=5, partial=not complete, complete=complete)
                    self.assertFalse(found)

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

    def test_frequent_checks_keep_both_histories_bounded_after_interval_changes(self):
        samples = {}
        for minute in range(500):
            samples, _, _ = self.scan(samples, minute, minute, interval=1 if minute < 120 else 5,
                                      notify=minute % 2 == 0)
            for key in ("points", "notify_points"):
                self.assertLessEqual(len(samples["/tmp/run"][key]), 26)

    def test_first_scheduled_check_can_compare_a_legacy_measurement(self):
        samples, _, _ = self.scan({}, 0, 100)
        del samples["/tmp/run"]["notify_points"]
        _, changes, _ = self.scan(samples, 300, 200, interval=5, notify=True)
        self.assertEqual(changes[0]["delta_bytes"], 100)

    def test_manual_scans_do_not_compact_a_legacy_background_reading(self):
        samples = {}
        for minute in range(0, 120, 5):
            samples, _, _ = self.scan(samples, minute, {0: 100, 90: 101}.get(minute, 105))
        del samples["/tmp/run"]["notify_points"]
        samples, _, _ = self.scan(samples, 120, 105, interval=47, notify=True)
        for minute in range(125, 150, 5):
            samples, _, _ = self.scan(samples, minute, 105, interval=47)
        _, changes, _ = self.scan(samples, 120 + 47 * 60, 201, interval=47, notify=True)
        self.assertEqual([c["delta_bytes"] for c in changes], [100])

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
