"""Tests for the --endpoint NAME filter for the one-shot
--downtime-report: the same filter the live `GET /api/downtime`
gained in 0.87.0, now for the CLI report — text, CSV, and JSON
all scoped to one endpoint row, built from the same shared
`downtime_snapshot` (and the same shared
`downtime_report_payload` for the JSON) the unfiltered report
and the live endpoint read, so the filtered CLI report can
never disagree with the filtered endpoint. The Total row sums
only the rows actually served. An unknown name is a usage
error (exit 2) naming the name, like --incidents."""

import csv
import io
import json
import os
import tempfile
import threading
import time
import unittest
import urllib.request
from contextlib import redirect_stderr, redirect_stdout
from http.server import ThreadingHTTPServer

from healthcheck.checker import CheckResult
from healthcheck.cli import main, save_history
from healthcheck.server import (downtime_report_payload,
                                downtime_snapshot, make_handler)
from healthcheck.store import History


def _result(name, ok, at, **kwargs):
    return CheckResult(name=name, ok=ok, latency_ms=10.0,
                       checked_at=at, **kwargs)


def _history(now=None):
    """api: up 2 hours ago, down 1 hour ago, back up 30 minutes
    ago — 30 minutes of downtime in every window. web: up 1
    hour ago, no downtime."""
    now = time.time() if now is None else now
    hist = History()
    hist.record(_result("api", True, now - 7200))
    hist.record(_result("api", False, now - 3600))
    hist.record(_result("api", True, now - 1800))
    hist.record(_result("web", True, now - 3600))
    return hist


ENDPOINTS = [
    {"name": "api", "sla_target": 99.9},
    {"name": "web"},
]


class DowntimeReportEndpointCliTests(unittest.TestCase):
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
        save_history(_history(), hist_path)
        return cfg_path

    def test_text_report_filters_to_one_endpoint(self):
        with tempfile.TemporaryDirectory() as d:
            cfg_path = self._setup(d)
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(
                    main(["--config", cfg_path, "--downtime-report",
                          "--endpoint", "api"]), 0)
            text = out.getvalue()
            self.assertIn("  api:\n    24h: 30m 0s downtime\n"
                          "    7d: 30m 0s downtime\n"
                          "    30d: 30m 0s downtime\n", text)
            self.assertNotIn("  web:\n", text)

    def test_text_report_total_sums_only_the_row_served(self):
        with tempfile.TemporaryDirectory() as d:
            cfg_path = self._setup(d)
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(
                    main(["--config", cfg_path, "--downtime-report",
                          "--endpoint", "api"]), 0)
            text = out.getvalue()
            self.assertIn("  Total:\n    24h: 30m 0s downtime\n"
                          "    7d: 30m 0s downtime\n"
                          "    30d: 30m 0s downtime\n", text)

    def test_csv_export_filters_to_one_row_plus_total(self):
        with tempfile.TemporaryDirectory() as d:
            cfg_path = self._setup(d)
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(
                    main(["--config", cfg_path, "--downtime-report",
                          "--downtime-format", "csv",
                          "--endpoint", "api"]), 0)
            rows = list(csv.DictReader(io.StringIO(out.getvalue())))
            self.assertEqual(len(rows), 2)
            self.assertEqual(rows[0]["endpoint"], "api")
            self.assertEqual(rows[0]["downtime_24h_seconds"], "1800.0")
            self.assertEqual(rows[0]["downtime_7d_seconds"], "1800.0")
            self.assertEqual(rows[0]["downtime_30d_seconds"], "1800.0")
            self.assertEqual(rows[1]["endpoint"], "Total")
            self.assertEqual(rows[1]["downtime_24h_seconds"], "1800.0")

    def test_json_export_filters_to_one_row(self):
        with tempfile.TemporaryDirectory() as d:
            cfg_path = self._setup(d)
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(
                    main(["--config", cfg_path, "--downtime-report",
                          "--downtime-format", "json",
                          "--endpoint", "api"]), 0)
            payload = json.loads(out.getvalue())
            self.assertEqual(
                [row["name"] for row in payload["endpoints"]],
                ["api"])
            self.assertEqual(
                payload["endpoints"][0]["windows"]["24h"]
                ["downtime_seconds"], 1800.0)
            self.assertEqual(payload["total"],
                             {"24h": 1800.0, "7d": 1800.0,
                              "30d": 1800.0})
            # The filtered JSON is the shared payload built
            # from the filtered snapshot — the same builder
            # the live endpoint reads.
            expected = downtime_report_payload(
                downtime_snapshot(_history(payload["generated_at"]),
                                  [ENDPOINTS[0]],
                                  now=payload["generated_at"]))
            self.assertEqual(payload, expected)

    def test_json_export_filters_to_the_other_endpoint(self):
        with tempfile.TemporaryDirectory() as d:
            cfg_path = self._setup(d)
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(
                    main(["--config", cfg_path, "--downtime-report",
                          "--downtime-format", "json",
                          "--endpoint", "web"]), 0)
            payload = json.loads(out.getvalue())
            self.assertEqual(
                [row["name"] for row in payload["endpoints"]],
                ["web"])
            self.assertEqual(
                payload["endpoints"][0]["windows"]["24h"]
                ["downtime_seconds"], 0.0)
            self.assertEqual(payload["total"],
                             {"24h": 0.0, "7d": 0.0, "30d": 0.0})

    def test_filtered_csv_writes_out_file(self):
        with tempfile.TemporaryDirectory() as d:
            cfg_path = self._setup(d)
            out_path = os.path.join(d, "downtime.csv")
            self.assertEqual(
                main(["--config", cfg_path, "--downtime-report",
                      "--downtime-format", "csv",
                      "--endpoint", "web",
                      "--downtime-out", out_path]), 0)
            with open(out_path, encoding="utf-8") as fh:
                rows = list(csv.DictReader(fh))
            self.assertEqual([row["endpoint"] for row in rows],
                             ["web", "Total"])

    def test_unknown_endpoint_exits_2_and_names_it(self):
        with tempfile.TemporaryDirectory() as d:
            cfg_path = self._setup(d)
            err = io.StringIO()
            with redirect_stderr(err):
                with self.assertRaises(SystemExit) as ctx:
                    main(["--config", cfg_path, "--downtime-report",
                          "--endpoint", "nope"])
            self.assertEqual(ctx.exception.code, 2)
            self.assertIn("unknown endpoint: nope", err.getvalue())

    def test_unknown_endpoint_exits_2_in_json_format_too(self):
        with tempfile.TemporaryDirectory() as d:
            cfg_path = self._setup(d)
            err = io.StringIO()
            with redirect_stderr(err):
                with self.assertRaises(SystemExit) as ctx:
                    main(["--config", cfg_path, "--downtime-report",
                          "--downtime-format", "json",
                          "--endpoint", "nope"])
            self.assertEqual(ctx.exception.code, 2)
            self.assertIn("unknown endpoint: nope", err.getvalue())

    def test_endpoint_without_a_report_flag_exits_2(self):
        with tempfile.TemporaryDirectory() as d:
            cfg_path = self._setup(d)
            with self.assertRaises(SystemExit) as ctx:
                main(["--config", cfg_path, "--endpoint", "api"])
            self.assertEqual(ctx.exception.code, 2)

    def test_endpoint_still_works_with_uptime_report(self):
        # Sharing the flag must not break its previous user.
        with tempfile.TemporaryDirectory() as d:
            cfg_path = self._setup(d)
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(
                    main(["--config", cfg_path, "--uptime-report",
                          "--uptime-format", "json",
                          "--endpoint", "api"]), 0)
            payload = json.loads(out.getvalue())
            self.assertEqual([row["name"] for row in
                              payload["endpoints"]], ["api"])


