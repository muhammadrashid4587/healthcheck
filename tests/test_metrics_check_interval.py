"""Tests for the healthcheck_check_interval_seconds gauge.

An endpoint with its own check_interval_s runs on its own
cadence instead of the global interval_seconds, and
GET /api/status reports it, but the interval itself had no
series, so a scrape could not see which endpoints run
off-cadence without hardcoding a copy of each endpoint's
check_interval_s config.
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


class CheckIntervalGaugeTests(unittest.TestCase):
    def test_configured_intervals_rendered(self):
        hist = History()
        hist.record(_result("api"))
        hist.record(_result("web"))
        endpoints = [
            {"name": "api", "check_interval_s": 15},
            {"name": "web", "check_interval_s": 90.5},
        ]
        metrics = render_metrics(hist, endpoints, now=NOW)
        self.assertIn("# HELP healthcheck_check_interval_seconds",
                      metrics)
        self.assertIn(
            "# TYPE healthcheck_check_interval_seconds gauge",
            metrics)
        # The configured interval itself, as GET /api/status
        # reports it.
        self.assertIn(
            'healthcheck_check_interval_seconds{name="api"} 15',
            metrics)
        self.assertIn(
            'healthcheck_check_interval_seconds{name="web"} 90.5',
            metrics)

    def test_omitted_without_own_interval(self):
        # No own interval means the endpoint uses the global
        # interval_seconds, which render_metrics is not given;
        # the API reports null there, so the gauge is omitted.
        hist = History()
        hist.record(_result("plain"))
        metrics = render_metrics(hist, [{"name": "plain"}], now=NOW)
        self.assertNotIn(
            'healthcheck_check_interval_seconds{name="plain"}',
            metrics)

    def test_present_even_without_data(self):
        # The interval is config, not a reading — like the
        # alert-cooldown gauge — so a never-checked endpoint
        # still carries it.
        hist = History()
        metrics = render_metrics(
            hist, [{"name": "quiet", "check_interval_s": 600}],
            now=NOW)
        self.assertIn(
            'healthcheck_check_interval_seconds{name="quiet"} 600',
            metrics)
        self.assertNotIn('healthcheck_up{name="quiet"}', metrics)

    def test_agrees_with_api_status(self):
        hist = History()
        hist.record(_result("api"))
        endpoints = [{"name": "api", "check_interval_s": 15},
                     {"name": "plain"}]
        snap = status_snapshot(hist, endpoints, now=NOW)
        by_name = {ep["name"]: ep for ep in snap["endpoints"]}
        self.assertEqual(by_name["api"]["check_interval_s"], 15)
        self.assertIsNone(by_name["plain"]["check_interval_s"])
        metrics = render_metrics(hist, endpoints, now=NOW)
        self.assertIn(
            'healthcheck_check_interval_seconds{name="api"} 15',
            metrics)
        self.assertNotIn(
            'healthcheck_check_interval_seconds{name="plain"}',
            metrics)

    def test_scoped_metrics_serve_only_named_endpoint(self):
        # ?endpoint=NAME scopes every series, this gauge
        # included, via the shared _scoped_endpoints filter.
        hist = History()
        hist.record(_result("api"))
        hist.record(_result("db"))
        endpoints = [{"name": "api", "type": "http",
                      "url": "http://example.com",
                      "check_interval_s": 15},
                     {"name": "db", "type": "tcp",
                      "host": "127.0.0.1", "port": 5432,
                      "check_interval_s": 60}]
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
            'healthcheck_check_interval_seconds{name="api"} 15',
            body)
        self.assertNotIn('name="db"', body)


if __name__ == "__main__":
    unittest.main()
