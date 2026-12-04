"""Tests for the configurable lookback window for the p95 report:
`?window_hours=N` on GET /api/latency-p95 and
`--latency-p95-window-hours N` for --latency-p95-report. Both ride
on the same shared `latency_p95_snapshot`, so the endpoint, the
one-shot report, and the JSON export can never disagree about
which window the p95 covers; the dashboard, the digest, and the
live p95 alerts read the configured default window instead
(`latency_p95_window_hours`, 24 unless configured — see
test_latency_p95_default_window.py)."""

import io
import json
import os
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from contextlib import redirect_stdout
from http.server import ThreadingHTTPServer

from healthcheck.checker import CheckResult
from healthcheck.cli import main, save_history
from healthcheck.server import (latency_p95_report_payload,
                                latency_p95_snapshot, make_handler,
                                render_latency_p95_report)
from healthcheck.store import History

NOW = 1_700_000_000.0


def _result(name, latency, at):
    return CheckResult(name=name, ok=True, latency_ms=latency,
                       checked_at=at)


def _history():
    """Seed: slow was 812.3 ms two hours ago and 210.0 ms just
    now; over 24 hours the p95 is 812.3 ms (over its 400 ms
    threshold), over the last hour it is 210.0 ms (inside it)."""
    hist = History()
    hist.record(_result("slow", 812.3, NOW - 2 * 3600))
    hist.record(_result("slow", 210.0, NOW))
    return hist


ENDPOINTS = [
    {"name": "slow", "type": "http", "url": "https://example.com",
     "latency_p95_threshold_ms": 400},
]


class LatencyP95WindowSnapshotTests(unittest.TestCase):
    def test_default_window_is_24_hours(self):
        snapshot = latency_p95_snapshot(_history(), ENDPOINTS,
                                        now=NOW)
        self.assertEqual(snapshot["window_hours"], 24)
        row = snapshot["endpoints"][0]
        self.assertEqual(row["p95_ms"], 812.3)
        self.assertTrue(row["alert"])
        self.assertEqual(row["text"], "ALERT 812.3 > 400 ms")

    def test_narrow_window_excludes_the_old_slow_check(self):
        snapshot = latency_p95_snapshot(_history(), ENDPOINTS,
                                        now=NOW, window_hours=1)
        self.assertEqual(snapshot["window_hours"], 1)
        row = snapshot["endpoints"][0]
        self.assertEqual(row["p95_ms"], 210.0)
        self.assertFalse(row["alert"])
        self.assertEqual(row["text"], "p95 210.0 / 400 ms")

    def test_fractional_window(self):
        # The recent check is just now, so a 30-minute window
        # still sees it — and only it.
        snapshot = latency_p95_snapshot(_history(), ENDPOINTS,
                                        now=NOW, window_hours=0.5)
        row = snapshot["endpoints"][0]
        self.assertEqual(row["p95_ms"], 210.0)
        self.assertFalse(row["alert"])

    def test_payload_carries_the_window(self):
        payload = latency_p95_report_payload(
            latency_p95_snapshot(_history(), ENDPOINTS, now=NOW,
                                 window_hours=1))
        self.assertEqual(payload["window_hours"], 1)
        self.assertEqual(payload["endpoints"][0]["p95_ms"], 210.0)
        self.assertEqual(payload["summary"],
                         {"alerting": 0, "within_threshold": 1,
                          "no_data": 0, "no_threshold": 0})

    def test_text_report_names_the_window(self):
        text = render_latency_p95_report(
            latency_p95_snapshot(_history(), ENDPOINTS, now=NOW,
                                 window_hours=1))
        self.assertIn("Window: last 1 hours", text)
        self.assertIn("  slow: p95 210.0 / 400 ms "
                      "(threshold 400 ms)", text)

    def test_text_report_default_window_line(self):
        text = render_latency_p95_report(
            latency_p95_snapshot(_history(), ENDPOINTS, now=NOW))
        self.assertIn("Window: last 24 hours", text)


