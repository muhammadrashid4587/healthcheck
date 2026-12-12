"""Tests for the healthcheck_latency_p99_threshold_ms gauge.

healthcheck_latency_p99_alert says whether the windowed p99
breached and healthcheck_latency_ms{quantile="0.99"} says what
the p99 is, but the latency_p99_threshold_ms they are judged
against was not a series, so a Prometheus rule had to hardcode
a copy of each endpoint's config, which drifts the moment the
config (or a --latency-p99-threshold override) changes.
"""

import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer

from healthcheck.checker import CheckResult
from healthcheck.server import make_handler, render_metrics, status_snapshot
from healthcheck.store import History

NOW = 1_700_000_000.0


def _result(name, latency, at=NOW):
    return CheckResult(name=name, ok=True, latency_ms=latency,
                       checked_at=at)


class LatencyP99ThresholdGaugeTests(unittest.TestCase):
    def test_configured_thresholds_rendered(self):
        hist = History()
        for _ in range(20):
            hist.record(_result("api", 800.0))
            hist.record(_result("web", 100.0))
        endpoints = [
            {"name": "api", "latency_p99_threshold_ms": 500},
            {"name": "web", "latency_p99_threshold_ms": 250.5},
        ]
        metrics = render_metrics(hist, endpoints, now=NOW)
        self.assertIn("# HELP healthcheck_latency_p99_threshold_ms",
                      metrics)
        self.assertIn(
            "# TYPE healthcheck_latency_p99_threshold_ms gauge",
            metrics)
        self.assertIn(
            'healthcheck_latency_p99_threshold_ms{name="api"} 500',
            metrics)
        # Fractional thresholds render as configured.
        self.assertIn(
            'healthcheck_latency_p99_threshold_ms{name="web"} 250.5',
            metrics)
        # The comparison the gauge exists for: api's p99 summary
        # series sits above its threshold series.
        self.assertIn(
            'healthcheck_latency_ms{quantile="0.99",name="api"} 800.0',
            metrics)
        self.assertIn(
            'healthcheck_latency_p99_alert{name="api"} 1', metrics)

    def test_omitted_without_threshold(self):
        # No threshold means the endpoint never opted into p99
        # alerting, and there is no default to report.
        hist = History()
        hist.record(_result("plain", 800.0))
        metrics = render_metrics(hist, [{"name": "plain"}], now=NOW)
        self.assertNotIn(
            'healthcheck_latency_p99_threshold_ms{name="plain"}',
            metrics)

    def test_present_even_without_data(self):
        # The threshold is config, not a reading — like
        # healthcheck_latency_p95_threshold_ms — so a
        # never-checked endpoint with a threshold still carries
        # it, even though the alert gauge beside it is omitted
        # for lack of data.
        hist = History()
        endpoints = [{"name": "quiet",
                      "latency_p99_threshold_ms": 400}]
        metrics = render_metrics(hist, endpoints, now=NOW)
        self.assertIn(
            'healthcheck_latency_p99_threshold_ms{name="quiet"} 400',
            metrics)
        self.assertNotIn(
            'healthcheck_latency_p99_alert{name="quiet"}', metrics)

    def test_agrees_with_api_status(self):
        hist = History()
        for _ in range(20):
            hist.record(_result("api", 800.0))
        endpoints = [{"name": "api", "latency_p99_threshold_ms": 500}]
        snap = status_snapshot(hist, endpoints, now=NOW)
        self.assertEqual(
            snap["endpoints"][0]["latency_p99_threshold_ms"], 500)
        metrics = render_metrics(hist, endpoints, now=NOW)
        self.assertIn(
            'healthcheck_latency_p99_threshold_ms{name="api"} 500',
            metrics)

    def test_scoped_metrics_serve_only_named_endpoint(self):
        # ?endpoint=NAME scopes every series, this gauge
        # included, via the shared _scoped_endpoints filter.
        hist = History()
        hist.record(_result("api", 100.0))
        hist.record(_result("db", 100.0))
        endpoints = [{"name": "api", "type": "http",
                      "url": "http://example.com",
                      "latency_p99_threshold_ms": 500},
                     {"name": "db", "type": "tcp",
                      "host": "127.0.0.1", "port": 5432,
                      "latency_p99_threshold_ms": 900}]
        server = ThreadingHTTPServer(
            ("127.0.0.1", 0), make_handler(hist, endpoints))
        port = server.server_address[1]
        threading.Thread(target=server.serve_forever,
                         daemon=True).start()
        try:
            with urllib.request.urlopen(
                    f"http://127.0.0.1:{port}"
                    "/metrics?endpoint=api") as resp:
                body = resp.read().decode("utf-8")
        finally:
            server.shutdown()
            server.server_close()
        self.assertIn(
            'healthcheck_latency_p99_threshold_ms{name="api"} 500',
            body)
        self.assertNotIn('name="db"', body)


if __name__ == "__main__":
    unittest.main()
