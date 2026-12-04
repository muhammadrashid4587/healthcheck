"""Tests for the --uptime-report CSV/JSON export: the same rows
as the text report — from the same shared `uptime_snapshot`
the live endpoint reads, so the export can never disagree with
either — as CSV (one row per endpoint, uptime % and downtime
per window as numbers, plus the SLA verdict against the 30-day
figure) or JSON (the full snapshot rows, the same payload
`GET /api/uptime` serves)."""

import csv
import io
import json
import os
import tempfile
import threading
import time
import unittest
import urllib.request
from contextlib import redirect_stdout
from http.server import ThreadingHTTPServer

from healthcheck.checker import CheckResult
from healthcheck.cli import main, save_history
from healthcheck.server import (make_handler, render_uptime_report,
                                render_uptime_report_csv,
                                render_uptime_report_json,
                                uptime_report_payload, uptime_snapshot)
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
    return uptime_snapshot(_history(), ENDPOINTS, now=NOW)


def _csv_rows():
    text = render_uptime_report_csv(_snapshot())
    return list(csv.DictReader(io.StringIO(text)))


class RenderUptimeReportCsvTests(unittest.TestCase):
    def test_header_columns(self):
        text = render_uptime_report_csv(_snapshot())
        header = text.splitlines()[0]
        self.assertEqual(
            header,
            "generated_at,endpoint,"
            "uptime_24h_pct,downtime_24h_seconds,checks_24h,"
            "uptime_7d_pct,downtime_7d_seconds,checks_7d,"
            "uptime_30d_pct,downtime_30d_seconds,checks_30d,"
            "sla_target,sla_met_30d,sla_shortfall_30d_pct")

    def test_rows_in_config_order(self):
        rows = _csv_rows()
        self.assertEqual([row["endpoint"] for row in rows],
                         ["api", "flaky", "clipped", "stale", "empty",
                          "web"])

    def test_per_window_figures(self):
        rows = {row["endpoint"]: row for row in _csv_rows()}
        api = rows["api"]
        self.assertEqual(api["uptime_24h_pct"], "66.7")
        self.assertEqual(api["downtime_24h_seconds"], "600.0")
        self.assertEqual(api["checks_24h"], "3")
        self.assertEqual(api["uptime_7d_pct"], "66.7")
        self.assertEqual(api["downtime_7d_seconds"], "660.0")
        self.assertEqual(api["checks_7d"], "6")
        self.assertEqual(api["uptime_30d_pct"], "66.7")
        self.assertEqual(api["downtime_30d_seconds"], "720.0")
        self.assertEqual(api["checks_30d"], "9")
        flaky = rows["flaky"]
        self.assertEqual(flaky["uptime_24h_pct"], "50.0")
        self.assertEqual(flaky["downtime_24h_seconds"], "3600.0")
        self.assertEqual(flaky["checks_24h"], "2")

    def test_clipped_outage_counts_only_the_part_inside(self):
        rows = {row["endpoint"]: row for row in _csv_rows()}
        clipped = rows["clipped"]
        self.assertEqual(clipped["uptime_24h_pct"], "100.0")
        self.assertEqual(clipped["downtime_24h_seconds"], "3600.0")
        self.assertEqual(clipped["checks_24h"], "1")
        self.assertEqual(clipped["uptime_7d_pct"], "50.0")
        self.assertEqual(clipped["downtime_7d_seconds"], "7200.0")
        self.assertEqual(clipped["checks_7d"], "2")

    def test_ongoing_outage_accrues_to_now(self):
        rows = {row["endpoint"]: row for row in _csv_rows()}
        stale = rows["stale"]
        # No counted check inside the 24h window, so no uptime
        # % — but the outage accrues the whole window.
        self.assertEqual(stale["uptime_24h_pct"], "")
        self.assertEqual(stale["downtime_24h_seconds"], "86400.0")
        self.assertEqual(stale["checks_24h"], "0")
        self.assertEqual(stale["uptime_7d_pct"], "0.0")
        self.assertEqual(stale["downtime_7d_seconds"], "172800.0")
        self.assertEqual(stale["checks_7d"], "1")

    def test_no_data_is_empty_not_zero(self):
        rows = {row["endpoint"]: row for row in _csv_rows()}
        for name in ("empty", "web"):
            row = rows[name]
            self.assertEqual(row["uptime_24h_pct"], "")
            self.assertEqual(row["downtime_24h_seconds"], "0.0")
            self.assertEqual(row["checks_24h"], "0")
            self.assertEqual(row["uptime_7d_pct"], "")
            self.assertEqual(row["uptime_30d_pct"], "")

    def test_sla_columns(self):
        rows = {row["endpoint"]: row for row in _csv_rows()}
        api = rows["api"]
        self.assertEqual(api["sla_target"], "99.9")
        self.assertEqual(api["sla_met_30d"], "False")
        self.assertEqual(api["sla_shortfall_30d_pct"], "33.2")
        flaky = rows["flaky"]
        self.assertEqual(flaky["sla_target"], "50.0")
        self.assertEqual(flaky["sla_met_30d"], "True")
        self.assertEqual(flaky["sla_shortfall_30d_pct"], "")
        empty = rows["empty"]
        self.assertEqual(empty["sla_target"], "99.9")
        self.assertEqual(empty["sla_met_30d"], "")
        self.assertEqual(empty["sla_shortfall_30d_pct"], "")
        web = rows["web"]
        self.assertEqual(web["sla_target"], "")
        self.assertEqual(web["sla_met_30d"], "")
        self.assertEqual(web["sla_shortfall_30d_pct"], "")

    def test_generated_at_column(self):
        rows = _csv_rows()
        for row in rows:
            self.assertEqual(row["generated_at"], "2023-11-14 22:13:20")


