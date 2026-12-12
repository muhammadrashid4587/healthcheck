"""Tests for the healthcheck_alert_cooldown_seconds gauge.

The per-endpoint re-page cooldown decides how often a
still-down endpoint pages again, and GET /api/status reports
it, but the cooldown itself had no series, so a scrape could
not see the re-page cadence in force without hardcoding a
copy of each endpoint's alert_cooldown_s config.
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


class AlertCooldownGaugeTests(unittest.TestCase):
    def test_configured_cooldowns_rendered(self):
        hist = History()
        hist.record(_result("api"))
        hist.record(_result("web"))
        endpoints = [
            {"name": "api", "alert_cooldown_s": 300},
            {"name": "web", "alert_cooldown_s": 90.5},
        ]
        metrics = render_metrics(hist, endpoints, now=NOW)
        self.assertIn("# HELP healthcheck_alert_cooldown_seconds",
                      metrics)
        self.assertIn(
            "# TYPE healthcheck_alert_cooldown_seconds gauge",
            metrics)
        # The configured cooldown itself, as GET /api/status
        # reports it.
        self.assertIn(
            'healthcheck_alert_cooldown_seconds{name="api"} 300',
            metrics)
        self.assertIn(
            'healthcheck_alert_cooldown_seconds{name="web"} 90.5',
            metrics)

    def test_omitted_without_cooldown(self):
        # No cooldown means one page per outage; there is no
        # default to report.
        hist = History()
        hist.record(_result("plain"))
        metrics = render_metrics(hist, [{"name": "plain"}], now=NOW)
        self.assertNotIn(
            'healthcheck_alert_cooldown_seconds{name="plain"}',
            metrics)

    def test_present_even_without_data(self):
        # The cooldown is config, not a reading — like the
        # max-latency gauge — so a never-checked endpoint
        # still carries it.
        hist = History()
        metrics = render_metrics(
            hist, [{"name": "quiet", "alert_cooldown_s": 600}],
            now=NOW)
        self.assertIn(
            'healthcheck_alert_cooldown_seconds{name="quiet"} 600',
            metrics)
        self.assertNotIn('healthcheck_up{name="quiet"}', metrics)

    def test_agrees_with_api_status(self):
        hist = History()
        hist.record(_result("api"))
        endpoints = [{"name": "api", "alert_cooldown_s": 300},
                     {"name": "plain"}]
        snap = status_snapshot(hist, endpoints, now=NOW)
        by_name = {ep["name"]: ep for ep in snap["endpoints"]}
        self.assertEqual(by_name["api"]["alert_cooldown_s"], 300)
        self.assertIsNone(by_name["plain"]["alert_cooldown_s"])
        metrics = render_metrics(hist, endpoints, now=NOW)
        self.assertIn(
            'healthcheck_alert_cooldown_seconds{name="api"} 300',
            metrics)
        self.assertNotIn(
            'healthcheck_alert_cooldown_seconds{name="plain"}',
            metrics)

    def test_scoped_metrics_serve_only_named_endpoint(self):
        # ?endpoint=NAME scopes every series, this gauge
        # included, via the shared _scoped_endpoints filter.
        hist = History()
        hist.record(_result("api"))
        hist.record(_result("db"))
        endpoints = [{"name": "api", "type": "http",
                      "url": "http://example.com",
                      "alert_cooldown_s": 300},
                     {"name": "db", "type": "tcp",
                      "host": "127.0.0.1", "port": 5432,
                      "alert_cooldown_s": 60}]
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
            'healthcheck_alert_cooldown_seconds{name="api"} 300',
            body)
        self.assertNotIn('name="db"', body)


if __name__ == "__main__":
    unittest.main()
