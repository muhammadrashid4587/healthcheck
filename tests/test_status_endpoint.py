"""Tests for ?endpoint=NAME filtering on GET /api/status: the
live twin of `--status --endpoint NAME` (0.105.0), so a script
polling the live endpoint can ask for one endpoint the way the
flag can."""

import json
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

from healthcheck.checker import CheckResult
from healthcheck.server import make_handler, status_snapshot
from healthcheck.store import History


def _result(name, ok, at, **kwargs):
    return CheckResult(name=name, ok=ok, latency_ms=12.5,
                       checked_at=at, **kwargs)


WEB = {"name": "web", "type": "http", "url": "http://example.com"}
DB = {"name": "db", "type": "tcp", "host": "127.0.0.1", "port": 5432}
SOURCES = [{"label": "eu", "path": "eu-history.json"}]


class StatusEndpointFilterTests(unittest.TestCase):
    def setUp(self):
        now = time.time()
        self.history = History()
        self.history.record(_result("web", True, now - 5))
        self.history.record(_result("db", False, now - 5))
        self.endpoints = [WEB, DB]
        self.server = ThreadingHTTPServer(
            ("127.0.0.1", 0),
            make_handler(self.history, self.endpoints,
                         status_page_sources=SOURCES))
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

    def test_unfiltered_still_serves_every_endpoint(self):
        status, content_type, body = self._get("/api/status")
        self.assertEqual(status, 200)
        self.assertIn("application/json", content_type)
        payload = json.loads(body)
        self.assertEqual(
            [ep["name"] for ep in payload["endpoints"]],
            ["web", "db"])
        self.assertEqual(payload["status_page_sources"], SOURCES)

    def test_endpoint_filter_serves_only_that_row(self):
        status, _, body = self._get("/api/status?endpoint=db")
        self.assertEqual(status, 200)
        payload = json.loads(body)
        self.assertEqual(
            [ep["name"] for ep in payload["endpoints"]], ["db"])
        self.assertEqual(payload["endpoints"][0]["status"], "DOWN")
        # Sources still pass through, like the scoped --status.
        self.assertEqual(payload["status_page_sources"], SOURCES)

    def test_filtered_row_matches_the_unfiltered_row(self):
        # Same shared status_snapshot over just the named
        # endpoint, so the row can never disagree with the
        # unfiltered payload's row for the same history.
        _, _, body = self._get("/api/status?endpoint=web")
        filtered = json.loads(body)["endpoints"][0]
        expected = status_snapshot(
            self.history, [WEB],
            status_page_sources=SOURCES)["endpoints"][0]
        # Time-derived fields (downtime windows, cooldown
        # remaining) may tick between the two builds; the
        # identity/status fields must match exactly.
        for field in ("name", "status", "uptime_pct",
                      "latency_ms", "last_checked_at"):
            self.assertEqual(filtered[field], expected[field], field)
        self.assertEqual(filtered["status"], "UP")

    def test_unknown_endpoint_is_a_400_with_a_json_error(self):
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._get("/api/status?endpoint=nope")
        self.assertEqual(ctx.exception.code, 400)
        self.assertIn("application/json",
                      ctx.exception.headers.get("Content-Type"))
        payload = json.loads(ctx.exception.read().decode("utf-8"))
        self.assertEqual(payload, {"error": "unknown endpoint 'nope'"})


if __name__ == "__main__":
    unittest.main()
