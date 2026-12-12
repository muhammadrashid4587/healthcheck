"""Tests for the healthcheck_status_code gauge.

The expected HTTP status had a series
(healthcheck_expect_status), but the code the last check
actually returned (status_code in GET /api/status) did not,
so a scrape could not see what an endpoint really answered
or compare actual against expected in Prometheus alone.
"""

import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer

from healthcheck.checker import CheckResult
from healthcheck.server import make_handler, render_metrics, status_snapshot
from healthcheck.store import History

NOW = 1_700_000_000.0


def _result(name, ok=True, at=NOW, status_code=None, **kw):
    return CheckResult(name=name, ok=ok, latency_ms=10.0,
                       status_code=status_code, checked_at=at, **kw)


class StatusCodeGaugeTests(unittest.TestCase):
    def test_actual_codes_rendered(self):
        hist = History()
        hist.record(_result("health", status_code=204))
        # A failed check that got a response still reports it.
        hist.record(_result("api", ok=False, status_code=500,
                            error="HTTP 500"))
        endpoints = [{"name": "health", "expect_status": 204},
                     {"name": "api"}]
        metrics = render_metrics(hist, endpoints, now=NOW)
        self.assertIn("# HELP healthcheck_status_code", metrics)
        self.assertIn("# TYPE healthcheck_status_code gauge",
                      metrics)
        self.assertIn(
            'healthcheck_status_code{name="health"} 204', metrics)
        self.assertIn(
            'healthcheck_status_code{name="api"} 500', metrics)
        # Actual sits beside expected, so a rule can compare.
        self.assertIn(
            'healthcheck_expect_status{name="health"} 204', metrics)

    def test_latest_entry_wins(self):
        hist = History()
        hist.record(_result("api", ok=False, status_code=500,
                            at=NOW - 60))
        hist.record(_result("api", status_code=200, at=NOW))
        metrics = render_metrics(hist, [{"name": "api"}], now=NOW)
        self.assertIn(
            'healthcheck_status_code{name="api"} 200', metrics)
        self.assertNotIn(
            'healthcheck_status_code{name="api"} 500', metrics)

    def test_omitted_without_a_code(self):
        # No code is not a status: never checked, TCP, and a
        # check that never got a response all report null in
        # the API, so the gauge is omitted for each.
        hist = History()
        hist.record(_result("db"))
        hist.record(_result("down", ok=False,
                            error="connection refused"))
        endpoints = [{"name": "quiet"},
                     {"name": "db", "type": "tcp",
                      "host": "127.0.0.1", "port": 5432},
                     {"name": "down"}]
        metrics = render_metrics(hist, endpoints, now=NOW)
        for name in ("quiet", "db", "down"):
            self.assertNotIn(
                f'healthcheck_status_code{{name="{name}"}}',
                metrics)

    def test_skipped_or_maintenance_round_omits(self):
        # A skipped / maintenance round never ran, so its entry
        # carries no code and hides the previous one — exactly
        # as the API reports null for that latest entry.
        for kw in ({"skipped": True}, {"maintenance": True}):
            hist = History()
            hist.record(_result("api", status_code=200,
                                at=NOW - 60))
            hist.record(_result("api", ok=False, at=NOW, **kw))
            metrics = render_metrics(
                hist, [{"name": "api"}], now=NOW)
            self.assertNotIn(
                'healthcheck_status_code{name="api"}', metrics)

    def test_agrees_with_api_status(self):
        hist = History()
        hist.record(_result("health", status_code=200))
        hist.record(_result("db"))
        endpoints = [{"name": "health", "expect_status": 204},
                     {"name": "db", "type": "tcp",
                      "host": "127.0.0.1", "port": 5432},
                     {"name": "quiet"}]
        snap = status_snapshot(hist, endpoints, now=NOW)
        by_name = {ep["name"]: ep for ep in snap["endpoints"]}
        self.assertEqual(by_name["health"]["status_code"], 200)
        self.assertIsNone(by_name["db"]["status_code"])
        self.assertIsNone(by_name["quiet"]["status_code"])
        metrics = render_metrics(hist, endpoints, now=NOW)
        self.assertIn(
            'healthcheck_status_code{name="health"} 200', metrics)
        self.assertNotIn(
            'healthcheck_status_code{name="db"}', metrics)
        self.assertNotIn(
            'healthcheck_status_code{name="quiet"}', metrics)

    def test_scoped_metrics_serve_only_named_endpoint(self):
        hist = History()
        hist.record(_result("health", status_code=204))
        hist.record(_result("api", status_code=200))
        endpoints = [{"name": "health", "type": "http",
                      "url": "http://example.com"},
                     {"name": "api", "type": "http",
                      "url": "http://example.com"}]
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
            'healthcheck_status_code{name="health"} 204', body)
        self.assertNotIn('name="api"', body)


if __name__ == "__main__":
    unittest.main()
