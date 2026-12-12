"""Tests for the healthcheck_latency_p95_window_hours gauge.

The threshold gauges say what the windowed p95/p99 are judged
against, but the window they are judged over was not a series,
so a scrape could not tell whether a latency series covered
the default 24 hours, a configured default, or an endpoint's
own latency_p95_window_hours override.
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


class LatencyP95WindowGaugeTests(unittest.TestCase):
    def test_default_and_override_rendered(self):
        hist = History()
        hist.record(_result("api", 100.0))
        hist.record(_result("web", 100.0))
        endpoints = [
            {"name": "api"},
            {"name": "web", "latency_p95_window_hours": 6},
        ]
        metrics = render_metrics(hist, endpoints, now=NOW)
        self.assertIn("# HELP healthcheck_latency_p95_window_hours",
                      metrics)
        self.assertIn(
            "# TYPE healthcheck_latency_p95_window_hours gauge",
            metrics)
        # No override: the 24-hour default in force.
        self.assertIn(
            'healthcheck_latency_p95_window_hours{name="api"} 24',
            metrics)
        self.assertIn(
            'healthcheck_latency_p95_window_hours{name="web"} 6',
            metrics)

    def test_configured_default_and_fractional_override(self):
        # A configured default window applies to endpoints with
        # no override; an override still wins, fractional
        # windows render as configured.
        hist = History()
        endpoints = [
            {"name": "api"},
            {"name": "web", "latency_p95_window_hours": 0.5},
        ]
        metrics = render_metrics(hist, endpoints, now=NOW,
                                 latency_p95_window_hours=48)
        self.assertIn(
            'healthcheck_latency_p95_window_hours{name="api"} 48',
            metrics)
        self.assertIn(
            'healthcheck_latency_p95_window_hours{name="web"} 0.5',
            metrics)

    def test_present_even_without_data(self):
        # The window is config, not a reading — like
        # healthcheck_alert_threshold — so a never-checked
        # endpoint still carries it.
        hist = History()
        metrics = render_metrics(hist, [{"name": "quiet"}], now=NOW)
        self.assertIn(
            'healthcheck_latency_p95_window_hours{name="quiet"} 24',
            metrics)

    def test_agrees_with_api_status(self):
        hist = History()
        hist.record(_result("api", 100.0))
        endpoints = [{"name": "api", "latency_p95_window_hours": 12}]
        snap = status_snapshot(hist, endpoints, now=NOW)
        self.assertEqual(
            snap["endpoints"][0]["latency_p95_window_hours"], 12)
        metrics = render_metrics(hist, endpoints, now=NOW)
        self.assertIn(
            'healthcheck_latency_p95_window_hours{name="api"} 12',
            metrics)

    def test_scoped_metrics_serve_only_named_endpoint(self):
        # ?endpoint=NAME scopes every series, this gauge
        # included, via the shared _scoped_endpoints filter.
        hist = History()
        hist.record(_result("api", 100.0))
        hist.record(_result("db", 100.0))
        endpoints = [{"name": "api", "type": "http",
                      "url": "http://example.com",
                      "latency_p95_window_hours": 6},
                     {"name": "db", "type": "tcp",
                      "host": "127.0.0.1", "port": 5432}]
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
            'healthcheck_latency_p95_window_hours{name="api"} 6',
            body)
        self.assertNotIn('name="db"', body)


if __name__ == "__main__":
    unittest.main()
