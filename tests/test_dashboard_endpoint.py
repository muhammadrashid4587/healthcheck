"""Tests for ?endpoint=NAME filtering on the dashboard GET /."""

import json
import re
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


class DashboardEndpointFilterTests(unittest.TestCase):
    def setUp(self):
        self.history = History()
        self.history.record(CheckResult(
            name="web", ok=True, latency_ms=12.5,
            checked_at=1_700_000_000.0))
        # db has an outage, so the unscoped dashboard carries a
        # Recent incidents subsection for it.
        self.history.record(CheckResult(
            name="db", ok=False, latency_ms=12.5,
            checked_at=1_700_000_060.0))
        self.history.record(CheckResult(
            name="db", ok=True, latency_ms=12.5,
            checked_at=1_700_000_180.0))
        self.server = ThreadingHTTPServer(
            ("127.0.0.1", 0),
            make_handler(
                self.history, [WEB, DB],
                status_page_sources=[
                    {"label": "other", "path": "other.json"}]))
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

    def test_scoped_dashboard_serves_only_named_endpoint(self):
        status, content_type, body = self._get("/?endpoint=web")
        self.assertEqual(status, 200)
        self.assertIn("text/html", content_type)
        self.assertIn("<td>web</td>", body)
        # No row or incidents subsection for the other endpoint.
        self.assertNotIn("<td>db</td>", body)
        self.assertNotIn("<h3>db</h3>", body)
        self.assertNotIn("Recent incidents", body)
        # The status page sources section is page chrome, like
        # the sources list GET /api/status keeps when scoped.
        self.assertIn("Status page sources", body)

    def test_scoped_row_matches_unscoped_row(self):
        _, _, scoped = self._get("/?endpoint=db")
        _, _, unscoped = self._get("/")
        self.assertIn("<h3>db</h3>", scoped)
        row = re.search(r"<tr><td>db</td>.*?</tr>", scoped)
        self.assertIsNotNone(row)
        self.assertIn(row.group(0), unscoped)

    def test_unknown_endpoint_is_400_json_error(self):
        status, content_type, body = self._get("/?endpoint=nope")
        self.assertEqual(status, 400)
        self.assertIn("application/json", content_type)
        self.assertEqual(json.loads(body),
                         {"error": "unknown endpoint 'nope'"})

    def test_blank_endpoint_is_treated_as_absent(self):
        status, _, body = self._get("/?endpoint=")
        self.assertEqual(status, 200)
        self.assertIn("<td>web</td>", body)
        self.assertIn("<td>db</td>", body)

    def test_unknown_path_still_404s_with_query(self):
        status, _, _ = self._get("/nope?endpoint=web")
        self.assertEqual(status, 404)


if __name__ == "__main__":
    unittest.main()
