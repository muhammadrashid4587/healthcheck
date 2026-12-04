"""Tests for the --downtime-report CSV/JSON export: the same rows
as the text report — from the same shared `downtime_snapshot`
the live endpoint reads, so the export can never disagree with
either — as CSV (one row per endpoint plus a Total row, downtime
per window as numbers in seconds) or JSON (the full snapshot
rows plus the total, the same payload `GET /api/downtime`
serves)."""

import csv
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout

from healthcheck.checker import CheckResult
from healthcheck.cli import main, save_history
from healthcheck.server import (downtime_report_payload,
                                downtime_snapshot,
                                render_downtime_report,
                                render_downtime_report_csv,
                                render_downtime_report_json,
                                uptime_snapshot)
from healthcheck.store import History

NOW = 1_700_000_000.0
DAY = 24 * 3600


def _result(name, ok, at, **kwargs):
    return CheckResult(name=name, ok=ok, latency_ms=10.0,
                       checked_at=at, **kwargs)


def _history():
    """api: one 60-second outage 20 days ago, one 60-second
    outage 3 days ago, one 10-minute outage an hour ago.
    flaky: up 2 hours ago, down 1 hour ago, still down.
    clipped: down 25 hours ago, recovered 23 hours ago — the
    outage straddles the start of the 24h window. stale: down
    2 days ago, never recovered. empty: no checks at all."""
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


def _snapshot():
    return downtime_snapshot(_history(), ENDPOINTS, now=NOW)


def _csv_rows():
    text = render_downtime_report_csv(_snapshot())
    return list(csv.DictReader(io.StringIO(text)))


class RenderDowntimeReportCsvTests(unittest.TestCase):
    def test_header_columns(self):
        text = render_downtime_report_csv(_snapshot())
        header = text.splitlines()[0]
        self.assertEqual(
            header,
            "generated_at,endpoint,downtime_24h_seconds,"
            "downtime_7d_seconds,downtime_30d_seconds")

    def test_rows_in_config_order_then_total(self):
        rows = _csv_rows()
        self.assertEqual([row["endpoint"] for row in rows],
                         ["api", "flaky", "clipped", "stale", "empty",
                          "web", "Total"])

    def test_per_window_seconds(self):
        rows = {row["endpoint"]: row for row in _csv_rows()}
        api = rows["api"]
        self.assertEqual(api["downtime_24h_seconds"], "600.0")
        self.assertEqual(api["downtime_7d_seconds"], "660.0")
        self.assertEqual(api["downtime_30d_seconds"], "720.0")
        flaky = rows["flaky"]
        self.assertEqual(flaky["downtime_24h_seconds"], "3600.0")
        self.assertEqual(flaky["downtime_7d_seconds"], "3600.0")
        self.assertEqual(flaky["downtime_30d_seconds"], "3600.0")

    def test_clipped_outage_counts_only_the_part_inside(self):
        rows = {row["endpoint"]: row for row in _csv_rows()}
        clipped = rows["clipped"]
        self.assertEqual(clipped["downtime_24h_seconds"], "3600.0")
        self.assertEqual(clipped["downtime_7d_seconds"], "7200.0")
        self.assertEqual(clipped["downtime_30d_seconds"], "7200.0")

    def test_ongoing_outage_accrues_to_now(self):
        rows = {row["endpoint"]: row for row in _csv_rows()}
        stale = rows["stale"]
        self.assertEqual(stale["downtime_24h_seconds"], "86400.0")
        self.assertEqual(stale["downtime_7d_seconds"], "172800.0")
        self.assertEqual(stale["downtime_30d_seconds"], "172800.0")

    def test_no_downtime_is_zero_not_missing(self):
        rows = {row["endpoint"]: row for row in _csv_rows()}
        for name in ("empty", "web"):
            self.assertEqual(rows[name]["downtime_24h_seconds"], "0.0")
            self.assertEqual(rows[name]["downtime_7d_seconds"], "0.0")
            self.assertEqual(rows[name]["downtime_30d_seconds"], "0.0")

    def test_total_row_sums_the_endpoints(self):
        rows = {row["endpoint"]: row for row in _csv_rows()}
        total = rows["Total"]
        self.assertEqual(total["downtime_24h_seconds"], "94200.0")
        self.assertEqual(total["downtime_7d_seconds"], "184260.0")
        self.assertEqual(total["downtime_30d_seconds"], "184320.0")