class LatencyP95WindowApiTests(unittest.TestCase):
    def setUp(self):
        now = time.time()
        self.history = History()
        self.history.record(_result("slow", 812.3, now - 2 * 3600))
        self.history.record(_result("slow", 210.0, now))
        self.server = ThreadingHTTPServer(
            ("127.0.0.1", 0), make_handler(self.history, ENDPOINTS))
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

    def test_window_hours_narrows_the_p95(self):
        status, _, body = self._get(
            "/api/latency-p95?window_hours=1")
        self.assertEqual(status, 200)
        payload = json.loads(body)
        self.assertEqual(payload["window_hours"], 1)
        self.assertEqual(payload["endpoints"][0]["p95_ms"], 210.0)
        self.assertFalse(payload["endpoints"][0]["alert"])

    def test_default_window_is_24_hours(self):
        status, _, body = self._get("/api/latency-p95")
        self.assertEqual(status, 200)
        payload = json.loads(body)
        self.assertEqual(payload["window_hours"], 24)
        self.assertEqual(payload["endpoints"][0]["p95_ms"], 812.3)
        self.assertTrue(payload["endpoints"][0]["alert"])

    def test_window_hours_combines_with_endpoint_filter(self):
        status, _, body = self._get(
            "/api/latency-p95?endpoint=slow&window_hours=1")
        self.assertEqual(status, 200)
        payload = json.loads(body)
        self.assertEqual(payload["window_hours"], 1)
        self.assertEqual([row["name"]
                          for row in payload["endpoints"]], ["slow"])
        self.assertEqual(payload["endpoints"][0]["p95_ms"], 210.0)

    def test_bad_window_is_a_400_with_a_json_error(self):
        for bad in ("abc", "0", "-2", "nan", "1e999"):
            with self.subTest(window=bad), self.assertRaises(
                    urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(
                    f"http://127.0.0.1:{self.port}/api/latency-p95"
                    f"?window_hours={bad}")
            self.assertEqual(ctx.exception.code, 400)
            self.assertIn("application/json",
                          ctx.exception.headers.get("Content-Type"))
            error = json.loads(
                ctx.exception.read().decode("utf-8"))
            self.assertIn("error", error)
            self.assertIn("window_hours", error["error"])


class LatencyP95WindowCliTests(unittest.TestCase):
    def _setup(self, d):
        cfg_path = os.path.join(d, "config.json")
        hist_path = os.path.join(d, "history.json")
        with open(cfg_path, "w", encoding="utf-8") as fh:
            json.dump({
                "history_file": hist_path,
                "endpoints": [
                    {"name": "api", "type": "tcp", "host": "127.0.0.1",
                     "port": 1, "timeout": 1,
                     "latency_p95_threshold_ms": 400},
                ],
            }, fh)
        hist = History()
        now = time.time()
        hist.record(_result("api", 812.3, now - 2 * 3600))
        hist.record(_result("api", 210.0, now))
        save_history(hist, hist_path)
        return cfg_path

    def test_window_flag_narrows_the_report(self):
        with tempfile.TemporaryDirectory() as d:
            cfg_path = self._setup(d)
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(
                    main(["--config", cfg_path,
                          "--latency-p95-report",
                          "--latency-p95-window-hours", "1"]),
                    0)
            text = out.getvalue()
            self.assertIn("Window: last 1 hours", text)
            self.assertIn("  api: p95 210.0 / 400 ms "
                          "(threshold 400 ms)", text)
            self.assertIn("  Summary: 0 alerting, 1 within "
                          "threshold, 0 no data, 0 no threshold",
                          text)

    def test_window_flag_without_report_exits_2(self):
        with tempfile.TemporaryDirectory() as d:
            cfg_path = self._setup(d)
            with self.assertRaises(SystemExit) as ctx:
                main(["--config", cfg_path,
                      "--latency-p95-window-hours", "1"])
            self.assertEqual(ctx.exception.code, 2)

    def test_non_positive_window_exits_2(self):
        with tempfile.TemporaryDirectory() as d:
            cfg_path = self._setup(d)
            for bad in ("0", "-2"):
                with self.subTest(window=bad):
                    with self.assertRaises(SystemExit) as ctx:
                        main(["--config", cfg_path,
                              "--latency-p95-report",
                              "--latency-p95-window-hours", bad])
                    self.assertEqual(ctx.exception.code, 2)

    def test_non_numeric_window_exits_2(self):
        with tempfile.TemporaryDirectory() as d:
            cfg_path = self._setup(d)
            with self.assertRaises(SystemExit) as ctx:
                main(["--config", cfg_path, "--latency-p95-report",
                      "--latency-p95-window-hours", "abc"])
            self.assertEqual(ctx.exception.code, 2)


if __name__ == "__main__":
    unittest.main()