class DowntimeReportEndpointLiveSmokeTests(unittest.TestCase):
    def test_filtered_cli_json_agrees_with_filtered_live_endpoint(self):
        # The one-shot report and the live endpoint both build
        # on the shared snapshot and payload builder, so the
        # filtered CLI JSON and the filtered live endpoint must
        # serve the same row and the same total — a smoke test
        # across the two surfaces, not just within one.
        hist = _history()
        server = ThreadingHTTPServer(
            ("127.0.0.1", 0), make_handler(hist, ENDPOINTS))
        port = server.server_address[1]
        threading.Thread(target=server.serve_forever,
                         daemon=True).start()
        try:
            with urllib.request.urlopen(
                    f"http://127.0.0.1:{port}/api/downtime"
                    "?endpoint=api") as resp:
                self.assertEqual(resp.status, 200)
                live = json.loads(resp.read().decode("utf-8"))
        finally:
            server.shutdown()
            server.server_close()
        with tempfile.TemporaryDirectory() as d:
            cfg_path = os.path.join(d, "config.json")
            hist_path = os.path.join(d, "history.json")
            with open(cfg_path, "w", encoding="utf-8") as fh:
                json.dump({
                    "history_file": hist_path,
                    "endpoints": [
                        {"name": "api", "type": "tcp",
                         "host": "127.0.0.1", "port": 1, "timeout": 1,
                         "sla_target": 99.9},
                        {"name": "web", "type": "tcp",
                         "host": "127.0.0.1", "port": 1, "timeout": 1},
                    ],
                }, fh)
            save_history(hist, hist_path)
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(
                    main(["--config", cfg_path, "--downtime-report",
                          "--downtime-format", "json",
                          "--endpoint", "api"]), 0)
            cli = json.loads(out.getvalue())
        # generated_at differs by the seconds between the two
        # calls; the rows and the total served must not.
        self.assertEqual(cli["endpoints"], live["endpoints"])
        self.assertEqual(cli["total"], live["total"])


if __name__ == "__main__":
    unittest.main()
