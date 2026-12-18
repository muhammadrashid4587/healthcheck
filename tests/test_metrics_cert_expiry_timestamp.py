"""Tests for the healthcheck_cert_expiry_timestamp_seconds gauge.

When the certificate expires is a reading the API reports
(cert_expires_at in GET /api/status) but no series carried, so a
scrape could not alert on an absolute expiry date or show the
exact lapse moment — only on whole days remaining.
"""

import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer

from healthcheck.checker import CheckResult
from healthcheck.server import make_handler, render_metrics, status_snapshot
from healthcheck.store import History

NOW = 1_700_000_000.0
DAY = 86400
GAUGE = "healthcheck_cert_expiry_timestamp_seconds"


def _result(name, ok=True, at=NOW, **kw):
    return CheckResult(name=name, ok=ok, latency_ms=10.0,
                       checked_at=at, error=None if ok else "down",
                       **kw)


class CertExpiryTimestampGaugeTests(unittest.TestCase):
    def test_reports_recorded_expiry(self):
        hist = History()
        expires = NOW + 90 * DAY
        hist.record(_result("api", cert_expires_at=expires))
        metrics = render_metrics(hist, [{"name": "api"}], now=NOW)
        self.assertIn(f"# HELP {GAUGE} ", metrics)
        self.assertIn(f"# TYPE {GAUGE} gauge", metrics)
        self.assertIn(f'{GAUGE}{{name="api"}} {expires}', metrics)

    def test_expired_certificate_still_reported(self):
        # A lapsed cert's expiry is in the past, but it is still
        # the recorded reading — reported, not hidden.
        hist = History()
        expires = NOW - DAY
        hist.record(_result("api", cert_expires_at=expires))
        metrics = render_metrics(hist, [{"name": "api"}], now=NOW)
        self.assertIn(f'{GAUGE}{{name="api"}} {expires}', metrics)

    def test_latest_check_wins(self):
        # A renewed certificate replaces the old expiry: the gauge
        # reads the most recent check, like History.cert_expiry().
        hist = History()
        hist.record(_result("api", at=NOW - DAY,
                            cert_expires_at=NOW + 5 * DAY))
        hist.record(_result("api", cert_expires_at=NOW + 90 * DAY))
        metrics = render_metrics(hist, [{"name": "api"}], now=NOW)
        self.assertIn(f'{GAUGE}{{name="api"}} {NOW + 90 * DAY}',
                      metrics)
        self.assertNotIn(f'{GAUGE}{{name="api"}} {NOW + 5 * DAY}',
                         metrics)

    def test_omitted_without_recorded_expiry(self):
        # Plain http/tcp, never checked, or a check that could not
        # read the peer certificate: omitted, exactly as the API
        # reports null — a 0 would read as expired in 1970.
        hist = History()
        hist.record(_result("web"))
        hist.record(_result("db"))
        endpoints = [{"name": n} for n in ("web", "db", "quiet")]
        metrics = render_metrics(hist, endpoints, now=NOW)
        for name in ("web", "db", "quiet"):
            self.assertNotIn(f'{GAUGE}{{name="{name}"', metrics)

    def test_agrees_with_api_status(self):
        hist = History()
        hist.record(_result("api", cert_expires_at=NOW + 90 * DAY))
        endpoints = [{"name": "api"}, {"name": "quiet"}]
        snap = status_snapshot(hist, endpoints, now=NOW)
        by_name = {ep["name"]: ep for ep in snap["endpoints"]}
        self.assertEqual(by_name["api"]["cert_expires_at"],
                         NOW + 90 * DAY)
        self.assertIsNone(by_name["quiet"]["cert_expires_at"])
        metrics = render_metrics(hist, endpoints, now=NOW)
        self.assertIn(
            f'{GAUGE}{{name="api"}} '
            f'{by_name["api"]["cert_expires_at"]}', metrics)
        self.assertNotIn(f'{GAUGE}{{name="quiet"', metrics)

    def test_label_values_escaped(self):
        hist = History()
        expires = NOW + 90 * DAY
        hist.record(_result('w"eb', cert_expires_at=expires))
        metrics = render_metrics(hist, [{"name": 'w"eb'}], now=NOW)
        self.assertIn(f'{GAUGE}{{name="w\\"eb"}} {expires}', metrics)

    def test_scoped_metrics_serve_only_named_endpoint(self):
        hist = History()
        hist.record(_result("api", cert_expires_at=NOW + 90 * DAY))
        hist.record(_result("health", cert_expires_at=NOW + 30 * DAY))
        endpoints = [{"name": "api", "type": "http",
                      "url": "https://example.com"},
                     {"name": "health", "type": "http",
                      "url": "https://example.com"}]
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
        self.assertIn(f'{GAUGE}{{name="api"}} {NOW + 90 * DAY}', body)
        self.assertNotIn('name="health"', body)


if __name__ == "__main__":
    unittest.main()