class RenderDowntimeReportJsonTests(unittest.TestCase):
    def test_payload_shape(self):
        payload = downtime_report_payload(_snapshot())
        self.assertEqual(payload["generated_at"], NOW)
        self.assertEqual(payload["windows"], ["24h", "7d", "30d"])
        self.assertEqual(
            [row["name"] for row in payload["endpoints"]],
            ["api", "flaky", "clipped", "stale", "empty", "web"])
        self.assertEqual(payload["total"],
                         {"24h": 94200.0, "7d": 184260.0,
                          "30d": 184320.0})

    def test_json_round_trip(self):
        text = render_downtime_report_json(_snapshot())
        payload = json.loads(text)
        self.assertEqual(payload["generated_at"], NOW)
        by_name = {row["name"]: row for row in payload["endpoints"]}
        self.assertEqual(
            by_name["api"]["windows"]["24h"]["downtime_seconds"], 600.0)
        self.assertEqual(
            by_name["api"]["windows"]["7d"]["downtime_seconds"], 660.0)
        self.assertEqual(
            by_name["api"]["windows"]["30d"]["downtime_seconds"], 720.0)
        self.assertEqual(
            by_name["clipped"]["windows"]["24h"]["downtime_seconds"],
            3600.0)
        self.assertEqual(
            by_name["stale"]["windows"]["24h"]["downtime_seconds"],
            86400.0)
        self.assertEqual(
            by_name["empty"]["windows"]["24h"]["downtime_seconds"], 0.0)
        self.assertEqual(payload["total"]["24h"], 94200.0)
        self.assertEqual(payload["total"]["7d"], 184260.0)
        self.assertEqual(payload["total"]["30d"], 184320.0)

    def test_json_matches_the_live_endpoint_payload(self):
        # The export is the same dict the endpoint serves, so the
        # two can never disagree.
        payload = json.loads(render_downtime_report_json(_snapshot()))
        self.assertEqual(payload, downtime_report_payload(_snapshot()))


class DowntimeTextReportFromSnapshotTests(unittest.TestCase):
    def test_text_report_unchanged_from_shared_snapshot(self):
        # The CLI handler now builds the text report from the same
        # downtime_snapshot the endpoint and the export read; the
        # text it prints must be identical to the old
        # uptime_snapshot build.
        hist = _history()
        from_snapshot = render_downtime_report(
            downtime_snapshot(hist, ENDPOINTS, now=NOW))
        from_uptime = render_downtime_report(
            uptime_snapshot(hist, ENDPOINTS, now=NOW))
        self.assertEqual(from_snapshot, from_uptime)
        self.assertIn("  api:\n    24h: 10m 0s downtime\n", from_snapshot)
        self.assertIn("  Total:\n    24h: 1d 2h downtime\n",
                      from_snapshot)


