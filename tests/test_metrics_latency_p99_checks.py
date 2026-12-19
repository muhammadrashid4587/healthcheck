"""Tests for the healthcheck_latency_p99_checks gauge.

The p99 sample-size count rides the latency-p99 snapshot row
(so the JSON export, GET /api/latency-p99, the CSV, and the
digest carry it), but no Prometheus series carried it, so a
scrape could not weight the p99 alert by sample size — a p99
from three checks read like one from three thousand, and
healthcheck_latency_ms_count is simply absent when no check
ran in the window rather than reporting the 0.
"""

import threading
import time
import unittest
import urllib.request
from http.server import ThreadingHTTPServer

from healthcheck.checker import CheckResult
from healthcheck.server import (latency_p99_snapshot, make_handler,
                                render_metrics)
from healthcheck.store import History

NOW = 1_700_000_000.0


def _result(name, latency, at=NOW, **kwargs):
    return CheckResult(name=name, ok=kwargs.pop("ok", True),
                       latency_ms=latency, checked_at=at, **kwargs)


class LatencyP99ChecksGaugeTests(unittest.TestCase):
    def _history(self):
        hist = History(maxlen=1000)
        # api: 20 readings in the default 24h window, one of
        # them a failed check (it ran, so it counts); skipped
        # and maintenance rounds ran no check and are excluded,
        # as is the reading from before the window.
        for _ in range(19):
            hist.record(_result("api", 800.0))
        hist.record(_result("api", 900.0, ok=False))
        hist.record(_result("api", 5000.0, skipped=True))
        hist.record(_result("api", 9000.0, maintenance=True))
        hist.record(_result("api", 9999.0, at=NOW - 25 * 3600))
        # plain: 3 readings, but no threshold opted into p99
        # alerting.
        for latency in (5.0, 15.0, 25.0):
            hist.record(_result("plain", latency))
        # idle: entries in the window, but none ran.
        hist.record(_result("idle", 10.0, skipped=True))
        hist.record(_result("idle", 20.0, maintenance=True))
        return hist

    def test_gauge_reports_readings_behind_windowed_p99(self):
        hist = self._history()
        endpoints = [{"name": "api",
                      "latency_p99_threshold_ms": 500}]
        metrics = render_metrics(hist, endpoints, now=NOW)
        self.assertIn("# HELP healthcheck_latency_p99_checks",
                      metrics)
        self.assertIn(
            "# TYPE healthcheck_latency_p99_checks gauge", metrics)
        # 19 passing + 1 failed; not the skipped/maintenance
        # rounds, not the pre-window reading.
        self.assertIn(
            'healthcheck_latency_p99_checks{name="api"} 20',
            metrics)
        # The summary count it now stands beside agrees while
        # data exists.
        self.assertIn(
            'healthcheck_latency_ms_count{name="api"} 20', metrics)
        # And the p95 checks gauge, over the same window and
        # summary, reports the same count.
        self.assertIn(
            'healthcheck_latency_p95_checks{name="api"} 20',
            metrics)

    def test_present_without_threshold_and_zero_with_no_reading(self):
        # Present threshold or not; unlike the p99 and its
        # alert, a count of 0 is itself the reading — no check
        # ran in the window.
        hist = self._history()
        endpoints = [
            {"name": "plain"},
            {"name": "quiet", "latency_p99_threshold_ms": 500},
            {"name": "idle", "latency_p99_threshold_ms": 500},
        ]
        metrics = render_metrics(hist, endpoints, now=NOW)
        self.assertIn(
            'healthcheck_latency_p99_checks{name="plain"} 3',
            metrics)
        self.assertIn(
            'healthcheck_latency_p99_checks{name="quiet"} 0',
            metrics)
        self.assertIn(
            'healthcheck_latency_p99_checks{name="idle"} 0',
            metrics)
        # Where the gauge reports the explicit 0, the summary
        # count is absent — the gap this gauge closes.
        self.assertNotIn(
            'healthcheck_latency_ms_count{name="quiet"}', metrics)
        self.assertNotIn(
            'healthcheck_latency_p99_alert{name="quiet"}', metrics)

    def test_agrees_with_latency_p99_snapshot(self):
        hist = self._history()
        endpoints = [
            {"name": "api", "latency_p99_threshold_ms": 500},
            {"name": "plain"},
            {"name": "quiet", "latency_p99_threshold_ms": 500},
            {"name": "idle"},
        ]
        rows = {row["name"]: row for row in
                latency_p99_snapshot(hist, endpoints, now=NOW)
                ["endpoints"]}
        self.assertEqual(rows["api"]["checks"], 20)
        self.assertEqual(rows["plain"]["checks"], 3)
        self.assertEqual(rows["quiet"]["checks"], 0)
        self.assertIsNone(rows["quiet"]["p99_ms"])
        self.assertEqual(rows["idle"]["checks"], 0)
        metrics = render_metrics(hist, endpoints, now=NOW)
        for name, row in rows.items():
            self.assertIn(
                f'healthcheck_latency_p99_checks'
                f'{{name="{name}"}} {row["checks"]}', metrics)

    def test_per_endpoint_window_is_honoured(self):
        # Checks 2 hours ago are outside this endpoint's own
        # 1-hour window, so only the fresh check counts — the
        # same window the p99 and its alert are judged over.
        hist = History()
        for _ in range(20):
            hist.record(_result("api", 800.0, at=NOW - 2 * 3600))
        hist.record(_result("api", 100.0))
        endpoints = [{"name": "api",
                      "latency_p99_threshold_ms": 500,
                      "latency_p95_window_hours": 1}]
        metrics = render_metrics(hist, endpoints, now=NOW)
        self.assertIn(
            'healthcheck_latency_p99_checks{name="api"} 1',
            metrics)
        self.assertIn(
            'healthcheck_latency_p99_alert{name="api"} 0', metrics)

    def test_configured_default_window_is_honoured(self):
        # A configured default window scopes the count for
        # endpoints with no override of their own.
        hist = History()
        for _ in range(5):
            hist.record(_result("api", 100.0, at=NOW - 30 * 3600))
        hist.record(_result("api", 100.0))
        endpoints = [{"name": "api"}]
        metrics = render_metrics(hist, endpoints, now=NOW)
        self.assertIn(
            'healthcheck_latency_p99_checks{name="api"} 1',
            metrics)
        metrics = render_metrics(hist, endpoints, now=NOW,
                                 latency_p95_window_hours=48)
        self.assertIn(
            'healthcheck_latency_p99_checks{name="api"} 6',
            metrics)

    def test_scoped_metrics_serve_only_named_endpoint(self):
        # ?endpoint=NAME scopes every series, this gauge
        # included, via the shared _scoped_endpoints filter.
        # The live handler pins the window to the real clock,
        # so record fresh readings rather than at NOW.
        hist = History()
        for _ in range(20):
            hist.record(_result("api", 100.0, at=time.time()))
        hist.record(_result("plain", 100.0, at=time.time()))
        endpoints = [{"name": "api", "type": "http",
                      "url": "http://example.com",
                      "latency_p99_threshold_ms": 500},
                     {"name": "plain", "type": "tcp",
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
            'healthcheck_latency_p99_checks{name="api"} 20', body)
        self.assertNotIn('name="plain"', body)


if __name__ == "__main__":
    unittest.main()
