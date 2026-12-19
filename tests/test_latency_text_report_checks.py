"""Tests for the sample-size count in the latency text reports.

The snapshot rows, CSV, JSON, digest, and both Prometheus
gauges carried how many latency readings the windowed p95/p99
is based on, but the plain-text report rows showed just the
percentile figure, so a terminal reader could not weight it.
Each text row now appends "(N checks)" — the snapshot row's
own `checks`.
"""

import unittest

from healthcheck.checker import CheckResult
from healthcheck.server import (latency_p95_snapshot,
                                latency_p99_snapshot,
                                render_latency_p95_report,
                                render_latency_p99_report)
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


P95_ENDPOINTS = [
    {"name": "api", "latency_p95_threshold_ms": 400},
    {"name": "plain"},
    {"name": "nodata", "latency_p95_threshold_ms": 400},
]

P99_ENDPOINTS = [
    {"name": "api", "latency_p99_threshold_ms": 1500},
    {"name": "plain"},
    {"name": "nodata", "latency_p99_threshold_ms": 1500},
]


class LatencyTextReportChecksTests(unittest.TestCase):
    def test_p95_rows_carry_the_sample_size(self):
        text = render_latency_p95_report(latency_p95_snapshot(
            _history(), P95_ENDPOINTS, now=NOW))
        self.assertIn("  api: p95 102.0 / 400 ms "
                      "(threshold 400 ms) (3 checks)", text)
        # Singular, and no threshold does not hide the count.
        self.assertIn("  plain: - (no threshold) (1 check)",
                      text)
        # 0, not omitted, when no check ran in the window.
        self.assertIn("  nodata: 400 ms (no data) "
                      "(threshold 400 ms) (0 checks)", text)

    def test_p99_rows_carry_the_sample_size(self):
        text = render_latency_p99_report(latency_p99_snapshot(
            _history(), P99_ENDPOINTS, now=NOW))
        self.assertIn("  api: p99 102.0 / 1500 ms "
                      "(threshold 1500 ms) (3 checks)", text)
        self.assertIn("  plain: - (no threshold) (1 check)",
                      text)
        self.assertIn("  nodata: 1500 ms (no data) "
                      "(threshold 1500 ms) (0 checks)", text)

    def test_count_agrees_with_the_snapshot_row(self):
        # The text note is the row's own `checks`, so it can
        # never disagree with the CSV, JSON, or gauge.
        for snapshot, render in (
                (latency_p95_snapshot(_history(), P95_ENDPOINTS,
                                      now=NOW),
                 render_latency_p95_report),
                (latency_p99_snapshot(_history(), P99_ENDPOINTS,
                                      now=NOW),
                 render_latency_p99_report)):
            text = render(snapshot)
            for row in snapshot["endpoints"]:
                note = (f"({row['checks']} check"
                        f"{'s' if row['checks'] != 1 else ''})")
                line = next(ln for ln in text.splitlines()
                            if ln.startswith(f"  {row['name']}:"))
                self.assertTrue(line.endswith(note), line)

    def test_window_note_still_precedes_the_count(self):
        # A per-endpoint window is named on its row before the
        # sample size, so the count reads as scoped by it.
        hist = History()
        hist.record(_result("api", 100.0, NOW - 2 * 3600,
                            ok=True))
        hist.record(_result("api", 100.0, NOW, ok=True))
        ep = dict(P95_ENDPOINTS[0], latency_p95_window_hours=1)
        text = render_latency_p95_report(
            latency_p95_snapshot(hist, [ep], now=NOW))
        self.assertIn("(threshold 400 ms) (window 1h) "
                      "(1 check)", text)

    def test_hand_built_row_without_checks_reads_zero(self):
        # Like the CSV export, a snapshot row built by hand
        # without `checks` renders 0 rather than crashing.
        snapshot = {"generated_at": NOW, "window_hours": 24,
                    "endpoints": [{
                        "name": "api", "p95_ms": 100.0,
                        "window_hours": 24,
                        "threshold_ms": 400, "alert": False,
                        "text": "p95 100.0 / 400 ms"}]}
        text = render_latency_p95_report(snapshot)
        self.assertIn("(threshold 400 ms) (0 checks)", text)


if __name__ == "__main__":
    unittest.main()
