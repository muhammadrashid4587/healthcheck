"""Tests for the sample-size count on the latency-p95 report.

The snapshot rows, CSV, and JSON carried the windowed p95 but
not how many latency readings it is based on, so a p95 from
three checks read like one from three thousand. Each row now
carries `checks` beside `p95_ms`, and the CSV carries it as
its own column right after `p95_ms`.
"""

import csv
import io
import json
import unittest

from healthcheck.checker import CheckResult
from healthcheck.server import (endpoint_latency_p95_alert,
                                latency_p95_snapshot,
                                render_latency_p95_report_csv,
                                render_latency_p95_report_json)
from healthcheck.store import History

NOW = 1_700_000_000.0


def _result(name, latency, at, **kwargs):
    return CheckResult(name=name, latency_ms=latency,
                       checked_at=at, **kwargs)


def _history():
    hist = History()
    for i in range(3):
        hist.record(_result("api", 100.0 + i, NOW - 60 + i,
                            ok=True))
    hist.record(_result("plain", 50.0, NOW, ok=True))
    return hist


ENDPOINTS = [
    {"name": "api", "latency_p95_threshold_ms": 400},
    {"name": "plain"},
    {"name": "nodata", "latency_p95_threshold_ms": 400},
]


def _rows(snapshot):
    return {row["name"]: row for row in snapshot["endpoints"]}


class LatencyP95ChecksTests(unittest.TestCase):
    def test_snapshot_counts_the_readings_behind_the_p95(self):
        rows = _rows(latency_p95_snapshot(
            _history(), ENDPOINTS, now=NOW))
        self.assertEqual(rows["api"]["checks"], 3)
        # No threshold does not hide the count.
        self.assertEqual(rows["plain"]["checks"], 1)

    def test_zero_not_missing_when_no_check_ran(self):
        rows = _rows(latency_p95_snapshot(
            _history(), ENDPOINTS, now=NOW))
        self.assertEqual(rows["nodata"]["checks"], 0)
        # The p95 itself stays None: no reading is not a 0ms
        # p95, but a count of 0 is the reading.
        self.assertIsNone(rows["nodata"]["p95_ms"])

    def test_alert_state_carries_the_same_count(self):
        state = endpoint_latency_p95_alert(
            _history(), ENDPOINTS[0], now=NOW)
        self.assertEqual(state["checks"], 3)
        state = endpoint_latency_p95_alert(
            History(), ENDPOINTS[0], now=NOW)
        self.assertEqual(state["checks"], 0)

    def test_window_and_exclusion_rules(self):
        # Same rules as the p95 itself: readings outside the
        # window, skipped, and maintenance rounds never ran and
        # do not count; a failed check did run and counts.
        hist = History()
        hist.record(_result("api", 100.0, NOW - 25 * 3600,
                            ok=True))
        hist.record(_result("api", 100.0, NOW - 30, ok=True))
        hist.record(_result("api", 900.0, NOW - 20, ok=False))
        hist.record(_result("api", 100.0, NOW - 10, ok=False,
                            skipped=True))
        hist.record(_result("api", 100.0, NOW, ok=False,
                            maintenance=True))
        rows = _rows(latency_p95_snapshot(
            hist, [ENDPOINTS[0]], now=NOW))
        self.assertEqual(rows["api"]["checks"], 2)

    def test_per_endpoint_window_scopes_the_count(self):
        hist = History()
        hist.record(_result("api", 100.0, NOW - 2 * 3600,
                            ok=True))
        hist.record(_result("api", 100.0, NOW, ok=True))
        ep = dict(ENDPOINTS[0], latency_p95_window_hours=1)
        rows = _rows(latency_p95_snapshot(hist, [ep], now=NOW))
        self.assertEqual(rows["api"]["checks"], 1)
        # An explicit uniform window wins over the override,
        # for the count as for the p95.
        rows = _rows(latency_p95_snapshot(
            hist, [ep], now=NOW, uniform_window_hours=24))
        self.assertEqual(rows["api"]["checks"], 2)

    def test_csv_column_sits_after_the_p95(self):
        snapshot = latency_p95_snapshot(
            _history(), ENDPOINTS, now=NOW)
        text = render_latency_p95_report_csv(snapshot)
        header = text.splitlines()[0].split(",")
        self.assertEqual(header[header.index("p95_ms") + 1],
                         "checks")
        rows = {row["endpoint"]: row for row in
                csv.DictReader(io.StringIO(text))}
        self.assertEqual(rows["api"]["checks"], "3")
        self.assertEqual(rows["plain"]["checks"], "1")
        self.assertEqual(rows["nodata"]["checks"], "0")
        self.assertEqual(rows["nodata"]["p95_ms"], "")

    def test_json_agrees_with_csv_and_snapshot(self):
        snapshot = latency_p95_snapshot(
            _history(), ENDPOINTS, now=NOW)
        payload = json.loads(
            render_latency_p95_report_json(snapshot))
        csv_rows = {row["endpoint"]: row for row in
                    csv.DictReader(io.StringIO(
                        render_latency_p95_report_csv(snapshot)))}
        for row in payload["endpoints"]:
            self.assertEqual(
                row["checks"],
                _rows(snapshot)[row["name"]]["checks"])
            self.assertEqual(
                int(csv_rows[row["name"]]["checks"]),
                row["checks"])


if __name__ == "__main__":
    unittest.main()
