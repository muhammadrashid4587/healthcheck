"""Tests for the GET /readyz readiness endpoint."""

import json
import threading
import time
import unittest
import urllib.error
import urllib.request
from dataclasses import replace
from http.server import ThreadingHTTPServer

from healthcheck import __version__
from healthcheck.checker import CheckResult, maintenance_result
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
                                 now=STARTED + 60)
        self.assertEqual(payload, {
            "status": "ready",
            "version": __version__,
            "started_at": STARTED,
            "uptime_seconds": 60.0,
            "endpoints": 2,
            "checked_endpoints": 2,
            "pending_endpoints": [],
            "last_check_at": STARTED + 20,
            "staleness_seconds": 40.0,
            "staleness_threshold_seconds": 90,
            "reason": None,
        })

    def test_not_ready_when_no_check_within_staleness_window(self):
        # A loop that wedges after its first cycle goes not-ready
        # once no check has completed within three times the
        # longest check interval (3 x 30s = 90s here).
        history = History()
        history.record(_result("web", True, STARTED + 10))
        history.record(_result("db", False, STARTED + 20))
        payload = readyz_payload(STARTED, [WEB, DB], history,
                                 now=STARTED + 600)
        self.assertEqual(payload["status"], "not_ready")
        self.assertEqual(payload["checked_endpoints"], 2)
        self.assertEqual(payload["pending_endpoints"], [])
        self.assertEqual(payload["last_check_at"], STARTED + 20)
        self.assertEqual(payload["staleness_seconds"], 580.0)
        self.assertEqual(payload["staleness_threshold_seconds"], 90)
        self.assertEqual(
            payload["reason"],
            "checks are stale: last check 580s ago (threshold 90s)")

    def test_ready_exactly_at_the_staleness_threshold(self):
        # Stale means older than the threshold, not at it: a check
        # exactly 3 x the interval old is still fresh.
        history = History()
        history.record(_result("web", True, STARTED + 10))
        history.record(_result("db", False, STARTED + 20))
        payload = readyz_payload(STARTED, [WEB, DB], history,
                                 now=STARTED + 110)
        self.assertEqual(payload["status"], "ready")
        self.assertEqual(payload["staleness_seconds"], 90.0)
        self.assertIsNone(payload["reason"])

    def test_longest_interval_comes_from_per_endpoint_interval(self):
        # The threshold is three times the LONGEST effective
        # interval: an endpoint checked every 600s keeps the
        # monitor ready 580s after its last check.
        slow = {"name": "db", "type": "tcp", "host": "127.0.0.1",
                "port": 5432, "check_interval_s": 600}
        history = History()
        history.record(_result("web", True, STARTED + 10))
        history.record(_result("db", False, STARTED + 20))
        payload = readyz_payload(STARTED, [WEB, slow], history,
                                 now=STARTED + 600)
        self.assertEqual(payload["status"], "ready")
        self.assertEqual(payload["staleness_threshold_seconds"], 1800)
        # And the same history is stale once it passes that window.
        payload = readyz_payload(STARTED, [WEB, slow], history,
                                 now=STARTED + 2000)
        self.assertEqual(payload["status"], "not_ready")
        self.assertEqual(payload["staleness_threshold_seconds"], 1800)

    def test_global_interval_sets_the_threshold(self):
        # An endpoint without its own check_interval_s uses the
        # global interval: 3 x 120s here, not the 30s default.
        history = History()
        history.record(_result("web", True, STARTED + 10))
        payload = readyz_payload(STARTED, [WEB], history,
                                 now=STARTED + 200,
                                 interval_seconds=120)
        self.assertEqual(payload["status"], "ready")
        self.assertEqual(payload["staleness_threshold_seconds"], 360)
        payload = readyz_payload(STARTED, [WEB], history,
                                 now=STARTED + 400,
                                 interval_seconds=120)
        self.assertEqual(payload["status"], "not_ready")

    def test_maintenance_check_refreshes_staleness(self):
        # An endpoint in a maintenance window is still recorded
        # each round, so its last check stays fresh and a long
        # window does not make the monitor look wedged.
        history = History()
        result = maintenance_result("web", "Sat 02:00-04:00")
        history.record(replace(result, checked_at=STARTED + 500))
        payload = readyz_payload(STARTED, [WEB], history,
                                 now=STARTED + 540)
        self.assertEqual(payload["status"], "ready")
        self.assertEqual(payload["last_check_at"], STARTED + 500)
        self.assertEqual(payload["staleness_seconds"], 40.0)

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
        self.assertIsNone(payload["last_check_at"])
        self.assertIsNone(payload["staleness_seconds"])
        self.assertIsNone(payload["staleness_threshold_seconds"])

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

    def test_readyz_goes_503_when_checks_go_stale(self):
        # Live-server smoke for staleness: checks recorded long
        # ago (a wedged loop) answer 503, and a fresh check
        # brings the same server back to 200.
        old = time.time() - 1000
        self.history.record(_result("web", True, old))
        self.history.record(_result("db", False, old))
        status, _, body = self._get("/readyz")
        self.assertEqual(status, 503)
        payload = json.loads(body)
        self.assertEqual(payload["status"], "not_ready")
        self.assertTrue(payload["reason"].startswith("checks are stale"))
        self.assertAlmostEqual(payload["staleness_seconds"], 1000,
                               delta=5)
        self.assertEqual(payload["staleness_threshold_seconds"], 90)
        now = time.time()
        self.history.record(_result("web", True, now))
        self.history.record(_result("db", False, now))
        status, _, body = self._get("/readyz")
        self.assertEqual(status, 200)
        payload = json.loads(body)
        self.assertEqual(payload["status"], "ready")
        self.assertIsNone(payload["reason"])

    def test_readyz_uses_configured_interval_for_staleness(self):
        # The handler's interval_seconds sets the staleness
        # window: with a 600s global interval, a check 1000s old
        # is still fresh (threshold 1800s).
        server = ThreadingHTTPServer(
            ("127.0.0.1", 0),
            make_handler(self.history, self.endpoints,
                         started_at=STARTED,
                         interval_seconds=600))
        port = server.server_address[1]
        threading.Thread(target=server.serve_forever,
                         daemon=True).start()
        try:
            old = time.time() - 1000
            self.history.record(_result("web", True, old))
            self.history.record(_result("db", False, old))
            with urllib.request.urlopen(
                    f"http://127.0.0.1:{port}/readyz") as resp:
                self.assertEqual(resp.status, 200)
                payload = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(payload["status"], "ready")
            self.assertEqual(
                payload["staleness_threshold_seconds"], 1800)
        finally:
            server.shutdown()
            server.server_close()

    def test_readyz_endpoint_scopes_to_one_endpoint(self):
        # ?endpoint=NAME judges only that endpoint, the live
        # twin of --readyz --endpoint NAME: web has checked, db
        # is still pending, so the unscoped probe is 503 while
        # the web-scoped one is 200 and counts only web.
        self.history.record(_result("web", True, time.time()))
        status, _, body = self._get("/readyz")
        self.assertEqual(status, 503)
        status, content_type, body = self._get(
            "/readyz?endpoint=web")
        self.assertEqual(status, 200)
        self.assertIn("application/json", content_type)
        payload = json.loads(body)
        self.assertEqual(payload["status"], "ready")
        self.assertEqual(payload["endpoints"], 1)
        self.assertEqual(payload["checked_endpoints"], 1)
        self.assertEqual(payload["pending_endpoints"], [])
        self.assertIsNone(payload["reason"])
        # And the pending endpoint alone is still 503, naming
        # only itself.
        status, _, body = self._get("/readyz?endpoint=db")
        self.assertEqual(status, 503)
        payload = json.loads(body)
        self.assertEqual(payload["status"], "not_ready")
        self.assertEqual(payload["endpoints"], 1)
        self.assertEqual(payload["checked_endpoints"], 0)
        self.assertEqual(payload["pending_endpoints"], ["db"])
        self.assertEqual(payload["reason"],
                         "no checks recorded yet")

    def test_readyz_endpoint_staleness_judges_only_that_endpoint(self):
        # Another endpoint's fresh check cannot mask the scoped
        # endpoint's staleness: db just checked, so the unscoped
        # probe is ready, but web's newest check is 1000s old.
        now = time.time()
        self.history.record(_result("web", True, now - 1000))
        self.history.record(_result("db", True, now))
        status, _, body = self._get("/readyz")
        self.assertEqual(status, 200)
        status, _, body = self._get("/readyz?endpoint=web")
        self.assertEqual(status, 503)
        payload = json.loads(body)
        self.assertEqual(payload["status"], "not_ready")
        self.assertTrue(payload["reason"].startswith(
            "checks are stale"))
        self.assertAlmostEqual(payload["staleness_seconds"], 1000,
                               delta=5)
        self.assertEqual(payload["staleness_threshold_seconds"], 90)
        status, _, _ = self._get("/readyz?endpoint=db")
        self.assertEqual(status, 200)

    def test_readyz_endpoint_threshold_uses_scoped_interval(self):
        # The scoped staleness window is three times the named
        # endpoint's own interval, not the estate's longest:
        # web checks every 10s, db every 600s, both last checked
        # 100s ago — unscoped ready (threshold 1800s), web-scoped
        # stale (threshold 30s), db-scoped ready.
        endpoints = [dict(WEB, check_interval_s=10),
                     dict(DB, check_interval_s=600)]
        server = ThreadingHTTPServer(
            ("127.0.0.1", 0),
            make_handler(self.history, endpoints,
                         started_at=STARTED))
        port = server.server_address[1]
        threading.Thread(target=server.serve_forever,
                         daemon=True).start()
        try:
            old = time.time() - 100
            self.history.record(_result("web", True, old))
            self.history.record(_result("db", True, old))

            def get(path):
                try:
                    with urllib.request.urlopen(
                            f"http://127.0.0.1:{port}{path}") as resp:
                        return resp.status, json.loads(
                            resp.read().decode("utf-8"))
                except urllib.error.HTTPError as exc:
                    return exc.code, json.loads(
                        exc.read().decode("utf-8"))

            status, payload = get("/readyz")
            self.assertEqual(status, 200)
            self.assertEqual(
                payload["staleness_threshold_seconds"], 1800)
            status, payload = get("/readyz?endpoint=web")
            self.assertEqual(status, 503)
            self.assertEqual(
                payload["staleness_threshold_seconds"], 30)
            status, payload = get("/readyz?endpoint=db")
            self.assertEqual(status, 200)
            self.assertEqual(
                payload["staleness_threshold_seconds"], 1800)
        finally:
            server.shutdown()
            server.server_close()

    def test_readyz_unknown_endpoint_is_400(self):
        # An unknown name is a 400 with a JSON error, like the
        # /api/* reports — never a payload for nothing a typo
        # could pass a gate with, even when the monitor is ready.
        now = time.time()
        self.history.record(_result("web", True, now))
        self.history.record(_result("db", True, now))
        status, content_type, body = self._get(
            "/readyz?endpoint=nope")
        self.assertEqual(status, 400)
        self.assertIn("application/json", content_type)
        self.assertEqual(json.loads(body),
                         {"error": "unknown endpoint 'nope'"})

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
