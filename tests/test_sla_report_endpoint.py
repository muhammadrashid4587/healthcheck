"""Tests for the --endpoint NAME filter for the one-shot
--sla-report: the same filter the live `GET /api/sla` gained in
0.107.0, now for the CLI report — text, CSV, and JSON all scoped
to one endpoint row, built from the same shared `sla_report`
(and the same shared `sla_report_payload` for the JSON) the
unfiltered report and the live endpoint read, so the filtered
CLI report can never disagree with the filtered endpoint. The
breaches list names only the row served. An unknown name is a
usage error (exit 2) naming the name, like --incidents."""

import csv
import io
import json
import os
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout

from healthcheck.checker import CheckResult
from healthcheck.cli import main, save_history
from healthcheck.sla import sla_report, sla_report_payload
from healthcheck.store import History


def _at(year, month, day, hour=12, minute=0):
    return time.mktime((year, month, day, hour, minute, 0, 0, 0, -1))


def _result(name, ok, at, **kwargs):
    return CheckResult(name=name, ok=ok, latency_ms=10.0,
                       checked_at=at, **kwargs)


def _history():
    """api: 90.0% in Nov 2026 vs a 99.9 target (breaches).
    web: 100.0% vs a 99.0 target (met)."""
    hist = History()
    for minute in range(8):
        hist.record(_result("api", True, _at(2026, 11, 5, 12, minute)))
    hist.record(_result("api", False, _at(2026, 11, 5, 12, 8)))
    hist.record(_result("api", True, _at(2026, 11, 5, 12, 9)))
    for minute in range(4):
        hist.record(_result("web", True, _at(2026, 11, 5, 13, minute)))
    return hist


ENDPOINTS = [
    {"name": "api", "sla_target": 99.9},
    {"name": "web", "sla_target": 99.0},
]


class SlaReportEndpointCliTests(unittest.TestCase):
    def _setup(self, d):
        cfg_path = os.path.join(d, "config.json")
        hist_path = os.path.join(d, "history.json")
        with open(cfg_path, "w", encoding="utf-8") as fh:
            json.dump({
                "history_file": hist_path,
                "endpoints": [
                    {"name": "api", "type": "tcp", "host": "127.0.0.1",
                     "port": 1, "timeout": 1, "sla_target": 99.9},
                    {"name": "web", "type": "tcp", "host": "127.0.0.1",
                     "port": 1, "timeout": 1, "sla_target": 99.0},
                ],
            }, fh)
        save_history(_history(), hist_path)
        return cfg_path

    def _run(self, cfg_path, *extra):
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(
                main(["--config", cfg_path, "--sla-report", "2026-11",
                      *extra]), 0)
        return out.getvalue()

    def test_text_report_filters_to_one_endpoint(self):
        with tempfile.TemporaryDirectory() as d:
            text = self._run(self._setup(d), "--endpoint", "api")
            self.assertIn("SLA report 2026-11\n", text)
            self.assertIn("  api: 90.0% (10 checks) — BREACH "
                          "target 99.9% (short 9.9pp)\n", text)
            self.assertNotIn("  web:", text)
            self.assertIn("1 breach: api\n", text)

    def test_text_report_breaches_name_only_the_row_served(self):
        with tempfile.TemporaryDirectory() as d:
            text = self._run(self._setup(d), "--endpoint", "web")
            self.assertIn("  web: 100.0% (4 checks) — MET "
                          "target 99.0%\n", text)
            self.assertNotIn("api", text)
            self.assertIn("No breaches.\n", text)

    def test_csv_export_filters_to_one_row(self):
        with tempfile.TemporaryDirectory() as d:
            text = self._run(self._setup(d), "--sla-format", "csv",
                             "--endpoint", "api")
            rows = list(csv.DictReader(io.StringIO(text)))
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["month"], "2026-11")
            self.assertEqual(rows[0]["endpoint"], "api")
            self.assertEqual(rows[0]["uptime_pct"], "90.0")
            self.assertEqual(rows[0]["met"], "false")
            self.assertEqual(rows[0]["shortfall_pct"], "9.9")

    def test_json_export_filters_to_one_row(self):
        with tempfile.TemporaryDirectory() as d:
            text = self._run(self._setup(d), "--sla-format", "json",
                             "--endpoint", "web")
            payload = json.loads(text)
            self.assertEqual(payload["month"], "2026-11")
            self.assertEqual(
                [row["name"] for row in payload["endpoints"]], ["web"])
            self.assertEqual(payload["breaches"], [])
            # The filtered JSON is the shared payload built from
            # the filtered report — the same builder the live
            # endpoint reads.
            expected = sla_report_payload(
                sla_report(_history(), [ENDPOINTS[1]], 2026, 11),
                2026, 11)
            self.assertEqual(payload, expected)

    def test_filtered_json_writes_out_file(self):
        with tempfile.TemporaryDirectory() as d:
            cfg_path = self._setup(d)
            out_path = os.path.join(d, "sla.json")
            self.assertEqual(
                main(["--config", cfg_path, "--sla-report", "2026-11",
                      "--sla-format", "json", "--endpoint", "api",
                      "--sla-out", out_path]), 0)
            with open(out_path, encoding="utf-8") as fh:
                payload = json.load(fh)
            self.assertEqual(
                [row["name"] for row in payload["endpoints"]], ["api"])
            self.assertEqual(payload["breaches"], ["api"])

    def test_unknown_endpoint_exits_2_and_names_it(self):
        with tempfile.TemporaryDirectory() as d:
            cfg_path = self._setup(d)
            err = io.StringIO()
            with redirect_stderr(err):
                with self.assertRaises(SystemExit) as ctx:
                    main(["--config", cfg_path, "--sla-report",
                          "2026-11", "--endpoint", "nope"])
            self.assertEqual(ctx.exception.code, 2)
            self.assertIn("unknown endpoint: nope", err.getvalue())

    def test_unknown_endpoint_exits_2_in_json_format_too(self):
        with tempfile.TemporaryDirectory() as d:
            cfg_path = self._setup(d)
            err = io.StringIO()
            with redirect_stderr(err):
                with self.assertRaises(SystemExit) as ctx:
                    main(["--config", cfg_path, "--sla-report",
                          "2026-11", "--sla-format", "json",
                          "--endpoint", "nope"])
            self.assertEqual(ctx.exception.code, 2)
            self.assertIn("unknown endpoint: nope", err.getvalue())


if __name__ == "__main__":
    unittest.main()