class RenderUptimeReportJsonTests(unittest.TestCase):
    def test_payload_shape(self):
        payload = uptime_report_payload(_snapshot())
        self.assertEqual(payload["generated_at"], NOW)
        self.assertEqual(payload["windows"], ["24h", "7d", "30d"])
        self.assertEqual(
            [row["name"] for row in payload["endpoints"]],
            ["api", "flaky", "clipped", "stale", "empty", "web"])

    def test_json_round_trip(self):
        text = render_uptime_report_json(_snapshot())
        payload = json.loads(text)
        self.assertEqual(payload["generated_at"], NOW)
        by_name = {row["name"]: row for row in payload["endpoints"]}
        api = by_name["api"]
        self.assertEqual(api["windows"]["24h"]["uptime_pct"], 66.7)
        self.assertEqual(api["windows"]["24h"]["downtime_seconds"],
                         600.0)
        self.assertEqual(api["windows"]["24h"]["checks"], 3)
        self.assertEqual(api["windows"]["30d"]["downtime_seconds"],
                         720.0)
        self.assertEqual(api["sla_target"], 99.9)
        self.assertIs(api["sla_met_30d"], False)
        self.assertEqual(api["sla_shortfall_30d_pct"], 33.2)
        self.assertIsNone(by_name["stale"]["windows"]["24h"]
                          ["uptime_pct"])
        self.assertEqual(by_name["stale"]["windows"]["24h"]
                         ["downtime_seconds"], 86400.0)
        self.assertIsNone(by_name["empty"]["windows"]["24h"]
                          ["uptime_pct"])
        self.assertIsNone(by_name["web"]["sla_target"])

    def test_json_matches_the_live_endpoint_payload(self):
        # The export is the same dict the endpoint serves, so the
        # two can never disagree.
        payload = json.loads(render_uptime_report_json(_snapshot()))
        self.assertEqual(payload, uptime_report_payload(_snapshot()))


