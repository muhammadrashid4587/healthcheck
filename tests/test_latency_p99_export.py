"""Tests for the --latency-p99-report CSV/JSON export: the same rows
as the text report — from the same shared snapshot the dashboard
and the digest read, so the export can never disagree with them —
as CSV (one row per endpoint, p99 / threshold / overage as
numbers) or JSON (the full snapshot rows plus the summary counts)."""

import csv
import io
import json
import os
import tempfile
import time
import unittest
from contextlib import redirect_stdout

from healthcheck.checker import CheckResult
from healthcheck.cli import main, save_history
from healthcheck.server import (latency_p99_report_payload,
                                latency_p99_snapshot,
                                render_latency_p99_report_csv,
                                render_latency_p99_report_json)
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


def _csv_rows():
    text = render_latency_p99_report_csv(_snapshot())
    return list(csv.DictReader(io.StringIO(text)))


class RenderLatencyP99ReportCsvTests(unittest.TestCase):
    def test_header_columns(self):
        text = render_latency_p99_report_csv(_snapshot())
        header = text.splitlines()[0]
        self.assertEqual(
            header,
            "generated_at,endpoint,window_hours,p99_ms,checks,"
            "threshold_ms,"
            "overage_ms,alert,text")

    def test_rows_carry_the_window(self):
        rows = _csv_rows()
        self.assertEqual({row["endpoint"]: row["window_hours"]
                          for row in rows},
                         {name: "24" for name in
                          ["slow", "edge", "ok", "nodata", "plain"]})

    def test_rows_in_alerting_first_order(self):
        rows = _csv_rows()
        self.assertEqual([row["endpoint"] for row in rows],
                         ["slow", "edge", "ok", "nodata", "plain"])

    def test_alerting_row_carries_numbers_and_overage(self):
        rows = {row["endpoint"]: row for row in _csv_rows()}
        slow = rows["slow"]
        self.assertEqual(slow["p99_ms"], "2012.3")
        self.assertEqual(slow["threshold_ms"], "1500")
        self.assertEqual(slow["overage_ms"], "512.3")
        self.assertEqual(slow["alert"], "true")
        self.assertEqual(slow["text"], "ALERT 2012.3 > 1500 ms")
        self.assertEqual(rows["edge"]["overage_ms"], "100.0")

    def test_within_threshold_row_has_no_overage(self):
        rows = {row["endpoint"]: row for row in _csv_rows()}
        ok = rows["ok"]
        self.assertEqual(ok["p99_ms"], "210.0")
        self.assertEqual(ok["threshold_ms"], "1500")
        self.assertEqual(ok["overage_ms"], "")
        self.assertEqual(ok["alert"], "false")
        self.assertEqual(ok["text"], "p99 210.0 / 1500 ms")

    def test_no_data_and_no_threshold_rows_are_empty_where_missing(self):
        rows = {row["endpoint"]: row for row in _csv_rows()}
        nodata = rows["nodata"]
        self.assertEqual(nodata["p99_ms"], "")
        self.assertEqual(nodata["threshold_ms"], "1500")
        self.assertEqual(nodata["overage_ms"], "")
        self.assertEqual(nodata["alert"], "false")
        self.assertEqual(nodata["text"], "1500 ms (no data)")
        plain = rows["plain"]
        self.assertEqual(plain["p99_ms"], "50.0")
        self.assertEqual(plain["threshold_ms"], "")
        self.assertEqual(plain["overage_ms"], "")
        self.assertEqual(plain["text"], "-")

    def test_csv_text_matches_dashboard_text(self):
        # Every row's text is the dashboard's own text for that
        # endpoint, so the export can never disagree with it.
        rows = {row["endpoint"]: row for row in _csv_rows()}
        for ep in ENDPOINTS:
            from healthcheck.server import endpoint_latency_p99_alert_text
            shown = endpoint_latency_p99_alert_text(
                _history(), ep, now=NOW)
            self.assertEqual(rows[ep["name"]]["text"], shown)


