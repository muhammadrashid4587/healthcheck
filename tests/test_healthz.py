"""Tests for the GET /healthz liveness endpoint."""

import json
import threading
import time
import unittest
import urllib.request
from http.server import ThreadingHTTPServer

from healthcheck import __version__
from healthcheck.checker import CheckResult
from healthcheck.server import healthz_payload, make_handler
from healthcheck.store import History


def _result(name, ok, latency_ms=12.5):
    return CheckResult(name=name, ok=ok, latency_ms=latency_ms,
                       checked_at=1_700_000_000.0)


class HealthzPayloadTests(unittest.TestCase):
    def test_payload_reports_status_version_uptime_and_endpoints(self):
        payload = healthz_payload(
            1_700_000_000.0,
            [{"name": "web", "type": "http", "url": "http://example.com"},
             {"name": "db", "type": "tcp", "host": "127.0.0.1",
              "port": 5432}],
            now=1_700_000_600.0)
        self.assertEqual(payload, {
            "status": "ok",
            "version": __version__,
            "started_at": 1_700_000_000.0,
            "uptime_seconds": 600.0,
            "endpoints": 2,
        })

    def test_payload_uptime_is_never_negative(self):
        # A clock that steps backwards still reports 0, not a
        # negative uptime.
        payload = healthz_payload(1_700_000_600.0, [],
                                  now=1_700_000_000.0)
        self.assertEqual(payload["uptime_seconds"], 0.0)
        self.assertEqual(payload["endpoints"], 0)


class HealthzEndpointTests(unittest.TestCase):
    def setUp(self):
        self.history = History()
        self.history.record(_result("web", True))
        self.history.record(_result("db", False))
        self.endpoints = [
            {"name": "web", "type": "http", "url": "http://example.com"},
            {"name": "db", "type": "tcp", "host": "127.0.0.1", "port": 5432},
        ]
        self.server = ThreadingHTTPServer(
            ("127.0.0.1", 0),
            make_handler(self.history, self.endpoints,
                         started_at=1_700_000_000.0))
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

    def test_healthz_answers_ok_with_the_server_start_time(self):
        status, content_type, body = self._get("/healthz")
        self.assertEqual(status, 200)
        self.assertIn("application/json", content_type)
        payload = json.loads(body)
        self.assertEqual(payload["status"], "ok")
        self.assertEqual(payload["version"], __version__)
        self.assertEqual(payload["started_at"], 1_700_000_000.0)
        self.assertEqual(payload["endpoints"], 2)
        # Uptime runs from the passed start time to now.
        self.assertGreaterEqual(payload["uptime_seconds"], 0.0)
        self.assertAlmostEqual(payload["uptime_seconds"],
                               time.time() - 1_700_000_000.0, delta=5)

    def test_healthz_answers_ok_while_an_endpoint_is_down(self):
        # Liveness is about the monitor process, not the monitored
        # endpoints: the db endpoint above is DOWN and the probe
        # still answers 200.
        status, _, body = self._get("/healthz")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["status"], "ok")


if __name__ == "__main__":
    unittest.main()
