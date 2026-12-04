"""Tests for GET /api/cert-expiry: the certificate-expiry figures
as JSON — the same payload `--cert-expiry-report` prints as text,
per endpoint plus the summary counts — served live from the
dashboard server."""

import json
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

from healthcheck.checker import CheckResult
from healthcheck.server import (cert_expiry_report_payload,
                                cert_expiry_snapshot,
                                render_cert_expiry_report,
                                make_handler)
from healthcheck.store import History

NOW = 1_700_000_000.0
DAY = 24 * 3600


def _result(name, ok, at, **kwargs):
    return CheckResult(name=name, ok=ok, latency_ms=10.0,
                       checked_at=at, **kwargs)


def _history():
    """Same seed as the cert-expiry-report tests: stale's cert
    lapsed 2 days ago; edge expires in 5 days inside its 7-day
    warning window; api expires in 12 days inside its 30-day
    window; far expires in 20 days, outside its 7-day window;
    web expires in 89 days; db never showed a certificate
    (plain TCP)."""
    hist = History()
    hist.record(_result("stale", True, NOW,
                        cert_expires_at=NOW - 2 * DAY))
    hist.record(_result("edge", True, NOW,
                        cert_expires_at=NOW + 5 * DAY))
    hist.record(_result("api", True, NOW,
                        cert_expires_at=NOW + 12 * DAY))
    hist.record(_result("far", True, NOW,
                        cert_expires_at=NOW + 20 * DAY))
    hist.record(_result("web", True, NOW,
                        cert_expires_at=NOW + 89 * DAY))
    hist.record(_result("db", True, NOW))
    return hist


ENDPOINTS = [
    {"name": "stale", "type": "http", "url": "https://example.com"},
    {"name": "edge", "type": "http", "url": "https://example.com",
     "cert_expiry_warn_days": 7},
    {"name": "api", "type": "http", "url": "https://example.com"},
    {"name": "far", "type": "http", "url": "https://example.com",
     "cert_expiry_warn_days": 7},
    {"name": "web", "type": "http", "url": "https://example.com"},
    {"name": "db", "type": "tcp", "host": "127.0.0.1", "port": 5432},
]


class CertExpiryPayloadTests(unittest.TestCase):
    def test_payload_carries_the_snapshot_rows_and_summary(self):
        payload = cert_expiry_report_payload(
            cert_expiry_snapshot(_history(), ENDPOINTS, now=NOW))
        self.assertEqual(payload["generated_at"], NOW)
        self.assertEqual(
            [row["name"] for row in payload["endpoints"]],
            ["stale", "edge", "api", "far", "web", "db"])
        by_name = {row["name"]: row
                   for row in payload["endpoints"]}
        self.assertEqual(by_name["stale"]["days_remaining"], -2)
        self.assertEqual(by_name["edge"]["days_remaining"], 5)
        self.assertEqual(by_name["edge"]["warn_days"], 7)
        self.assertEqual(by_name["api"]["warn_days"], 30)
        self.assertEqual(by_name["api"]["text"], "12d (soon)")
        self.assertIsNone(by_name["db"]["expires_at"])
        self.assertIsNone(by_name["db"]["days_remaining"])
        # 1 expired, 2 expiring soon, 2 ok, 1 unknown.
        self.assertEqual(payload["summary"],
                         {"expired": 1, "expiring_soon": 2,
                          "ok": 2, "unknown": 1})

    def test_summary_matches_the_text_report(self):
        # The payload and the text report read the same snapshot
        # and the same counting, so the summary line the report
        # prints must agree with the payload's summary.
        snapshot = cert_expiry_snapshot(_history(), ENDPOINTS,
                                        now=NOW)
        text = render_cert_expiry_report(snapshot)
        payload = cert_expiry_report_payload(snapshot)
        summary = payload["summary"]
        self.assertIn(
            f"  Summary: {summary['expired']} expired, "
            f"{summary['expiring_soon']} expiring soon, "
            f"{summary['ok']} ok, {summary['unknown']} unknown",
            text)

    def test_all_unknown_payload_is_all_unknown(self):
        payload = cert_expiry_report_payload(
            cert_expiry_snapshot(History(), ENDPOINTS, now=NOW))
        self.assertEqual(payload["summary"],
                         {"expired": 0, "expiring_soon": 0,
                          "ok": 0, "unknown": 6})
        self.assertTrue(all(row["days_remaining"] is None
                            for row in payload["endpoints"]))


