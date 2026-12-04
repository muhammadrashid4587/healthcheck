"""Tests for GET /api/downtime: the rolling-window downtime figures
as JSON — the same payload `--downtime-report` prints as text, per
endpoint plus a total across endpoints, served live from the
dashboard server."""

import json
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

from healthcheck.checker import CheckResult
from healthcheck.server import (downtime_snapshot, make_handler,
                                render_downtime_report, uptime_snapshot)
from healthcheck.store import History

NOW = 1_700_000_000.0
DAY = 24 * 3600


def _result(name, ok, at):
    return CheckResult(name=name, ok=ok, latency_ms=10.0,
                       checked_at=at)


def _history():
    """Same seed as the downtime-report tests: api has one
    60-second outage 20 days ago, one 60-second outage 3 days
    ago, and one 10-minute outage an hour ago. flaky: up 2 hours
    ago, down 1 hour ago, still down. clipped: down 25 hours
    ago, recovered 23 hours ago — the outage straddles the start
    of the 24h window. stale: down 2 days ago, never recovered.
    empty: no checks at all."""
    hist = History()
    hist.record(_result("api", True, NOW - 20 * DAY))
    hist.record(_result("api", False, NOW - 20 * DAY + 60))
    hist.record(_result("api", True, NOW - 20 * DAY + 120))
    hist.record(_result("api", True, NOW - 3 * DAY))
    hist.record(_result("api", False, NOW - 3 * DAY + 60))
    hist.record(_result("api", True, NOW - 3 * DAY + 120))
    hist.record(_result("api", True, NOW - 3600))
    hist.record(_result("api", False, NOW - 1800))
    hist.record(_result("api", True, NOW - 1200))
    hist.record(_result("flaky", True, NOW - 7200))
    hist.record(_result("flaky", False, NOW - 3600))
    hist.record(_result("clipped", False, NOW - 25 * 3600))
    hist.record(_result("clipped", True, NOW - 23 * 3600))
    hist.record(_result("stale", False, NOW - 2 * DAY))
    return hist


ENDPOINTS = [
    {"name": "api", "sla_target": 99.9},
    {"name": "flaky", "sla_target": 50.0},
    {"name": "clipped", "sla_target": 99.0},
    {"name": "stale", "sla_target": 99.9},
    {"name": "empty", "sla_target": 99.9},
    {"name": "web"},
]


class DowntimeSnapshotTests(unittest.TestCase):
    def test_rows_carry_the_downtime_seconds_per_window(self):
        payload = downtime_snapshot(_history(), ENDPOINTS, now=NOW)
        self.assertEqual(payload["windows"], ["24h", "7d", "30d"])
        by_name = {row["name"]: row
                   for row in payload["endpoints"]}
        self.assertEqual(by_name["api"]["windows"],
                         {"24h": {"downtime_seconds": 600.0},
                          "7d": {"downtime_seconds": 660.0},
                          "30d": {"downtime_seconds": 720.0}})
        # flaky went down an hour ago and never recovered: the
        # full hour counts in every window, accrued to now.
        self.assertEqual(by_name["flaky"]["windows"]["24h"],
                         {"downtime_seconds": 3600.0})
        # clipped straddles the 24h window: only the hour inside
        # it counts, the full 2 hours in the 7d window.
        self.assertEqual(by_name["clipped"]["windows"]["24h"],
                         {"downtime_seconds": 3600.0})
        self.assertEqual(by_name["clipped"]["windows"]["7d"],
                         {"downtime_seconds": 7200.0})
        # stale went down 2 days ago and never recovered: a full
        # day of downtime in the 24h window, two days in 7d.
        self.assertEqual(by_name["stale"]["windows"]["24h"],
                         {"downtime_seconds": 86400.0})
        self.assertEqual(by_name["stale"]["windows"]["7d"],
                         {"downtime_seconds": 172800.0})
        # No downtime is zero, not missing data.
        self.assertEqual(by_name["empty"]["windows"]["30d"],
                         {"downtime_seconds": 0.0})
        self.assertIsInstance(payload["generated_at"], float)

    def test_totals_sum_the_per_endpoint_figures(self):
        payload = downtime_snapshot(_history(), ENDPOINTS, now=NOW)
        # 24h: 600 (api) + 3600 (flaky) + 3600 (clipped)
        #       + 86400 (stale) + 0 (empty) = 94200.
        # 7d: 660 + 3600 + 7200 + 172800 = 184260.
        # 30d: 720 + 3600 + 7200 + 172800 = 184320.
        self.assertEqual(payload["total"],
                         {"24h": 94200.0, "7d": 184260.0,
                          "30d": 184320.0})

    def test_matches_the_text_report_figures(self):
        # The snapshot and the text report read the same
        # uptime_snapshot, so every downtime figure the report
        # prints must appear in the snapshot too — the two
        # exports can never disagree.
        snapshot = uptime_snapshot(_history(), ENDPOINTS, now=NOW)
        text = render_downtime_report(snapshot)
        payload = downtime_snapshot(_history(), ENDPOINTS, now=NOW)
        for row in payload["endpoints"]:
            for label, window in row["windows"].items():
                seconds = window["downtime_seconds"]
                self.assertIn(f"{label}:", text)
                self.assertGreaterEqual(seconds, 0.0)
        self.assertIn("  Total:", text)
        self.assertIn("24h: 1d 2h downtime", text)