class RenderLatencyP99ReportJsonTests(unittest.TestCase):
    def test_payload_shape(self):
        payload = latency_p99_report_payload(_snapshot())
        self.assertEqual(payload["generated_at"], NOW)
        self.assertEqual(
            [row["name"] for row in payload["endpoints"]],
            ["slow", "edge", "ok", "nodata", "plain"])
        self.assertEqual(payload["summary"], {
            "alerting": 2, "within_threshold": 1,
            "no_data": 1, "no_threshold": 1})

    def test_json_round_trip(self):
        text = render_latency_p99_report_json(_snapshot())
        payload = json.loads(text)
        self.assertEqual(payload["generated_at"], NOW)
        by_name = {row["name"]: row
                   for row in payload["endpoints"]}
        self.assertEqual(by_name["slow"]["p99_ms"], 2012.3)
        self.assertEqual(by_name["slow"]["threshold_ms"], 1500)
        self.assertTrue(by_name["slow"]["alert"])
        self.assertEqual(by_name["slow"]["text"],
                         "ALERT 2012.3 > 1500 ms")
        self.assertIsNone(by_name["nodata"]["p99_ms"])
        self.assertFalse(by_name["nodata"]["alert"])
        self.assertIsNone(by_name["plain"]["threshold_ms"])
        self.assertEqual(by_name["plain"]["p99_ms"], 50.0)
        self.assertEqual(payload["summary"]["alerting"], 2)
        self.assertEqual(payload["summary"]["within_threshold"], 1)
        self.assertEqual(payload["summary"]["no_data"], 1)
        self.assertEqual(payload["summary"]["no_threshold"], 1)


class LatencyP99ExportCliTests(unittest.TestCase):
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

    def test_latency_p99_format_csv_prints_csv(self):
        with tempfile.TemporaryDirectory() as d:
            cfg_path = self._setup(d)
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(
                    main(["--config", cfg_path,
                          "--latency-p99-report",
                          "--latency-p99-format", "csv"]),
                    0)
            rows = list(csv.DictReader(io.StringIO(out.getvalue())))
            self.assertEqual([row["endpoint"] for row in rows],
                             ["api", "web"])
            api = rows[0]
            self.assertEqual(api["p99_ms"], "2012.3")
            self.assertEqual(api["threshold_ms"], "1500")
            self.assertEqual(api["overage_ms"], "512.3")
            self.assertEqual(api["alert"], "true")
            self.assertEqual(api["text"], "ALERT 2012.3 > 1500 ms")
            self.assertEqual(rows[1]["threshold_ms"], "")
            self.assertEqual(rows[1]["alert"], "false")

    def test_latency_p99_format_json_prints_json(self):
        with tempfile.TemporaryDirectory() as d:
            cfg_path = self._setup(d)
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(
                    main(["--config", cfg_path,
                          "--latency-p99-report",
                          "--latency-p99-format", "json"]),
                    0)
            payload = json.loads(out.getvalue())
            self.assertEqual(
                [row["name"] for row in payload["endpoints"]],
                ["api", "web"])
            self.assertEqual(payload["endpoints"][0]["p99_ms"], 2012.3)
            self.assertTrue(payload["endpoints"][0]["alert"])
            self.assertEqual(payload["summary"]["alerting"], 1)
            self.assertEqual(payload["summary"]["no_threshold"], 1)

    def test_latency_p99_format_csv_writes_out_file(self):
        with tempfile.TemporaryDirectory() as d:
            cfg_path = self._setup(d)
            out_path = os.path.join(d, "p99.csv")
            self.assertEqual(
                main(["--config", cfg_path, "--latency-p99-report",
                      "--latency-p99-format", "csv",
                      "--latency-p99-out", out_path]), 0)
            with open(out_path, encoding="utf-8") as fh:
                rows = list(csv.DictReader(fh))
            self.assertEqual([row["endpoint"] for row in rows],
                             ["api", "web"])

    def test_latency_p99_format_without_flag_exits_2(self):
        with tempfile.TemporaryDirectory() as d:
            cfg_path = self._setup(d)
            with self.assertRaises(SystemExit) as ctx:
                main(["--config", cfg_path,
                      "--latency-p99-format", "csv"])
            self.assertEqual(ctx.exception.code, 2)

    def test_bad_format_choice_exits_2(self):
        with tempfile.TemporaryDirectory() as d:
            cfg_path = self._setup(d)
            with self.assertRaises(SystemExit) as ctx:
                main(["--config", cfg_path, "--latency-p99-report",
                      "--latency-p99-format", "yaml"])
            self.assertEqual(ctx.exception.code, 2)


if __name__ == "__main__":
    unittest.main()
