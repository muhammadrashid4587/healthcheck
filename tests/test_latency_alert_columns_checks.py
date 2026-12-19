"""Tests for the sample-size count in the dashboard / static
Latency p95/p99 alert columns.

The snapshot rows, CSV, JSON, digest, both Prometheus gauges,
and the plain-text report rows carried how many latency
readings the windowed p95/p99 is based on, but the dashboard
and static-page alert columns showed just the figure, so a
browser reader could not weight it. Each column now appends
"(N checks)" — the alert state's own `checks`, through the
same note the text reports use. The snapshot `text` is
unchanged, so the text report never prints the count twice.
"""

import time
import unittest

from healthcheck.checker import CheckResult
from healthcheck.server import (endpoint_latency_p95_alert,
                                endpoint_latency_p95_alert_text,
                                endpoint_latency_p99_alert,
                                endpoint_latency_p99_alert_text,
                                latency_p95_snapshot,
                                latency_p99_snapshot,
                                render_dashboard,
                                render_latency_p95_report)
from healthcheck.statuspage import render_status_page
from healthcheck.store import History

NOW = 1_700_000_000.0


def _result(name, latency, at):
    return CheckResult(name=name, ok=True, latency_ms=latency,
                       checked_at=at)


def _history():
    hist = History()
    for i in range(3):
        hist.record(_result("api", 800.0, NOW - 60 + i))
    hist.record(_result("one", 100.0, NOW))
    return hist


ENDPOINTS = [
    {"name": "api", "latency_p95_threshold_ms": 500,
     "latency_p99_threshold_ms": 500},
    {"name": "one", "latency_p95_threshold_ms": 500,
     "latency_p99_threshold_ms": 500},
    {"name": "nodata", "latency_p95_threshold_ms": 400,
     "latency_p99_threshold_ms": 1500},
    {"name": "plain"},
]


class AlertColumnChecksTests(unittest.TestCase):
    def test_dashboard_columns_carry_the_sample_size(self):
        html = render_dashboard(_history(), ENDPOINTS, now=NOW)
        self.assertIn("<td>ALERT 800.0 &gt; 500 ms (3 checks)</td>",
                      html)
        # Singular, inside the threshold.
        self.assertIn("<td>p95 100.0 / 500 ms (1 check)</td>", html)
        self.assertIn("<td>p99 100.0 / 500 ms (1 check)</td>", html)
        # 0, not omitted, when no check ran in the window.
        self.assertIn("<td>400 ms (no data) (0 checks)</td>", html)
        self.assertIn("<td>1500 ms (no data) (0 checks)</td>", html)

    def test_static_page_columns_carry_the_sample_size(self):
        page = render_status_page(_history(), ENDPOINTS, now=NOW)
        self.assertIn("<td>ALERT 800.0 &gt; 500 ms (3 checks)</td>",
                      page)
        self.assertIn("<td>p95 100.0 / 500 ms (1 check)</td>", page)
        self.assertIn("<td>p99 100.0 / 500 ms (1 check)</td>", page)
        self.assertIn("<td>400 ms (no data) (0 checks)</td>", page)
        self.assertIn("<td>1500 ms (no data) (0 checks)</td>", page)

    def test_no_threshold_stays_a_bare_dash(self):
        # No figure is shown, so no count either — "-" as before.
        hist = _history()
        for text in (endpoint_latency_p95_alert_text,
                     endpoint_latency_p99_alert_text):
            self.assertEqual(
                text(hist, {"name": "api"}, now=NOW,
                     sample_size=True), "-")

    def test_count_agrees_with_the_alert_state(self):
        # The column note is the state's own `checks`, so it can
        # never disagree with the snapshot, CSV, JSON, or gauge.
        hist = _history()
        for ep in ENDPOINTS:
            for state_fn, text_fn in (
                    (endpoint_latency_p95_alert,
                     endpoint_latency_p95_alert_text),
                    (endpoint_latency_p99_alert,
                     endpoint_latency_p99_alert_text)):
                if state_fn(hist, ep, now=NOW)[
                        "threshold_ms"] is None:
                    continue
                checks = state_fn(hist, ep, now=NOW)["checks"]
                note = (f"({checks} check"
                        f"{'s' if checks != 1 else ''})")
                shown = text_fn(hist, ep, now=NOW, sample_size=True)
                self.assertTrue(shown.endswith(note), shown)

    def test_alerted_time_precedes_the_count(self):
        records = {"api": {"alerted_at": NOW - 60}}
        html = render_dashboard(_history(), ENDPOINTS[:1], now=NOW,
                                latency_p95_alerts=records,
                                latency_p99_alerts=records)
        when = time.strftime("%H:%M", time.localtime(NOW - 60))
        self.assertIn(f"ALERT 800.0 &gt; 500 ms alerted {when} "
                      "(3 checks)", html)

    def test_snapshot_text_and_text_report_unchanged(self):
        # The snapshot `text` carries no count (its `checks`
        # field does), so the text report's own note is the
        # only one printed — never twice.
        hist = _history()
        for snapshot in (latency_p95_snapshot(hist, ENDPOINTS,
                                              now=NOW),
                         latency_p99_snapshot(hist, ENDPOINTS,
                                              now=NOW)):
            for row in snapshot["endpoints"]:
                self.assertNotIn("checks)", row["text"])
        text = render_latency_p95_report(
            latency_p95_snapshot(hist, ENDPOINTS, now=NOW))
        self.assertEqual(text.count("(3 checks)"), 1)


if __name__ == "__main__":
    unittest.main()
