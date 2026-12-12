"""Tests for the healthcheck_retries gauge.

Retries spent on the most recent check is a reading the API
reports (retries in GET /api/status) but, unlike its
healthcheck_retries_total twin, no series carried, so a scrape
could not see whether the latest check only passed on its retry.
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


class RetriesGaugeTests(unittest.TestCase):
    def test_reports_most_recent_check_only(self):
        hist = History()
        # Recovered blip, then a clean check: latest is 0 even
        # though the total across history is 1.
        hist.record(_result("api", retries=1, at=NOW - 60))
        hist.record(_result("api", retries=0, at=NOW))
        # Latest check only passed on its retry.
        hist.record(_result("health", retries=1, at=NOW))
        # Retry failed too: still 1, recorded DOWN.
        hist.record(_result("db", ok=False, retries=1,
                            error="HTTP 500", at=NOW))
        endpoints = [{"name": "api"}, {"name": "health"},
                     {"name": "db"}]
        metrics = render_metrics(hist, endpoints, now=NOW)
        self.assertIn("# HELP healthcheck_retries ", metrics)
        self.assertIn("# TYPE healthcheck_retries gauge", metrics)
        self.assertIn('healthcheck_retries{name="api"} 0', metrics)
        self.assertIn('healthcheck_retries{name="health"} 1', metrics)
        self.assertIn('healthcheck_retries{name="db"} 1', metrics)
        # The total twin still sums the whole recorded history.
        self.assertIn(
            'healthcheck_retries_total{name="api"} 1', metrics)

    def test_omitted_when_never_checked(self):
        # No data is not a clean first attempt — the same null
        # the API reports there, unlike retries_total's 0.
        metrics = render_metrics(
            History(), [{"name": "quiet"}], now=NOW)
        self.assertNotIn('healthcheck_retries{name="quiet"}', metrics)
        self.assertIn(
            'healthcheck_retries_total{name="quiet"} 0', metrics)

    def test_skipped_and_maintenance_rounds_report_zero(self):
        # The API reports retries for those rounds (no check ran,
        # so no retry was spent), so the gauge does too.
        hist = History()
        hist.record(_result("api", ok=False, skipped=True,
                            depends_on="db", at=NOW - 60))
        hist.record(_result("db", ok=False, maintenance=True,
                            at=NOW - 30))
        endpoints = [{"name": "api"}, {"name": "db"}]
        metrics = render_metrics(hist, endpoints, now=NOW)
        self.assertIn('healthcheck_retries{name="api"} 0', metrics)
        self.assertIn('healthcheck_retries{name="db"} 0', metrics)

    def test_agrees_with_api_status(self):
        hist = History()
        hist.record(_result("api", retries=1, at=NOW))
        endpoints = [{"name": "api"}, {"name": "quiet"}]
        snap = status_snapshot(hist, endpoints, now=NOW)
        by_name = {ep["name"]: ep for ep in snap["endpoints"]}
        self.assertEqual(by_name["api"]["retries"], 1)
        self.assertIsNone(by_name["quiet"]["retries"])
        metrics = render_metrics(hist, endpoints, now=NOW)
        self.assertIn(
            f'healthcheck_retries{{name="api"}} '
            f'{by_name["api"]["retries"]}', metrics)
        self.assertNotIn('healthcheck_retries{name="quiet"}', metrics)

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
        self.assertIn('healthcheck_retries{name="api"} 1', body)
        self.assertNotIn('name="health"', body)


if __name__ == "__main__":
    unittest.main()
