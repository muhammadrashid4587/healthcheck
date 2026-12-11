"""Tests for the healthcheck_latency_p95_alert Prometheus gauge.

The p99 alert already had a gauge in GET /metrics; the p95 alert
(the older of the two) did not, so a Prometheus alert rule could
watch the tail breach but not the p95 breach the dashboard and
GET /api/status both show.
"""

import unittest

from healthcheck.checker import CheckResult
from healthcheck.server import render_metrics, status_snapshot
from healthcheck.store import History

NOW = 1_700_000_000.0


def _result(name, latency, at=NOW):
    return CheckResult(name=name, ok=True, latency_ms=latency,
                       checked_at=at)


class LatencyP95AlertGaugeTests(unittest.TestCase):
    def test_gauge_one_when_breaching_zero_when_inside(self):
        hist = History()
        for _ in range(20):
            hist.record(_result("api", 800.0))
            hist.record(_result("web", 100.0))
        endpoints = [
            {"name": "api", "latency_p95_threshold_ms": 500},
            {"name": "web", "latency_p95_threshold_ms": 500},
        ]
        metrics = render_metrics(hist, endpoints, now=NOW)
        self.assertIn("# HELP healthcheck_latency_p95_alert", metrics)
        self.assertIn("# TYPE healthcheck_latency_p95_alert gauge",
                      metrics)
        self.assertIn('healthcheck_latency_p95_alert{name="api"} 1',
                      metrics)
        self.assertIn('healthcheck_latency_p95_alert{name="web"} 0',
                      metrics)

    def test_omitted_without_threshold_or_data(self):
        # No data is not a breach, and no threshold means the
        # endpoint never opted into p95 alerting.
        hist = History()
        hist.record(_result("plain", 800.0))
        endpoints = [
            {"name": "quiet", "latency_p95_threshold_ms": 500},
            {"name": "plain"},
        ]
        metrics = render_metrics(hist, endpoints, now=NOW)
        self.assertNotIn('healthcheck_latency_p95_alert{name="quiet"}',
                         metrics)
        self.assertNotIn('healthcheck_latency_p95_alert{name="plain"}',
                         metrics)

    def test_agrees_with_api_status(self):
        hist = History()
        for _ in range(20):
            hist.record(_result("api", 800.0))
        endpoints = [{"name": "api", "latency_p95_threshold_ms": 500}]
        snap = status_snapshot(hist, endpoints, now=NOW)
        self.assertTrue(snap["endpoints"][0]["latency_p95_alert"])
        metrics = render_metrics(hist, endpoints, now=NOW)
        self.assertIn('healthcheck_latency_p95_alert{name="api"} 1',
                      metrics)

    def test_per_endpoint_window_is_honoured(self):
        # Slow checks 2 hours ago are outside this endpoint's own
        # 1-hour window, so only the fresh fast check is judged.
        hist = History()
        for _ in range(20):
            hist.record(_result("api", 800.0, at=NOW - 2 * 3600))
        hist.record(_result("api", 100.0))
        endpoints = [{"name": "api", "latency_p95_threshold_ms": 500,
                      "latency_p95_window_hours": 1}]
        metrics = render_metrics(hist, endpoints, now=NOW)
        self.assertIn('healthcheck_latency_p95_alert{name="api"} 0',
                      metrics)


if __name__ == "__main__":
    unittest.main()
