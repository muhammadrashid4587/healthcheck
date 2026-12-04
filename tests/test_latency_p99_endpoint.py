"""Tests for GET /api/latency-p99: the windowed p99 latency report
over HTTP — the same JSON payload as `--latency-p99-report
--latency-p99-format json`, served live from the dashboard server."""

import json
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

from healthcheck.checker import CheckResult
from healthcheck.server import (latency_p99_report_payload,
                                latency_p99_snapshot, make_handler,
                                render_latency_p99_report_json)
from healthcheck.store import History


def _result(name, latency, at):
    return CheckResult(name=name, ok=True, latency_ms=latency,
                       checked_at=at)


def _history():
    """Seed, checked just now so the 24-hour window covers them:
    slow's p99 is 2012.3 ms over its 1500 ms threshold; ok's is
    210.0 ms, inside it; nodata has a threshold but no recorded
    latencies; plain has no threshold at all."""
    now = time.time()
    hist = History()
    hist.record(_result("slow", 2012.3, now))
    hist.record(_result("ok", 210.0, now))
    hist.record(_result("plain", 50.0, now))
    return hist


ENDPOINTS = [
    {"name": "slow", "type": "http", "url": "https://example.com",
     "latency_p99_threshold_ms": 1500},
    {"name": "ok", "type": "http", "url": "https://example.com",
     "latency_p99_threshold_ms": 1500},
    {"name": "nodata", "type": "http", "url": "https://example.com",
     "latency_p99_threshold_ms": 1500},
    {"name": "plain", "type": "tcp", "host": "127.0.0.1", "port": 5432},
]


class LatencyP99PayloadTests(unittest.TestCase):
    def test_payload_matches_the_json_export(self):
        history = _history()
        snapshot = latency_p99_snapshot(history, ENDPOINTS)
        exported = json.loads(
            render_latency_p99_report_json(snapshot))
        self.assertEqual(
            latency_p99_report_payload(snapshot), exported)

    def test_payload_rows_and_summary(self):
        payload = latency_p99_report_payload(
            latency_p99_snapshot(_history(), ENDPOINTS))
        self.assertEqual(
            [row["name"] for row in payload["endpoints"]],
            ["slow", "ok", "nodata", "plain"])
        by_name = {row["name"]: row
                   for row in payload["endpoints"]}
        self.assertEqual(by_name["slow"]["p99_ms"], 2012.3)
        self.assertEqual(by_name["slow"]["threshold_ms"], 1500)
        self.assertTrue(by_name["slow"]["alert"])
        self.assertEqual(by_name["slow"]["text"],
                         "ALERT 2012.3 > 1500 ms")
        self.assertFalse(by_name["ok"]["alert"])
        self.assertEqual(by_name["ok"]["text"], "p99 210.0 / 1500 ms")
        self.assertIsNone(by_name["nodata"]["p99_ms"])
        self.assertFalse(by_name["nodata"]["alert"])
        self.assertIsNone(by_name["plain"]["threshold_ms"])
        self.assertEqual(payload["summary"],
                         {"alerting": 1, "within_threshold": 1,
                          "no_data": 1, "no_threshold": 1})
        self.assertIsInstance(payload["generated_at"], float)


class LatencyP99ApiTests(unittest.TestCase):
    def setUp(self):
        self.history = _history()
        self.server = ThreadingHTTPServer(
            ("127.0.0.1", 0), make_handler(self.history, ENDPOINTS))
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

    def test_served_over_http_matches_the_payload(self):
        status, content_type, body = self._get("/api/latency-p99")
        self.assertEqual(status, 200)
        self.assertIn("application/json", content_type)
        payload = json.loads(body)
        expected = latency_p99_report_payload(
            latency_p99_snapshot(self.history, ENDPOINTS))
        # generated_at is stamped when each side builds its
        # snapshot, so it can differ by a hair; the rows and the
        # summary are what must agree.
        self.assertEqual(payload["endpoints"],
                         expected["endpoints"])
        self.assertEqual(payload["summary"], expected["summary"])
        self.assertAlmostEqual(payload["generated_at"],
                               expected["generated_at"], delta=5)
        self.assertEqual(payload["summary"]["alerting"], 1)

    def test_endpoint_filter_serves_one_row(self):
        status, _, body = self._get("/api/latency-p99?endpoint=slow")
        self.assertEqual(status, 200)
        payload = json.loads(body)
        self.assertEqual([row["name"]
                          for row in payload["endpoints"]], ["slow"])
        self.assertEqual(payload["endpoints"][0]["p99_ms"], 2012.3)
        self.assertTrue(payload["endpoints"][0]["alert"])
        self.assertEqual(payload["summary"],
                         {"alerting": 1, "within_threshold": 0,
                          "no_data": 0, "no_threshold": 0})

    def test_unknown_endpoint_is_a_400_with_a_json_error(self):
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(
                f"http://127.0.0.1:{self.port}/api/latency-p99"
                "?endpoint=nope")
        self.assertEqual(ctx.exception.code, 400)
        self.assertIn("application/json",
                      ctx.exception.headers.get("Content-Type"))
        error = json.loads(ctx.exception.read().decode("utf-8"))
        self.assertIn("error", error)
        self.assertIn("nope", error["error"])

    def test_window_hours_narrows_the_lookback(self):
        # slow's slow check is 2 hours old, its fast one just now:
        # the default 24-hour window sees the slow one (p99 2012.3,
        # alerting), while ?window_hours=1 only sees the fast one.
        now = time.time()
        hist = History()
        hist.record(_result("slow", 2012.3, now - 2 * 3600))
        hist.record(_result("slow", 210.0, now))
        server = ThreadingHTTPServer(
            ("127.0.0.1", 0),
            make_handler(hist, [ENDPOINTS[0]]))
        port = server.server_address[1]
        threading.Thread(target=server.serve_forever,
                         daemon=True).start()
        try:
            with urllib.request.urlopen(
                    f"http://127.0.0.1:{port}/api/latency-p99"
                    "?window_hours=1") as resp:
                payload = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(payload["endpoints"][0]["p99_ms"],
                             210.0)
            self.assertFalse(payload["endpoints"][0]["alert"])
            self.assertEqual(payload["window_hours"], 1)
        finally:
            server.shutdown()
            server.server_close()

    def test_bad_window_is_a_400_with_a_json_error(self):
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(
                f"http://127.0.0.1:{self.port}/api/latency-p99"
                "?window_hours=0")
        self.assertEqual(ctx.exception.code, 400)
        error = json.loads(ctx.exception.read().decode("utf-8"))
        self.assertIn("error", error)


if __name__ == "__main__":
    unittest.main()
