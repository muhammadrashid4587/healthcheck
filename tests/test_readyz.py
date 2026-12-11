"""Tests for the GET /readyz readiness endpoint."""

import json
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

from healthcheck import __version__
from healthcheck.checker import CheckResult
from healthcheck.server import make_handler, readyz_payload
from healthcheck.store import History


def _result(name, ok, at, skipped=False, depends_on=None):
    return CheckResult(name=name, ok=ok, latency_ms=12.5,
                       checked_at=at, skipped=skipped,
                       depends_on=depends_on)


WEB = {"name": "web", "type": "http", "url": "http://example.com"}
DB = {"name": "db", "type": "tcp", "host": "127.0.0.1", "port": 5432}
STARTED = 1_700_000_000.0


class ReadyzPayloadTests(unittest.TestCase):
    def test_ready_when_every_endpoint_checked_since_start(self):
        history = History()
        history.record(_result("web", True, STARTED + 10))
        history.record(_result("db", False, STARTED + 20))
        payload = readyz_payload(STARTED, [WEB, DB], history,
                                 now=STARTED + 600)
        self.assertEqual(payload, {
            "status": "ready",
            "version": __version__,
            "started_at": STARTED,
            "uptime_seconds": 600.0,
            "endpoints": 2,
            "checked_endpoints": 2,
            "pending_endpoints": [],
            "reason": None,
        })

    def test_ready_even_when_an_endpoint_is_down(self):
        # Readiness is about the monitor, not the monitored
        # endpoints: a DOWN endpoint still counts as checked.
        history = History()
        history.record(_result("web", False, STARTED + 10))
        payload = readyz_payload(STARTED, [WEB], history,
                                 now=STARTED + 60)
        self.assertEqual(payload["status"], "ready")

    def test_not_ready_before_any_check(self):
        history = History()
        payload = readyz_payload(STARTED, [WEB, DB], history,
                                 now=STARTED + 60)
        self.assertEqual(payload["status"], "not_ready")
        self.assertEqual(payload["checked_endpoints"], 0)
        self.assertEqual(payload["pending_endpoints"], ["web", "db"])
        self.assertEqual(payload["reason"], "no checks recorded yet")

    def test_not_ready_while_one_endpoint_still_unchecked(self):
        history = History()
        history.record(_result("web", True, STARTED + 10))
        payload = readyz_payload(STARTED, [WEB, DB], history,
                                 now=STARTED + 60)
        self.assertEqual(payload["status"], "not_ready")
        self.assertEqual(payload["checked_endpoints"], 1)
        self.assertEqual(payload["pending_endpoints"], ["db"])
        self.assertEqual(payload["reason"],
                         "waiting for first check of: db")

    def test_not_ready_with_no_endpoints_configured(self):
        history = History()
        payload = readyz_payload(STARTED, [], history,
                                 now=STARTED + 60)
        self.assertEqual(payload["status"], "not_ready")
        self.assertEqual(payload["endpoints"], 0)
        self.assertEqual(payload["reason"], "no endpoints configured")

    def test_stale_history_from_before_start_does_not_count(self):
        # History loaded from disk at startup is stale: a check
        # recorded before this run started must not make the
        # monitor ready.
        history = History()
        history.record(_result("web", True, STARTED - 3600))
        history.record(_result("db", True, STARTED - 3600))
        payload = readyz_payload(STARTED, [WEB, DB], history,
                                 now=STARTED + 60)
        self.assertEqual(payload["status"], "not_ready")
        self.assertEqual(payload["pending_endpoints"], ["web", "db"])

    def test_skipped_check_counts_as_checked(self):
        # The loop reached the endpoint and deliberately did not
        # probe it (its dependency was down), so the loop ran.
        history = History()
        history.record(_result("api", True, STARTED + 10, skipped=True,
                               depends_on="db"))
        payload = readyz_payload(
            STARTED,
            [{"name": "api", "type": "http",
              "url": "http://example.com/api", "depends_on": "db"}],
            history, now=STARTED + 60)
        self.assertEqual(payload["status"], "ready")

    def test_payload_uptime_is_never_negative(self):
        history = History()
        history.record(_result("web", True, STARTED + 10))
        payload = readyz_payload(STARTED + 600, [WEB], history,
                                 now=STARTED)
        self.assertEqual(payload["uptime_seconds"], 0.0)


class ReadyzEndpointTests(unittest.TestCase):
    def setUp(self):
        self.history = History()
        self.endpoints = [WEB, DB]
        self.server = ThreadingHTTPServer(
            ("127.0.0.1", 0),
            make_handler(self.history, self.endpoints,
                         started_at=STARTED))
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever,
                         daemon=True).start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def _get(self, path):
        try:
            with urllib.request.urlopen(
                    f"http://127.0.0.1:{self.port}{path}") as resp:
                return (resp.status,
                        resp.headers.get("Content-Type"),
                        resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return (exc.code,
                    exc.headers.get("Content-Type"),
                    exc.read().decode("utf-8"))

    def test_readyz_is_503_before_any_check(self):
        status, content_type, body = self._get("/readyz")
        self.assertEqual(status, 503)
        self.assertIn("application/json", content_type)
        payload = json.loads(body)
        self.assertEqual(payload["status"], "not_ready")
        self.assertEqual(payload["version"], __version__)
        self.assertEqual(payload["pending_endpoints"], ["web", "db"])

    def test_readyz_is_503_until_every_endpoint_has_checked(self):
        self.history.record(_result("web", True, time.time()))
        status, _, body = self._get("/readyz")
        self.assertEqual(status, 503)
        self.assertEqual(json.loads(body)["pending_endpoints"], ["db"])

    def test_readyz_is_200_after_a_full_check_cycle(self):
        self.history.record(_result("web", True, time.time()))
        self.history.record(_result("db", False, time.time()))
        status, content_type, body = self._get("/readyz")
        self.assertEqual(status, 200)
        self.assertIn("application/json", content_type)
        payload = json.loads(body)
        self.assertEqual(payload["status"], "ready")
        self.assertEqual(payload["version"], __version__)
        self.assertEqual(payload["checked_endpoints"], 2)
        self.assertEqual(payload["pending_endpoints"], [])
        self.assertIsNone(payload["reason"])

    def test_readyz_is_200_while_an_endpoint_is_down(self):
        # A DOWN endpoint does not make the monitor unready.
        self.history.record(_result("web", True, time.time()))
        self.history.record(_result("db", False, time.time()))
        status, _, body = self._get("/readyz")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["status"], "ready")

    def test_readyz_is_503_with_no_endpoints_configured(self):
        server = ThreadingHTTPServer(
            ("127.0.0.1", 0),
            make_handler(History(), [], started_at=STARTED))
        port = server.server_address[1]
        threading.Thread(target=server.serve_forever,
                         daemon=True).start()
        try:
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(
                    f"http://127.0.0.1:{port}/readyz")
            self.assertEqual(ctx.exception.code, 503)
            payload = json.loads(
                ctx.exception.read().decode("utf-8"))
            self.assertEqual(payload["reason"],
                             "no endpoints configured")
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
