"""Tests for the healthcheck_last_checked_timestamp_seconds gauge.

When the most recent check ran is a reading the API reports
(last_checked_at in GET /api/status) but no series carried, so
a scrape could not alert on a stale monitor that stopped
checking an endpoint while its last reading still shows UP.
"""

import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer

from healthcheck.checker import CheckResult
from healthcheck.server import make_handler, render_metrics, status_snapshot
from healthcheck.store import History

NOW = 1_700_000_000.0


def _result(name, ok=True, at=NOW, **kw):
    return CheckResult(name=name, ok=ok, latency_ms=10.0,
                       checked_at=at, **kw)


class LastCheckedTimestampGaugeTests(unittest.TestCase):
    def test_reports_most_recent_round(self):
        hist = History()
        hist.record(_result("api", at=NOW - 120))
        hist.record(_result("api", at=NOW - 60))
        hist.record(_result("health", ok=False, error="HTTP 500",
                            at=NOW - 30))
        endpoints = [{"name": "api"}, {"name": "health"}]
        metrics = render_metrics(hist, endpoints, now=NOW)
        self.assertIn(
            "# HELP healthcheck_last_checked_timestamp_seconds",
            metrics)
        self.assertIn(
            "# TYPE healthcheck_last_checked_timestamp_seconds gauge",
            metrics)
        self.assertIn(
            'healthcheck_last_checked_timestamp_seconds'
            f'{{name="api"}} {NOW - 60}', metrics)
        self.assertIn(
            'healthcheck_last_checked_timestamp_seconds'
            f'{{name="health"}} {NOW - 30}', metrics)

    def test_omitted_when_never_checked(self):
        # No data is not a timestamp, and 0 would read as 1970 —
        # the same null the API reports there.
        metrics = render_metrics(
            History(), [{"name": "quiet"}], now=NOW)
        self.assertNotIn(
            'healthcheck_last_checked_timestamp_seconds'
            '{name="quiet"}', metrics)

    def test_skipped_and_maintenance_rounds_still_report(self):
        # The API reports last_checked_at for those rounds (the
        # round was recorded even though the check never ran),
        # so the gauge does too.
        hist = History()
        hist.record(_result("api", ok=False, skipped=True,
                            depends_on="db", at=NOW - 60))
        hist.record(_result("db", ok=False, maintenance=True,
                            at=NOW - 30))
        endpoints = [{"name": "api"}, {"name": "db"}]
        metrics = render_metrics(hist, endpoints, now=NOW)
        self.assertIn(
            'healthcheck_last_checked_timestamp_seconds'
            f'{{name="api"}} {NOW - 60}', metrics)
        self.assertIn(
            'healthcheck_last_checked_timestamp_seconds'
            f'{{name="db"}} {NOW - 30}', metrics)

    def test_agrees_with_api_status(self):
        hist = History()
        hist.record(_result("api", at=NOW - 60))
        endpoints = [{"name": "api"}, {"name": "quiet"}]
        snap = status_snapshot(hist, endpoints, now=NOW)
        by_name = {ep["name"]: ep for ep in snap["endpoints"]}
        self.assertEqual(by_name["api"]["last_checked_at"], NOW - 60)
        self.assertIsNone(by_name["quiet"]["last_checked_at"])
        metrics = render_metrics(hist, endpoints, now=NOW)
        self.assertIn(
            'healthcheck_last_checked_timestamp_seconds'
            f'{{name="api"}} {by_name["api"]["last_checked_at"]}',
            metrics)
        self.assertNotIn(
            'healthcheck_last_checked_timestamp_seconds'
            '{name="quiet"}', metrics)

    def test_scoped_metrics_serve_only_named_endpoint(self):
        hist = History()
        hist.record(_result("api"))
        hist.record(_result("health"))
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
            'healthcheck_last_checked_timestamp_seconds'
            f'{{name="api"}} {NOW}', body)
        self.assertNotIn('name="health"', body)


if __name__ == "__main__":
    unittest.main()