class CertExpiryApiTests(unittest.TestCase):
    def setUp(self):
        # Live seed, checked relative to now so the countdowns
        # hold: stale lapsed just under 2 days ago, edge expires
        # in 5 days, api in 12 days, web in 89 days, db never
        # showed a certificate. The one-hour buffer keeps the
        # whole-day floors from slipping while the request runs.
        now = time.time()
        hist = History()
        hist.record(_result("stale", True, now,
                            cert_expires_at=now - 2 * DAY + 3600))
        hist.record(_result("edge", True, now,
                            cert_expires_at=now + 5 * DAY + 3600))
        hist.record(_result("api", True, now,
                            cert_expires_at=now + 12 * DAY + 3600))
        hist.record(_result("web", True, now,
                            cert_expires_at=now + 89 * DAY + 3600))
        hist.record(_result("db", True, now))
        self.history = hist
        self.endpoints = [
            {"name": "stale", "type": "http",
             "url": "https://example.com"},
            {"name": "edge", "type": "http",
             "url": "https://example.com",
             "cert_expiry_warn_days": 7},
            {"name": "api", "type": "http",
             "url": "https://example.com"},
            {"name": "web", "type": "http",
             "url": "https://example.com"},
            {"name": "db", "type": "tcp", "host": "127.0.0.1",
             "port": 5432},
        ]
        self.server = ThreadingHTTPServer(
            ("127.0.0.1", 0),
            make_handler(self.history, self.endpoints))
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever,
                         daemon=True).start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def _get(self, path):
        with urllib.request.urlopen(
                f"http://127.0.0.1:{self.port}{path}") as resp:
            return (resp.status,
                    resp.headers.get("Content-Type"),
                    resp.read().decode("utf-8"))

    def test_served_over_http_matches_the_snapshot(self):
        status, content_type, body = self._get("/api/cert-expiry")
        self.assertEqual(status, 200)
        self.assertIn("application/json", content_type)
        payload = json.loads(body)
        expected = cert_expiry_report_payload(
            cert_expiry_snapshot(self.history, self.endpoints))
        self.assertEqual(
            [row["name"] for row in payload["endpoints"]],
            ["stale", "edge", "api", "web", "db"])
        by_name = {row["name"]: row
                   for row in payload["endpoints"]}
        self.assertEqual(by_name["stale"]["days_remaining"], -2)
        self.assertEqual(by_name["stale"]["text"], "expired")
        self.assertEqual(by_name["edge"]["days_remaining"], 5)
        self.assertEqual(by_name["edge"]["text"], "5d (soon)")
        self.assertEqual(by_name["api"]["days_remaining"], 12)
        self.assertEqual(by_name["web"]["days_remaining"], 89)
        self.assertIsNone(by_name["db"]["expires_at"])
        self.assertIsNone(by_name["db"]["days_remaining"])
        self.assertEqual(payload["summary"],
                         {"expired": 1, "expiring_soon": 2,
                          "ok": 1, "unknown": 1})
        self.assertAlmostEqual(payload["generated_at"],
                               expected["generated_at"], delta=5)

    def test_endpoint_filter_serves_one_row(self):
        status, _, body = self._get("/api/cert-expiry?endpoint=api")
        self.assertEqual(status, 200)
        payload = json.loads(body)
        self.assertEqual([row["name"]
                          for row in payload["endpoints"]], ["api"])
        self.assertEqual(payload["endpoints"][0]["days_remaining"],
                         12)
        # The summary counts only the rows actually served.
        self.assertEqual(payload["summary"],
                         {"expired": 0, "expiring_soon": 1,
                          "ok": 0, "unknown": 0})

    def test_unknown_endpoint_is_a_400_with_a_json_error(self):
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(
                f"http://127.0.0.1:{self.port}/api/cert-expiry"
                "?endpoint=nope")
        self.assertEqual(ctx.exception.code, 400)
        self.assertIn("application/json",
                      ctx.exception.headers.get("Content-Type"))
        error = json.loads(ctx.exception.read().decode("utf-8"))
        self.assertIn("error", error)
        self.assertIn("nope", error["error"])


if __name__ == "__main__":
    unittest.main()
