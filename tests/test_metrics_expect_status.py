"""Tests for the healthcheck_expect_status gauge.

An endpoint can assert on an exact HTTP status
(expect_status, e.g. 204), and GET /api/status reports it,
but the expected code itself had no series, so a scrape
could not see which endpoints assert on an exact code
without hardcoding a copy of each endpoint's config.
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


class ExpectStatusGaugeTests(unittest.TestCase):
    def test_configured_codes_rendered(self):
        hist = History()
        hist.record(_result("health"))
        hist.record(_result("gone"))
        endpoints = [
            {"name": "health", "expect_status": 204},
            # A non-2xx assertion is still the configured code.
            {"name": "gone", "expect_status": 404},
        ]
        metrics = render_metrics(hist, endpoints, now=NOW)
        self.assertIn("# HELP healthcheck_expect_status", metrics)
        self.assertIn("# TYPE healthcheck_expect_status gauge",
                      metrics)
        # The configured code itself, as GET /api/status
        # reports it.
        self.assertIn(
            'healthcheck_expect_status{name="health"} 204', metrics)
        self.assertIn(
            'healthcheck_expect_status{name="gone"} 404', metrics)

    def test_omitted_without_expect_status(self):
        # No expect_status means any 2xx/3xx counts as up, so
        # there is no single code to report; the API reports
        # null there, so the gauge is omitted — for TCP
        # endpoints too, which have no HTTP status at all.
        hist = History()
        hist.record(_result("plain"))
        hist.record(_result("db"))
        endpoints = [{"name": "plain"},
                     {"name": "db", "type": "tcp",
                      "host": "127.0.0.1", "port": 5432}]
        metrics = render_metrics(hist, endpoints, now=NOW)
        self.assertNotIn(
            'healthcheck_expect_status{name="plain"}', metrics)
        self.assertNotIn(
            'healthcheck_expect_status{name="db"}', metrics)

    def test_present_even_without_data(self):
        # The expected code is config, not a reading — like
        # the check-interval gauge — so a never-checked
        # endpoint still carries it.
        hist = History()
        metrics = render_metrics(
            hist, [{"name": "quiet", "expect_status": 204}],
            now=NOW)
        self.assertIn(
            'healthcheck_expect_status{name="quiet"} 204', metrics)
        self.assertNotIn('healthcheck_up{name="quiet"}', metrics)

    def test_agrees_with_api_status(self):
        hist = History()
        hist.record(_result("health"))
        endpoints = [{"name": "health", "expect_status": 204},
                     {"name": "plain"}]
        snap = status_snapshot(hist, endpoints, now=NOW)
        by_name = {ep["name"]: ep for ep in snap["endpoints"]}
        self.assertEqual(by_name["health"]["expect_status"], 204)
        self.assertIsNone(by_name["plain"]["expect_status"])
        metrics = render_metrics(hist, endpoints, now=NOW)
        self.assertIn(
            'healthcheck_expect_status{name="health"} 204', metrics)
        self.assertNotIn(
            'healthcheck_expect_status{name="plain"}', metrics)

    def test_scoped_metrics_serve_only_named_endpoint(self):
        # ?endpoint=NAME scopes every series, this gauge
        # included, via the shared _scoped_endpoints filter.
        hist = History()
        hist.record(_result("health"))
        hist.record(_result("api"))
        endpoints = [{"name": "health", "type": "http",
                      "url": "http://example.com",
                      "expect_status": 204},
                     {"name": "api", "type": "http",
                      "url": "http://example.com",
                      "expect_status": 200}]
        server = ThreadingHTTPServer(
            ("127.0.0.1", 0), make_handler(hist, endpoints))
        port = server.server_address[1]
        threading.Thread(target=server.serve_forever,
                         daemon=True).start()
        try:
            with urllib.request.urlopen(
                    f"http://127.0.0.1:{port}"
                    "/metrics?endpoint=health") as resp:
                body = resp.read().decode("utf-8")
        finally:
            server.shutdown()
            server.server_close()
        self.assertIn(
            'healthcheck_expect_status{name="health"} 204', body)
        self.assertNotIn('name="api"', body)


if __name__ == "__main__":
    unittest.main()