class UptimeTextReportFromSnapshotTests(unittest.TestCase):
    def test_text_report_unchanged_from_shared_snapshot(self):
        # The text report builds on the same uptime_snapshot the
        # endpoint and the export read; the text it prints must
        # be byte-identical to the output before the export was
        # added.
        expected = (
            "Uptime report (generated 2023-11-14 22:13:20)\n"
            "  api:\n"
            "    24h: 66.7% uptime, 10m 0s downtime (3 checks)\n"
            "    7d: 66.7% uptime, 11m 0s downtime (6 checks)\n"
            "    30d: 66.7% uptime, 12m 0s downtime (9 checks)\n"
            "    SLA target 99.9%: short by 33.2pp (30d 66.7%)\n"
            "  flaky:\n"
            "    24h: 50.0% uptime, 1h 0m downtime (2 checks)\n"
            "    7d: 50.0% uptime, 1h 0m downtime (2 checks)\n"
            "    30d: 50.0% uptime, 1h 0m downtime (2 checks)\n"
            "    SLA target 50.0%: met (30d 50.0%)\n"
            "  clipped:\n"
            "    24h: 100.0% uptime, 1h 0m downtime (1 check)\n"
            "    7d: 50.0% uptime, 2h 0m downtime (2 checks)\n"
            "    30d: 50.0% uptime, 2h 0m downtime (2 checks)\n"
            "    SLA target 99.0%: short by 49.0pp (30d 50.0%)\n"
            "  stale:\n"
            "    24h: no data, 1d 0h downtime (0 checks)\n"
            "    7d: 0.0% uptime, 2d 0h downtime (1 check)\n"
            "    30d: 0.0% uptime, 2d 0h downtime (1 check)\n"
            "    SLA target 99.9%: short by 99.9pp (30d 0.0%)\n"
            "  empty:\n"
            "    24h: no data, 0s downtime (0 checks)\n"
            "    7d: no data, 0s downtime (0 checks)\n"
            "    30d: no data, 0s downtime (0 checks)\n"
            "    SLA target 99.9%: no 30d data\n"
            "  web:\n"
            "    24h: no data, 0s downtime (0 checks)\n"
            "    7d: no data, 0s downtime (0 checks)\n"
            "    30d: no data, 0s downtime (0 checks)\n"
            "    SLA target: none\n")
        self.assertEqual(render_uptime_report(_snapshot()), expected)


class UptimeExportEndpointTests(unittest.TestCase):
    def test_live_endpoint_serves_the_shared_payload(self):
        # The endpoint now builds on the same
        # uptime_report_payload the JSON export reads: the
        # payload it serves must equal the payload built from
        # the same snapshot at the same generation time.
        hist = History()
        now = time.time()
        for i in range(9):
            hist.record(_result("api", True, now - 60 + i * 5))
        hist.record(_result("api", False, now - 30))
        hist.record(_result("api", True, now - 10))
        endpoints = [{"name": "api", "sla_target": 99.9}]
        server = ThreadingHTTPServer(
            ("127.0.0.1", 0), make_handler(hist, endpoints))
        port = server.server_address[1]
        threading.Thread(target=server.serve_forever,
                         daemon=True).start()
        try:
            with urllib.request.urlopen(
                    f"http://127.0.0.1:{port}/api/uptime") as resp:
                self.assertEqual(resp.status, 200)
                payload = json.loads(resp.read().decode("utf-8"))
        finally:
            server.shutdown()
            server.server_close()
        expected = uptime_report_payload(
            uptime_snapshot(hist, endpoints,
                            now=payload["generated_at"]))
        self.assertEqual(payload, expected)


