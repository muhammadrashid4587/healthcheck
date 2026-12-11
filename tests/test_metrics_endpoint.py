"""Tests for ?endpoint=NAME filtering on GET /metrics."""

import json
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

from healthcheck.checker import CheckResult
from healthcheck.server import make_handler
from healthcheck.store import History

WEB = {"name": "web", "type": "http", "url": "http://example.com"}
DB = {"name": "db", "type": "tcp", "host": "127.0.0.1", "port": 5432}


class MetricsEndpointFilterTests(unittest.TestCase):
    def setUp(self):
        self.history = History()
        for name, ok in (("web", True), ("db", False)):
            self.history.record(CheckResult(
                name=name, ok=ok, latency_ms=12.5,
                checked_at=1_700_000_000.0))
        self.server = ThreadingHTTPServer(
            ("127.0.0.1", 0),
            make_handler(self.history, [WEB, DB]))
        self.port = self.server.server_address[1]
        threading.Thread(
            target=self.server.serve_forever, daemon=True).start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def _get(self, path):
        try:
            with urllib.request.urlopen(
                    f"http://127.0.0.1:{self.port}{path}") as resp:
                return (resp.status, resp.headers.get("Content-Type"),
                        resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return (exc.code, exc.headers.get("Content-Type"),
                    exc.read().decode("utf-8"))

    def test_scoped_metrics_serve_only_named_endpoint(self):
        status, content_type, body = self._get("/metrics?endpoint=web")
        self.assertEqual(status, 200)
        self.assertIn("text/plain", content_type)
        self.assertIn('healthcheck_up{name="web"} 1', body)
        # No series for the other endpoint leaks into the scrape.
        self.assertNotIn('name="db"', body)

    def test_scoped_metrics_match_unscoped_series_for_endpoint(self):
        _, _, scoped = self._get("/metrics?endpoint=db")
        _, _, unscoped = self._get("/metrics")
        self.assertIn('healthcheck_up{name="db"} 0', scoped)
        for line in scoped.splitlines():
            if line and not line.startswith("#"):
                self.assertIn(line, unscoped.splitlines())

    def test_unknown_endpoint_is_400_json_error(self):
        status, content_type, body = self._get("/metrics?endpoint=nope")
        self.assertEqual(status, 400)
        self.assertIn("application/json", content_type)
        self.assertEqual(json.loads(body),
                         {"error": "unknown endpoint 'nope'"})

    def test_blank_endpoint_is_treated_as_absent(self):
        status, _, body = self._get("/metrics?endpoint=")
        self.assertEqual(status, 200)
        self.assertIn('name="web"', body)
        self.assertIn('name="db"', body)


if __name__ == "__main__":
    unittest.main()