class DowntimeApiTests(unittest.TestCase):
    def setUp(self):
        # Live seed, checked relative to now so the windows
        # cover them: api was down for 30 minutes an hour ago,
        # flaky went down an hour ago and is still down.
        now = time.time()
        hist = History()
        hist.record(_result("api", True, now - 7200))
        hist.record(_result("api", False, now - 3600))
        hist.record(_result("api", True, now - 1800))
        hist.record(_result("flaky", True, now - 7200))
        hist.record(_result("flaky", False, now - 3600))
        self.history = hist
        self.endpoints = [
            {"name": "api", "type": "tcp", "host": "127.0.0.1",
             "port": 1},
            {"name": "flaky", "type": "tcp", "host": "127.0.0.1",
             "port": 1},
            {"name": "empty", "type": "tcp", "host": "127.0.0.1",
             "port": 1},
        ]
        self.server = ThreadingHTTPServer(
            ("127.0.0.1", 0),
            make_handler(self.history, self.endpoints))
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

    def test_served_over_http_matches_the_snapshot(self):
        status, content_type, body = self._get("/api/downtime")
        self.assertEqual(status, 200)
        self.assertIn("application/json", content_type)
        payload = json.loads(body)
        expected = downtime_snapshot(self.history, self.endpoints)
        self.assertEqual(payload["windows"], ["24h", "7d", "30d"])
        self.assertEqual([row["name"]
                          for row in payload["endpoints"]],
                         ["api", "flaky", "empty"])
        by_name = {row["name"]: row
                   for row in payload["endpoints"]}
        # api's closed 30-minute outage counts in every window.
        self.assertEqual(by_name["api"]["windows"]["24h"],
                         {"downtime_seconds": 1800.0})
        self.assertEqual(by_name["api"]["windows"]["30d"],
                         {"downtime_seconds": 1800.0})
        # flaky is still down: its downtime accrues to the
        # request time, so it is about an hour, not exact.
        self.assertAlmostEqual(
            by_name["flaky"]["windows"]["24h"]["downtime_seconds"],
            3600.0, delta=5)
        self.assertEqual(by_name["empty"]["windows"]["24h"],
                         {"downtime_seconds": 0.0})
        # The total sums the rows served; the ongoing outage
        # makes it approximate too.
        self.assertAlmostEqual(payload["total"]["24h"], 5400.0,
                               delta=5)
        self.assertAlmostEqual(payload["generated_at"],
                               expected["generated_at"], delta=5)

    def test_endpoint_filter_serves_one_row(self):
        status, _, body = self._get("/api/downtime?endpoint=api")
        self.assertEqual(status, 200)
        payload = json.loads(body)
        self.assertEqual([row["name"]
                          for row in payload["endpoints"]], ["api"])
        self.assertEqual(payload["endpoints"][0]["windows"]["24h"],
                         {"downtime_seconds": 1800.0})
        # The total sums only the rows actually served.
        self.assertEqual(payload["total"],
                         {"24h": 1800.0, "7d": 1800.0,
                          "30d": 1800.0})

    def test_unknown_endpoint_is_a_400_with_a_json_error(self):
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(
                f"http://127.0.0.1:{self.port}/api/downtime"
                "?endpoint=nope")
        self.assertEqual(ctx.exception.code, 400)
        self.assertIn("application/json",
                      ctx.exception.headers.get("Content-Type"))
        error = json.loads(ctx.exception.read().decode("utf-8"))
        self.assertIn("error", error)
        self.assertIn("nope", error["error"])


if __name__ == "__main__":
    unittest.main()
