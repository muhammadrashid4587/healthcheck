"""Tests for the --latency-p99-report text export: every endpoint's
windowed p99 latency over the last 24 hours against its threshold —
alerting first, with a summary line — rendered from the same shared
snapshot the dashboard and the digest read, so the report can never
disagree with them."""

import io
import json
import os
import tempfile
import time
import unittest
from contextlib import redirect_stdout

from healthcheck.checker import CheckResult
from healthcheck.cli import main, save_history
from healthcheck.server import (endpoint_latency_p99_alert_text,
                                latency_p99_snapshot,
                                render_latency_p99_report)
from healthcheck.store import History

NOW = 1_700_000_000.0


def _result(name, latency, at):
    return CheckResult(name=name, ok=True, latency_ms=latency,
                       checked_at=at)


def _history():
    """Seed: slow's p99 is 2012.3 ms over its 1500 ms threshold;
    edge's is 1600.0 ms over the same threshold; ok's is 210.0 ms,
    inside it; nodata has a threshold but no recorded latencies;
    plain has no threshold at all."""
    hist = History()
    hist.record(_result("slow", 2012.3, NOW))
    hist.record(_result("edge", 1600.0, NOW))
    hist.record(_result("ok", 210.0, NOW))
    hist.record(_result("plain", 50.0, NOW))
    return hist


ENDPOINTS = [
    {"name": "slow", "type": "http", "url": "https://example.com",
     "latency_p99_threshold_ms": 1500},
    {"name": "edge", "type": "http", "url": "https://example.com",
     "latency_p99_threshold_ms": 1500},
    {"name": "ok", "type": "http", "url": "https://example.com",
     "latency_p99_threshold_ms": 1500},
    {"name": "nodata", "type": "http", "url": "https://example.com",
     "latency_p99_threshold_ms": 1500},
    {"name": "plain", "type": "tcp", "host": "127.0.0.1", "port": 5432},
]


def _snapshot():
    return latency_p99_snapshot(_history(), ENDPOINTS, now=NOW)


def _report():
    return render_latency_p99_report(_snapshot())


class LatencyP99SnapshotTests(unittest.TestCase):
    def test_rows_sorted_alerting_first_worst_overage_first(self):
        snapshot = _snapshot()
        self.assertEqual(
            [row["name"] for row in snapshot["endpoints"]],
            ["slow", "edge", "ok", "nodata", "plain"])

    def test_row_fields(self):
        snapshot = _snapshot()
        by_name = {row["name"]: row for row in snapshot["endpoints"]}
        self.assertEqual(by_name["slow"]["p99_ms"], 2012.3)
        self.assertEqual(by_name["slow"]["threshold_ms"], 1500)
        self.assertTrue(by_name["slow"]["alert"])
        self.assertTrue(by_name["edge"]["alert"])
        self.assertFalse(by_name["ok"]["alert"])
        self.assertIsNone(by_name["nodata"]["p99_ms"])
        self.assertFalse(by_name["nodata"]["alert"])
        self.assertIsNone(by_name["plain"]["threshold_ms"])
        self.assertEqual(by_name["plain"]["p99_ms"], 50.0)
        self.assertFalse(by_name["plain"]["alert"])


class RenderLatencyP99ReportTests(unittest.TestCase):
    def test_header_and_per_endpoint_lines(self):
        text = _report()
        self.assertIn("Latency p99 report (generated ", text)
        self.assertIn("  slow: ALERT 2012.3 > 1500 ms "
                      "(threshold 1500 ms)", text)
        self.assertIn("  edge: ALERT 1600.0 > 1500 ms "
                      "(threshold 1500 ms)", text)
        self.assertIn("  ok: p99 210.0 / 1500 ms (threshold 1500 ms)",
                      text)
        self.assertIn("  nodata: 1500 ms (no data) "
                      "(threshold 1500 ms)", text)
        self.assertIn("  plain: - (no threshold)", text)

    def test_sorted_alerting_first_in_the_text(self):
        text = _report()
        positions = [text.index(f"  {name}:")
                     for name in ("slow", "edge", "ok", "nodata",
                                  "plain")]
        self.assertEqual(positions, sorted(positions))

    def test_summary_counts(self):
        text = _report()
        self.assertIn("  Summary: 2 alerting, 1 within threshold, "
                      "1 no data, 1 no threshold", text)

    def test_matches_dashboard_text(self):
        # Every line's p99 text is the dashboard's own text for
        # that endpoint, so the report can never disagree with it.
        history = _history()
        text = _report()
        for ep in ENDPOINTS:
            shown = endpoint_latency_p99_alert_text(history, ep,
                                                    now=NOW)
            self.assertIn(f"  {ep['name']}: {shown}", text)

    def test_all_no_threshold_reports_zeroes(self):
        empty = History()
        endpoints = [{"name": "api", "type": "tcp",
                      "host": "127.0.0.1", "port": 5432}]
        snapshot = latency_p99_snapshot(empty, endpoints, now=NOW)
        text = render_latency_p99_report(snapshot)
        self.assertIn("  Summary: 0 alerting, 0 within threshold, "
                      "0 no data, 1 no threshold", text)
        self.assertIn("  api: - (no threshold)", text)


