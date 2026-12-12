"""Tests for the healthcheck_max_latency_ms gauge.

The per-endpoint latency budget decides whether a single
slow check counts as DOWN, and GET /api/status reports it,
but the budget itself had no series, so a Prometheus rule
had to hardcode a copy of each endpoint's max_latency_ms
config.
"""

import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer

from healthcheck.checker import CheckResult
from healthcheck.server import make_handler, render_metrics, status_snapshot
from healthcheck.store import History

NOW = 1_700_000_000.0


def _result(name, ok=True, at=NOW):
    return CheckResult(name=name, ok=ok, latency_ms=10.0,
                       checked_at=at)


class MaxLatencyGaugeTests(unittest.TestCase):
    def test_configured_budgets_rendered(self):
        hist = History()
        hist.record(_result("api"))
        hist.record(_result("web"))
        endpoints = [
            {"name": "api", "max_latency_ms": 500},
            {"name": "web", "max_latency_ms": 250.5},
        ]
        metrics = render_metrics(hist, endpoints, now=NOW)
        self.assertIn("# HELP healthcheck_max_latency_ms", metrics)
        self.assertIn("# TYPE healthcheck_max_latency_ms gauge",
                      metrics)
        # The configured budget itself, as GET /api/status
        # reports it.
        self.assertIn('healthcheck_max_latency_ms{name="api"} 500',
                      metrics)
        self.assertIn('healthcheck_max_latency_ms{name="web"} 250.5',
                      metrics)

    def test_omitted_without_budget(self):
        # No budget means the endpoint never opted in; there
        # is no default to report.
        hist = History()
        hist.record(_result("plain"))
        metrics = render_metrics(hist, [{"name": "plain"}], now=NOW)
        self.assertNotIn('healthcheck_max_latency_ms{name="plain"}',
                         metrics)

    def test_present_even_without_data(self):
        # The budget is config, not a reading — like the
        # latency threshold gauges — so a never-checked
        # endpoint still carries it, even though it has no
        # latency summary series yet.
        hist = History()
        metrics = render_metrics(
            hist, [{"name": "quiet", "max_latency_ms": 750}], now=NOW)
        self.assertIn('healthcheck_max_latency_ms{name="quiet"} 750',
                      metrics)
        self.assertNotIn('healthcheck_latency_ms{quantile="0.95",'
                         'name="quiet"}', metrics)

    def test_agrees_with_api_status(self):
        hist = History()
        hist.record(_result("api"))
        endpoints = [{"name": "api", "max_latency_ms": 500},
                     {"name": "plain"}]
        snap = status_snapshot(hist, endpoints, now=NOW)
        by_name = {ep["name"]: ep for ep in snap["endpoints"]}
        self.assertEqual(by_name["api"]["max_latency_ms"], 500)
        self.assertIsNone(by_name["plain"]["max_latency_ms"])
        metrics = render_metrics(hist, endpoints, now=NOW)
        self.assertIn('healthcheck_max_latency_ms{name="api"} 500',
                      metrics)
        self.assertNotIn('healthcheck_max_latency_ms{name="plain"}',
                         metrics)

    def test_scoped_metrics_serve_only_named_endpoint(self):
        # ?endpoint=NAME scopes every series, this gauge
        # included, via the shared _scoped_endpoints filter.
        hist = History()
        hist.record(_result("api"))
        hist.record(_result("db"))
        endpoints = [{"name": "api", "type": "http",
                      "url": "http://example.com",
                      "max_latency_ms": 500},
                     {"name": "db", "type": "tcp",
                      "host": "127.0.0.1", "port": 5432,
                      "max_latency_ms": 100}]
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
        self.assertIn('healthcheck_max_latency_ms{name="api"} 500',
                      body)
        self.assertNotIn('name="db"', body)


if __name__ == "__main__":
    unittest.main()
