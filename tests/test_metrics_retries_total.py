"""Tests for the healthcheck_retries_total counter.

Retries spent across the recorded history is a reading the
API reports (retries_total in GET /api/status) but no series
carried, so a scrape could not see a flapping endpoint's
blips — first attempt failed, retry recovered, check recorded
UP — or rate() rising flakiness before it confirms down.
"""

import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer

from healthcheck.checker import CheckResult
from healthcheck.server import make_handler, render_metrics, status_snapshot
from healthcheck.store import History

NOW = 1_700_000_000.0


def _result(name, ok=True, at=NOW, retries=0, **kw):
    return CheckResult(name=name, ok=ok, latency_ms=10.0,
                       retries=retries, checked_at=at, **kw)


class RetriesTotalCounterTests(unittest.TestCase):
    def test_retries_summed_across_history(self):
        hist = History()
        # Recovered blip and a confirmed failure both spent one.
        hist.record(_result("api", retries=1, at=NOW - 120))
        hist.record(_result("api", ok=False, retries=1,
                            error="HTTP 500", at=NOW - 60))
        hist.record(_result("api", retries=0, at=NOW))
        hist.record(_result("health", retries=0))
        endpoints = [{"name": "api"}, {"name": "health"}]
        metrics = render_metrics(hist, endpoints, now=NOW)
        self.assertIn("# HELP healthcheck_retries_total", metrics)
        self.assertIn("# TYPE healthcheck_retries_total counter",
                      metrics)
        self.assertIn(
            'healthcheck_retries_total{name="api"} 2', metrics)
        self.assertIn(
            'healthcheck_retries_total{name="health"} 0', metrics)

    def test_always_present_even_at_zero(self):
        # Like checks_total: never checked is 0, safe to alert on.
        metrics = render_metrics(
            History(), [{"name": "quiet"}], now=NOW)
        self.assertIn(
            'healthcheck_retries_total{name="quiet"} 0', metrics)

    def test_agrees_with_api_status(self):
        hist = History()
        hist.record(_result("api", retries=1, at=NOW - 60))
        hist.record(_result("api", retries=1, at=NOW))
        endpoints = [{"name": "api"}, {"name": "quiet"}]
        snap = status_snapshot(hist, endpoints, now=NOW)
        by_name = {ep["name"]: ep for ep in snap["endpoints"]}
        self.assertEqual(by_name["api"]["retries_total"], 2)
        self.assertEqual(by_name["quiet"]["retries_total"], 0)
        metrics = render_metrics(hist, endpoints, now=NOW)
        self.assertIn(
            'healthcheck_retries_total{name="api"} 2', metrics)
        self.assertIn(
            'healthcheck_retries_total{name="quiet"} 0', metrics)

    def test_scoped_metrics_serve_only_named_endpoint(self):
        hist = History()
        hist.record(_result("api", retries=1))
        hist.record(_result("health", retries=0))
        endpoints = [{"name": "api", "type": "http",
                      "url": "http://example.com"},
                     {"name": "health", "type": "http",
                      "url": "http://example.com"}]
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
            'healthcheck_retries_total{name="api"} 1', body)
        self.assertNotIn('name="health"', body)


if __name__ == "__main__":
    unittest.main()