class LatencyP99ReportCliTests(unittest.TestCase):
    def _setup(self, d):
        cfg_path = os.path.join(d, "config.json")
        hist_path = os.path.join(d, "history.json")
        with open(cfg_path, "w", encoding="utf-8") as fh:
            json.dump({
                "history_file": hist_path,
                "endpoints": [
                    {"name": "api", "type": "tcp", "host": "127.0.0.1",
                     "port": 1, "timeout": 1,
                     "latency_p99_threshold_ms": 1500},
                    {"name": "web", "type": "tcp", "host": "127.0.0.1",
                     "port": 1, "timeout": 1},
                ],
            }, fh)
        hist = History()
        now = time.time()
        hist.record(_result("api", 2012.3, now))
        hist.record(_result("web", 50.0, now))
        save_history(hist, hist_path)
        return cfg_path

    def test_latency_p99_report_flag_prints_text(self):
        with tempfile.TemporaryDirectory() as d:
            cfg_path = self._setup(d)
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(
                    main(["--config", cfg_path,
                          "--latency-p99-report"]),
                    0)
            text = out.getvalue()
            self.assertIn("Latency p99 report (generated ", text)
            self.assertIn("  api: ALERT 2012.3 > 1500 ms "
                          "(threshold 1500 ms)", text)
            self.assertIn("  web: - (no threshold)", text)
            self.assertIn("  Summary: 1 alerting, 0 within threshold, "
                          "0 no data, 1 no threshold", text)
            self.assertLess(text.index("  api:"),
                            text.index("  web:"))

    def test_latency_p99_out_writes_file(self):
        with tempfile.TemporaryDirectory() as d:
            cfg_path = self._setup(d)
            out_path = os.path.join(d, "p99.txt")
            self.assertEqual(
                main(["--config", cfg_path, "--latency-p99-report",
                      "--latency-p99-out", out_path]), 0)
            with open(out_path, encoding="utf-8") as fh:
                text = fh.read()
            self.assertIn("Latency p99 report (generated ", text)
            self.assertIn("  api: ALERT 2012.3 > 1500 ms "
                          "(threshold 1500 ms)", text)

    def test_latency_p99_out_without_flag_exits_2(self):
        with tempfile.TemporaryDirectory() as d:
            cfg_path = self._setup(d)
            with self.assertRaises(SystemExit) as ctx:
                main(["--config", cfg_path, "--latency-p99-out",
                      os.path.join(d, "p99.txt")])
            self.assertEqual(ctx.exception.code, 2)

    def test_report_with_no_history_file_reports_no_data(self):
        with tempfile.TemporaryDirectory() as d:
            cfg_path = os.path.join(d, "config.json")
            with open(cfg_path, "w", encoding="utf-8") as fh:
                json.dump({
                    "endpoints": [
                        {"name": "api", "type": "tcp",
                         "host": "127.0.0.1", "port": 1, "timeout": 1,
                         "latency_p99_threshold_ms": 1500},
                    ],
                }, fh)
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(
                    main(["--config", cfg_path,
                          "--latency-p99-report"]),
                    0)
            text = out.getvalue()
            self.assertIn("  api: 1500 ms (no data) "
                          "(threshold 1500 ms)", text)
            self.assertIn("  Summary: 0 alerting, 0 within threshold, "
                          "1 no data, 0 no threshold", text)


class LatencyP99ReportWindowCliTests(unittest.TestCase):
    def _setup(self, d):
        cfg_path = os.path.join(d, "config.json")
        hist_path = os.path.join(d, "history.json")
        with open(cfg_path, "w", encoding="utf-8") as fh:
            json.dump({
                "history_file": hist_path,
                "endpoints": [
                    {"name": "api", "type": "tcp", "host": "127.0.0.1",
                     "port": 1, "timeout": 1,
                     "latency_p99_threshold_ms": 1500},
                ],
            }, fh)
        hist = History()
        now = time.time()
        hist.record(_result("api", 2012.3, now - 2 * 3600))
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
                          "--latency-p99-report",
                          "--latency-p99-window-hours", "1"]),
                    0)
            text = out.getvalue()
            self.assertIn("Window: last 1 hours", text)
            self.assertIn("  api: p99 210.0 / 1500 ms "
                          "(threshold 1500 ms)", text)
            self.assertIn("  Summary: 0 alerting, 1 within "
                          "threshold, 0 no data, 0 no threshold",
                          text)

    def test_window_flag_without_report_exits_2(self):
        with tempfile.TemporaryDirectory() as d:
            cfg_path = self._setup(d)
            with self.assertRaises(SystemExit) as ctx:
                main(["--config", cfg_path,
                      "--latency-p99-window-hours", "1"])
            self.assertEqual(ctx.exception.code, 2)

    def test_non_positive_window_exits_2(self):
        with tempfile.TemporaryDirectory() as d:
            cfg_path = self._setup(d)
            for bad in ("0", "-2"):
                with self.subTest(window=bad):
                    with self.assertRaises(SystemExit) as ctx:
                        main(["--config", cfg_path,
                              "--latency-p99-report",
                              "--latency-p99-window-hours", bad])
                    self.assertEqual(ctx.exception.code, 2)

    def test_non_numeric_window_exits_2(self):
        with tempfile.TemporaryDirectory() as d:
            cfg_path = self._setup(d)
            with self.assertRaises(SystemExit) as ctx:
                main(["--config", cfg_path, "--latency-p99-report",
                      "--latency-p99-window-hours", "abc"])
            self.assertEqual(ctx.exception.code, 2)


if __name__ == "__main__":
    unittest.main()