class DowntimeExportCliTests(unittest.TestCase):
    def _setup(self, d):
        import time

        cfg_path = os.path.join(d, "config.json")
        hist_path = os.path.join(d, "history.json")
        with open(cfg_path, "w", encoding="utf-8") as fh:
            json.dump({
                "history_file": hist_path,
                "endpoints": [
                    {"name": "api", "type": "tcp", "host": "127.0.0.1",
                     "port": 1, "timeout": 1},
                    {"name": "web", "type": "tcp", "host": "127.0.0.1",
                     "port": 1, "timeout": 1},
                ],
            }, fh)
        hist = History()
        now = time.time()
        # api: a 10-minute outage an hour ago; web: never down.
        hist.record(_result("api", True, now - 3600))
        hist.record(_result("api", False, now - 1800))
        hist.record(_result("api", True, now - 1200))
        hist.record(_result("web", True, now))
        save_history(hist, hist_path)
        return cfg_path

    def test_downtime_format_csv_prints_csv(self):
        with tempfile.TemporaryDirectory() as d:
            cfg_path = self._setup(d)
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(
                    main(["--config", cfg_path,
                          "--downtime-report",
                          "--downtime-format", "csv"]),
                    0)
            rows = list(csv.DictReader(io.StringIO(out.getvalue())))
            self.assertEqual([row["endpoint"] for row in rows],
                             ["api", "web", "Total"])
            api = rows[0]
            self.assertEqual(api["downtime_24h_seconds"], "600.0")
            self.assertEqual(api["downtime_7d_seconds"], "600.0")
            self.assertEqual(api["downtime_30d_seconds"], "600.0")
            self.assertEqual(rows[1]["downtime_24h_seconds"], "0.0")
            self.assertEqual(rows[2]["downtime_24h_seconds"], "600.0")

    def test_downtime_format_json_prints_json(self):
        with tempfile.TemporaryDirectory() as d:
            cfg_path = self._setup(d)
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(
                    main(["--config", cfg_path,
                          "--downtime-report",
                          "--downtime-format", "json"]),
                    0)
            payload = json.loads(out.getvalue())
            self.assertEqual(
                [row["name"] for row in payload["endpoints"]],
                ["api", "web"])
            self.assertEqual(
                payload["endpoints"][0]["windows"]["24h"]
                ["downtime_seconds"], 600.0)
            self.assertEqual(
                payload["endpoints"][1]["windows"]["24h"]
                ["downtime_seconds"], 0.0)
            self.assertEqual(payload["total"]["24h"], 600.0)

    def test_downtime_format_csv_writes_out_file(self):
        with tempfile.TemporaryDirectory() as d:
            cfg_path = self._setup(d)
            out_path = os.path.join(d, "downtime.csv")
            self.assertEqual(
                main(["--config", cfg_path, "--downtime-report",
                      "--downtime-format", "csv",
                      "--downtime-out", out_path]), 0)
            with open(out_path, encoding="utf-8") as fh:
                rows = list(csv.DictReader(fh))
            self.assertEqual([row["endpoint"] for row in rows],
                             ["api", "web", "Total"])

    def test_downtime_format_json_writes_out_file(self):
        with tempfile.TemporaryDirectory() as d:
            cfg_path = self._setup(d)
            out_path = os.path.join(d, "downtime.json")
            self.assertEqual(
                main(["--config", cfg_path, "--downtime-report",
                      "--downtime-format", "json",
                      "--downtime-out", out_path]), 0)
            with open(out_path, encoding="utf-8") as fh:
                payload = json.load(fh)
            self.assertEqual(payload["total"]["24h"], 600.0)

    def test_downtime_text_still_default(self):
        with tempfile.TemporaryDirectory() as d:
            cfg_path = self._setup(d)
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(
                    main(["--config", cfg_path, "--downtime-report"]),
                    0)
            self.assertIn("Downtime report (generated ", out.getvalue())
            self.assertIn("  api:\n    24h: 10m 0s downtime\n",
                          out.getvalue())
            self.assertIn("  Total:\n    24h: 10m 0s downtime\n",
                          out.getvalue())

    def test_downtime_format_without_flag_exits_2(self):
        with tempfile.TemporaryDirectory() as d:
            cfg_path = self._setup(d)
            with self.assertRaises(SystemExit) as ctx:
                main(["--config", cfg_path,
                      "--downtime-format", "csv"])
            self.assertEqual(ctx.exception.code, 2)

    def test_bad_format_choice_exits_2(self):
        with tempfile.TemporaryDirectory() as d:
            cfg_path = self._setup(d)
            with self.assertRaises(SystemExit) as ctx:
                main(["--config", cfg_path, "--downtime-report",
                      "--downtime-format", "yaml"])
            self.assertEqual(ctx.exception.code, 2)


if __name__ == "__main__":
    unittest.main()