class UptimeExportCliTests(unittest.TestCase):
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
                     "port": 1, "timeout": 1},
                ],
            }, fh)
        hist = History()
        now = time.time()
        hist.record(_result("api", True, now - 7200))
        hist.record(_result("api", False, now - 3600))
        hist.record(_result("api", True, now - 1800))
        hist.record(_result("web", True, now - 3600))
        save_history(hist, hist_path)
        return cfg_path

    def test_uptime_format_csv_prints_csv(self):
        with tempfile.TemporaryDirectory() as d:
            cfg_path = self._setup(d)
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(
                    main(["--config", cfg_path,
                          "--uptime-report",
                          "--uptime-format", "csv"]),
                    0)
            rows = list(csv.DictReader(io.StringIO(out.getvalue())))
            self.assertEqual([row["endpoint"] for row in rows],
                             ["api", "web"])
            api = rows[0]
            self.assertEqual(api["uptime_24h_pct"], "66.7")
            self.assertEqual(api["downtime_24h_seconds"], "1800.0")
            self.assertEqual(api["checks_24h"], "3")
            self.assertEqual(api["sla_target"], "99.9")
            self.assertEqual(api["sla_met_30d"], "False")
            self.assertEqual(api["sla_shortfall_30d_pct"], "33.2")
            self.assertEqual(rows[1]["uptime_24h_pct"], "100.0")
            self.assertEqual(rows[1]["downtime_24h_seconds"], "0.0")
            self.assertEqual(rows[1]["sla_target"], "")

    def test_uptime_format_json_prints_json(self):
        with tempfile.TemporaryDirectory() as d:
            cfg_path = self._setup(d)
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(
                    main(["--config", cfg_path,
                          "--uptime-report",
                          "--uptime-format", "json"]),
                    0)
            payload = json.loads(out.getvalue())
            self.assertEqual(
                [row["name"] for row in payload["endpoints"]],
                ["api", "web"])
            self.assertEqual(
                payload["endpoints"][0]["windows"]["24h"]
                ["uptime_pct"], 66.7)
            self.assertEqual(
                payload["endpoints"][0]["windows"]["24h"]
                ["downtime_seconds"], 1800.0)
            self.assertEqual(
                payload["endpoints"][0]["sla_shortfall_30d_pct"],
                33.2)
            self.assertEqual(
                payload["endpoints"][1]["windows"]["24h"]
                ["uptime_pct"], 100.0)

    def test_uptime_format_csv_writes_out_file(self):
        with tempfile.TemporaryDirectory() as d:
            cfg_path = self._setup(d)
            out_path = os.path.join(d, "uptime.csv")
            self.assertEqual(
                main(["--config", cfg_path, "--uptime-report",
                      "--uptime-format", "csv",
                      "--uptime-out", out_path]), 0)
            with open(out_path, encoding="utf-8") as fh:
                rows = list(csv.DictReader(fh))
            self.assertEqual([row["endpoint"] for row in rows],
                             ["api", "web"])

    def test_uptime_format_json_writes_out_file(self):
        with tempfile.TemporaryDirectory() as d:
            cfg_path = self._setup(d)
            out_path = os.path.join(d, "uptime.json")
            self.assertEqual(
                main(["--config", cfg_path, "--uptime-report",
                      "--uptime-format", "json",
                      "--uptime-out", out_path]), 0)
            with open(out_path, encoding="utf-8") as fh:
                payload = json.load(fh)
            self.assertEqual(
                payload["endpoints"][0]["windows"]["24h"]
                ["uptime_pct"], 66.7)

    def test_uptime_text_still_default(self):
        with tempfile.TemporaryDirectory() as d:
            cfg_path = self._setup(d)
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(
                    main(["--config", cfg_path, "--uptime-report"]),
                    0)
            self.assertIn("Uptime report (generated ", out.getvalue())
            self.assertIn("  api:\n    24h: 66.7% uptime, 30m 0s "
                          "downtime (3 checks)\n", out.getvalue())

    def test_uptime_format_without_flag_exits_2(self):
        with tempfile.TemporaryDirectory() as d:
            cfg_path = self._setup(d)
            with self.assertRaises(SystemExit) as ctx:
                main(["--config", cfg_path,
                      "--uptime-format", "csv"])
            self.assertEqual(ctx.exception.code, 2)

    def test_bad_format_choice_exits_2(self):
        with tempfile.TemporaryDirectory() as d:
            cfg_path = self._setup(d)
            with self.assertRaises(SystemExit) as ctx:
                main(["--config", cfg_path, "--uptime-report",
                      "--uptime-format", "yaml"])
            self.assertEqual(ctx.exception.code, 2)


if __name__ == "__main__":
    unittest.main()
