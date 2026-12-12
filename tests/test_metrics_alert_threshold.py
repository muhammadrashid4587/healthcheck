"""Tests for the healthcheck_alert_threshold Prometheus gauge.

healthcheck_consecutive_failures says how long the current
failure streak is, and its docs say to alert when it reaches
the endpoint's alert_threshold — but the threshold itself was
not a series, so a Prometheus rule had to hardcode a copy of
each endpoint's config, which drifts the moment the config (or
an --alert-threshold override, or the flap threshold behind
the default) changes.
"""

import threading
import time
import unittest
import urllib.request
from http.server import ThreadingHTTPServer

from healthcheck.checker import CheckResult
from healthcheck.server import make_handler, render_metrics
from healthcheck.store import History


class AlertThresholdGaugeTests(unittest.TestCase):
    def test_default_and_custom_thresholds(self):
        now = time.time()
        hist = History()
        for name in ("api", "web", "edge"):
            hist.record(CheckResult(name=name, ok=True,
                                    latency_ms=10.0,
                                    checked_at=now))
        endpoints = [{"name": "api"},
                     {"name": "web", "alert_threshold": 5},
                     {"name": "edge", "alert_threshold": 1}]
        metrics = render_metrics(hist, endpoints, now=now)
        self.assertIn("# HELP healthcheck_alert_threshold", metrics)
        self.assertIn("# TYPE healthcheck_alert_threshold gauge",
                      metrics)
        # No configured threshold: the flap threshold in effect,
        # 3 by default — the same fallback GET /api/status reads.
        self.assertIn(
            'healthcheck_alert_threshold{name="api"} 3', metrics)
        self.assertIn(
            'healthcheck_alert_threshold{name="web"} 5', metrics)
        self.assertIn(
            'healthcheck_alert_threshold{name="edge"} 1', metrics)

    def test_always_present_even_never_checked(self):
        # The threshold is config, not a reading, so — like
        # healthcheck_consecutive_failures beside it — a
        # never-checked endpoint still carries it, and a rule
        # comparing the streak against it has both sides from
        # the first scrape.
        now = time.time()
        hist = History()
        endpoints = [{"name": "never"},
                     {"name": "quiet", "alert_threshold": 7}]
        metrics = render_metrics(hist, endpoints, now=now)
        self.assertIn(
            'healthcheck_alert_threshold{name="never"} 3', metrics)
        self.assertIn(
            'healthcheck_alert_threshold{name="quiet"} 7', metrics)
        self.assertIn(
            'healthcheck_consecutive_failures{name="never"} 0',
            metrics)

    def test_streak_reaches_custom_threshold(self):
        # The comparison the gauge exists for: five failures in
        # a row against a threshold of 5, while a default
        # endpoint at three has reached its own.
        now = time.time()
        hist = History()
        for i in range(5):
            hist.record(CheckResult(name="web", ok=False,
                                    latency_ms=10.0,
                                    checked_at=now - 300 + i * 60,
                                    error="boom"))
        for i in range(3):
            hist.record(CheckResult(name="api", ok=False,
                                    latency_ms=10.0,
                                    checked_at=now - 180 + i * 60,
                                    error="boom"))
        endpoints = [{"name": "api"},
                     {"name": "web", "alert_threshold": 5}]
        metrics = render_metrics(hist, endpoints, now=now)
        self.assertIn(
            'healthcheck_consecutive_failures{name="web"} 5',
            metrics)
        self.assertIn(
            'healthcheck_alert_threshold{name="web"} 5', metrics)
        self.assertIn(
            'healthcheck_consecutive_failures{name="api"} 3',
            metrics)
        self.assertIn(
            'healthcheck_alert_threshold{name="api"} 3', metrics)

    def test_scoped_metrics_serve_only_named_endpoint(self):
        # ?endpoint=NAME scopes every series, this gauge
        # included, via the shared _scoped_endpoints filter.
        now = time.time()
        hist = History()
        hist.record(CheckResult(name="api", ok=True, latency_ms=10.0,
                                checked_at=now))
        hist.record(CheckResult(name="db", ok=False, latency_ms=10.0,
                                checked_at=now, error="boom"))
        endpoints = [{"name": "api", "type": "http",
                      "url": "http://example.com",
                      "alert_threshold": 5},
                     {"name": "db", "type": "tcp",
                      "host": "127.0.0.1", "port": 5432}]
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
            'healthcheck_alert_threshold{name="api"} 5', body)
        self.assertNotIn('name="db"', body)


if __name__ == "__main__":
    unittest.main()
