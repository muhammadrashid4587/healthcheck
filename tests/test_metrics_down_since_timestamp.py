"""Tests for the healthcheck_down_since_timestamp_seconds gauge.

When the current outage began is a reading the API reports
(down_since in GET /api/status) but no series carried, so a
scrape could not age an outage against an absolute start time
or alert on outages older than a threshold from the start
timestamp itself.
"""

import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer

from healthcheck.checker import CheckResult
from healthcheck.server import make_handler, render_metrics, status_snapshot
from healthcheck.store import History

NOW = 1_700_000_000.0
GAUGE = "healthcheck_down_since_timestamp_seconds"


def _result(name, ok=True, at=NOW, **kw):
    return CheckResult(name=name, ok=ok, latency_ms=10.0,
                       checked_at=at, error=None if ok else "down",
                       **kw)


class DownSinceTimestampGaugeTests(unittest.TestCase):
    def test_reports_first_failure_in_current_run(self):
        hist = History()
        hist.record(_result("api", at=NOW - 3600))
        hist.record(_result("api", ok=False, at=NOW - 600))
        hist.record(_result("api", ok=False, at=NOW - 300))
        metrics = render_metrics(hist, [{"name": "api"}], now=NOW)
        self.assertIn(f"# HELP {GAUGE} ", metrics)
        self.assertIn(f"# TYPE {GAUGE} gauge", metrics)
        self.assertIn(f'{GAUGE}{{name="api"}} {NOW - 600}', metrics)

    def test_unconfirmed_failures_start_the_clock(self):
        # The outage began when checks first failed, not when the
        # flap threshold confirmed it.
        hist = History()
        hist.record(_result("api", ok=False, at=NOW - 600,
                            unconfirmed=True))
        hist.record(_result("api", ok=False, at=NOW - 300))
        metrics = render_metrics(hist, [{"name": "api"}], now=NOW)
        self.assertIn(f'{GAUGE}{{name="api"}} {NOW - 600}', metrics)

    def test_omitted_when_not_down(self):
        # Up, never checked, skipped, and maintenance endpoints
        # have no outage start: omitted, exactly as the API
        # reports null — a 0 would read as down since 1970.
        hist = History()
        hist.record(_result("web", at=NOW - 60))
        hist.record(_result("blocked", ok=False, skipped=True,
                            depends_on="db", at=NOW - 60))
        hist.record(_result("maint", ok=False, maintenance=True,
                            at=NOW - 60))
        hist.record(_result("recovered", ok=False, at=NOW - 600))
        hist.record(_result("recovered", at=NOW - 60))
        endpoints = [{"name": n} for n in
                     ("web", "quiet", "blocked", "maint",
                      "recovered")]
        metrics = render_metrics(hist, endpoints, now=NOW)
        for name in ("web", "quiet", "blocked", "maint",
                     "recovered"):
            self.assertNotIn(f'{GAUGE}{{name="{name}"', metrics)

    def test_agrees_with_api_status(self):
        hist = History()
        hist.record(_result("api", ok=False, at=NOW - 600))
        endpoints = [{"name": "api"}, {"name": "quiet"}]
        snap = status_snapshot(hist, endpoints, now=NOW)
        by_name = {ep["name"]: ep for ep in snap["endpoints"]}
        self.assertEqual(by_name["api"]["down_since"], NOW - 600)
        self.assertIsNone(by_name["quiet"]["down_since"])
        metrics = render_metrics(hist, endpoints, now=NOW)
        self.assertIn(
            f'{GAUGE}{{name="api"}} '
            f'{by_name["api"]["down_since"]}', metrics)
        self.assertNotIn(f'{GAUGE}{{name="quiet"', metrics)

    def test_label_values_escaped(self):
        hist = History()
        hist.record(_result('w"eb', ok=False, at=NOW - 60))
        metrics = render_metrics(hist, [{"name": 'w"eb'}], now=NOW)
        self.assertIn(f'{GAUGE}{{name="w\\"eb"}} {NOW - 60}',
                      metrics)

    def test_scoped_metrics_serve_only_named_endpoint(self):
        hist = History()
        hist.record(_result("api", ok=False, at=NOW - 600))
        hist.record(_result("health", ok=False, at=NOW - 300))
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
        self.assertIn(f'{GAUGE}{{name="api"}} {NOW - 600}', body)
        self.assertNotIn('name="health"', body)


if __name__ == "__main__":
    unittest.main()
