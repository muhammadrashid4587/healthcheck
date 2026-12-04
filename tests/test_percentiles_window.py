"""Tests for the configured default window on the percentiles column
and GET /metrics: `latency_p95_window_hours` in the config (or
--latency-p95-default-window-hours, which wins) threads through the
dashboard's Latency p50 / p95 / p99 column, `GET /api/status`
(`latency_percentiles`), the `GET /metrics` latency summary, and
the static status page's percentiles column — all on the same
window the p95-alert surfaces read, so they can never disagree
about which window the latencies cover.
"""

import json
import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer

from healthcheck.checker import CheckResult
from healthcheck.server import (make_handler, render_dashboard,
                                render_metrics, status_snapshot)
from healthcheck.statuspage import render_status_page
from healthcheck.store import History

NOW = 1_700_000_000.0


def _result(name, latency, at):
    return CheckResult(name=name, ok=True, latency_ms=latency,
                       checked_at=at)


def _history():
    """Seed: slow was 812.3 ms two hours ago and 210.0 ms just
    now; over 24 hours the percentiles are 210.0 / 812.3 / 812.3,
    over the last hour they are 210.0 / 210.0 / 210.0."""
    hist = History()
    hist.record(_result("slow", 812.3, NOW - 2 * 3600))
    hist.record(_result("slow", 210.0, NOW))
    return hist


ENDPOINTS = [
    {"name": "slow", "type": "http", "url": "https://example.com"},
]


class PercentilesWindowTests(unittest.TestCase):
    def test_status_snapshot_uses_the_configured_window(self):
        snap = status_snapshot(_history(), ENDPOINTS, now=NOW,
                               latency_p95_window_hours=1)
        self.assertEqual(
            snap["endpoints"][0]["latency_percentiles"],
            {"p50": 210.0, "p95": 210.0, "p99": 210.0})
        snap = status_snapshot(_history(), ENDPOINTS, now=NOW)
        self.assertEqual(
            snap["endpoints"][0]["latency_percentiles"],
            {"p50": 210.0, "p95": 812.3, "p99": 812.3})

    def test_dashboard_percentiles_use_the_configured_window(self):
        page = render_dashboard(_history(), ENDPOINTS, now=NOW,
                                latency_p95_window_hours=1)
        self.assertIn("210.0 / 210.0 / 210.0 ms", page)
        page = render_dashboard(_history(), ENDPOINTS, now=NOW)
        self.assertIn("210.0 / 812.3 / 812.3 ms", page)

    def test_metrics_summary_uses_the_configured_window(self):
        text = render_metrics(_history(), ENDPOINTS, now=NOW,
                              latency_p95_window_hours=1)
        self.assertIn(
            'healthcheck_latency_ms{quantile="0.95",name="slow"} 210.0',
            text)
        self.assertIn("healthcheck_latency_ms_count{name=\"slow\"} 1",
                      text)
        self.assertIn("healthcheck_latency_ms_sum{name=\"slow\"} 210.0",
                      text)
        self.assertIn("# HELP healthcheck_latency_ms Check latency "
                      "in ms over the endpoint's p95 window (the "
                      "configured default, 1 hours, unless the "
                      "endpoint sets its own "
                      "latency_p95_window_hours).", text)
        text = render_metrics(_history(), ENDPOINTS, now=NOW)
        self.assertIn(
            'healthcheck_latency_ms{quantile="0.95",name="slow"} 812.3',
            text)
        self.assertIn("healthcheck_latency_ms_count{name=\"slow\"} 2",
                      text)
        self.assertIn("healthcheck_latency_ms_sum{name=\"slow\"} 1022.3",
                      text)
        self.assertIn("# HELP healthcheck_latency_ms Check latency "
                      "in ms over the endpoint's p95 window (the "
                      "configured default, 24 hours, unless the "
                      "endpoint sets its own "
                      "latency_p95_window_hours).", text)

    def test_status_page_percentiles_use_the_configured_window(self):
        page = render_status_page(_history(), ENDPOINTS, now=NOW,
                                  latency_p95_window_hours=1)
        self.assertIn("210.0 / 210.0 / 210.0 ms", page)
        page = render_status_page(_history(), ENDPOINTS, now=NOW)
        self.assertIn("210.0 / 812.3 / 812.3 ms", page)


class HandlerPercentilesWindowTests(unittest.TestCase):
    def setUp(self):
        import time
        now = time.time()
        self.history = History()
        self.history.record(_result("slow", 812.3, now - 2 * 3600))
        self.history.record(_result("slow", 210.0, now))
        # The shared-dict form run_forever passes: the server
        # reads it per request, so a reload can change it.
        self.window = {"hours": 1}
        self.server = ThreadingHTTPServer(
            ("127.0.0.1", 0),
            make_handler(self.history, ENDPOINTS,
                         latency_p95_window=self.window))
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

    def test_metrics_uses_the_configured_window(self):
        status, _, body = self._get("/metrics")
        self.assertEqual(status, 200)
        self.assertIn(
            'healthcheck_latency_ms{quantile="0.95",name="slow"} 210.0',
            body)
        self.assertIn("healthcheck_latency_ms_count{name=\"slow\"} 1",
                      body)

    def test_status_endpoint_percentiles_use_the_configured_window(self):
        status, _, body = self._get("/api/status")
        self.assertEqual(status, 200)
        payload = json.loads(body)
        self.assertEqual(
            payload["endpoints"][0]["latency_percentiles"],
            {"p50": 210.0, "p95": 210.0, "p99": 210.0})

    def test_changing_the_shared_dict_changes_the_metrics_window(self):
        # A SIGHUP reload writes the new window into the same
        # dict; the next request must see it, with no restart.
        self.window["hours"] = 24
        status, _, body = self._get("/metrics")
        self.assertEqual(status, 200)
        self.assertIn(
            'healthcheck_latency_ms{quantile="0.95",name="slow"} 812.3',
            body)
        self.assertIn("healthcheck_latency_ms_count{name=\"slow\"} 2",
                      body)


if __name__ == "__main__":
    unittest.main()
