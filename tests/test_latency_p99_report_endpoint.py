"""Tests for the --endpoint NAME filter for the one-shot
--latency-p99-report: the same filter the live `GET /api/latency-p99`
gained earlier, now for the CLI report — text, CSV, and JSON
all scoped to one endpoint row, built from the same shared
`latency_p99_snapshot` (and the same shared
`latency_p99_report_payload` for the JSON) the unfiltered report
and the live endpoint read, so the filtered CLI report can
never disagree with the filtered endpoint. The summary counts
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
from healthcheck.cli import load_history, main, save_history
from healthcheck.server import (latency_p99_report_payload,
                                latency_p99_snapshot, make_handler)
from healthcheck.store import History


def _result(name, latency, at):
    return CheckResult(name=name, ok=True, latency_ms=latency,
                       checked_at=at)


def _history(now=None):
    """api: p99 2012.3 ms over its 1500 ms threshold (alerting);
    web: p99 210.0 ms, inside the same threshold. Seeded at
    the current time, so the report's 24-hour window sees
    the latencies — a fixed epoch would fall outside it."""
    now = time.time() if now is None else now
    hist = History()
    hist.record(_result("api", 2012.3, now))
    hist.record(_result("web", 210.0, now))
    return hist


ENDPOINTS = [
    {"name": "api", "type": "http", "url": "https://example.com",
     "latency_p99_threshold_ms": 1500},
    {"name": "web", "type": "tcp", "host": "127.0.0.1", "port": 1,
     "latency_p99_threshold_ms": 1500},
]


class LatencyP99ReportEndpointCliTests(unittest.TestCase):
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
                     "port": 1, "timeout": 1,
                     "latency_p99_threshold_ms": 1500},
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
                    main(["--config", cfg_path, "--latency-p99-report",
                          "--endpoint", "api"]), 0)
            text = out.getvalue()
            self.assertIn("  api: ALERT 2012.3 > 1500 ms "
                          "(threshold 1500 ms)", text)
            self.assertNotIn("  web:", text)

    def test_text_report_summary_counts_only_the_row_served(self):
        with tempfile.TemporaryDirectory() as d:
            cfg_path = self._setup(d)
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(
                    main(["--config", cfg_path, "--latency-p99-report",
                          "--endpoint", "api"]), 0)
            text = out.getvalue()
            self.assertIn("  Summary: 1 alerting, 0 within threshold, "
                          "0 no data, 0 no threshold", text)

    def test_text_report_filters_to_the_other_endpoint(self):
        with tempfile.TemporaryDirectory() as d:
            cfg_path = self._setup(d)
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(
                    main(["--config", cfg_path, "--latency-p99-report",
                          "--endpoint", "web"]), 0)
            text = out.getvalue()
            self.assertIn("  web: p99 210.0 / 1500 ms "
                          "(threshold 1500 ms)", text)
            self.assertIn("  Summary: 0 alerting, 1 within threshold, "
                          "0 no data, 0 no threshold", text)

    def test_csv_export_filters_to_one_row(self):
        with tempfile.TemporaryDirectory() as d:
            cfg_path = self._setup(d)
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(
                    main(["--config", cfg_path, "--latency-p99-report",
                          "--latency-p99-format", "csv",
                          "--endpoint", "api"]), 0)
            rows = list(csv.DictReader(io.StringIO(out.getvalue())))
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["endpoint"], "api")
            self.assertEqual(rows[0]["p99_ms"], "2012.3")
            self.assertEqual(rows[0]["threshold_ms"], "1500")
            self.assertEqual(rows[0]["overage_ms"], "512.3")
            self.assertEqual(rows[0]["alert"], "true")
            self.assertEqual(rows[0]["text"], "ALERT 2012.3 > 1500 ms")

    def test_json_export_filters_to_one_row(self):
        with tempfile.TemporaryDirectory() as d:
            cfg_path = self._setup(d)
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(
                    main(["--config", cfg_path, "--latency-p99-report",
                          "--latency-p99-format", "json",
                          "--endpoint", "api"]), 0)
            payload = json.loads(out.getvalue())
            self.assertEqual(
                [row["name"] for row in payload["endpoints"]],
                ["api"])
            self.assertEqual(
                payload["endpoints"][0]["p99_ms"], 2012.3)
            self.assertEqual(payload["window_hours"], 24)
            self.assertEqual(payload["summary"],
                             {"alerting": 1, "within_threshold": 0,
                              "no_data": 0, "no_threshold": 0})
            # The filtered JSON is the shared payload built
            # from the filtered snapshot — the same builder
            # the live endpoint reads. Rebuild it from the
            # history the CLI itself read, so the recorded
            # latencies are identical, not re-seeded a
            # fraction of a second later.
            history = load_history(os.path.join(d, "history.json"))
            expected = latency_p99_report_payload(
                latency_p99_snapshot(history, [ENDPOINTS[0]],
                                     now=payload["generated_at"]))
            self.assertEqual(payload, expected)

    def test_json_export_filters_to_the_other_endpoint(self):
        with tempfile.TemporaryDirectory() as d:
            cfg_path = self._setup(d)
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(
                    main(["--config", cfg_path, "--latency-p99-report",
                          "--latency-p99-format", "json",
                          "--endpoint", "web"]), 0)
            payload = json.loads(out.getvalue())
            self.assertEqual(
                [row["name"] for row in payload["endpoints"]],
                ["web"])
            self.assertEqual(
                payload["endpoints"][0]["p99_ms"], 210.0)
            self.assertFalse(payload["endpoints"][0]["alert"])
            self.assertEqual(payload["summary"],
                             {"alerting": 0, "within_threshold": 1,
                              "no_data": 0, "no_threshold": 0})

    def test_filtered_csv_writes_out_file(self):
        with tempfile.TemporaryDirectory() as d:
            cfg_path = self._setup(d)
            out_path = os.path.join(d, "p99.csv")
            self.assertEqual(
                main(["--config", cfg_path, "--latency-p99-report",
                      "--latency-p99-format", "csv",
                      "--endpoint", "web",
                      "--latency-p99-out", out_path]), 0)
            with open(out_path, encoding="utf-8") as fh:
                rows = list(csv.DictReader(fh))
            self.assertEqual([row["endpoint"] for row in rows],
                             ["web"])

    def test_unknown_endpoint_exits_2_and_names_it(self):
        with tempfile.TemporaryDirectory() as d:
            cfg_path = self._setup(d)
            err = io.StringIO()
            with redirect_stderr(err):
                with self.assertRaises(SystemExit) as ctx:
                    main(["--config", cfg_path, "--latency-p99-report",
                          "--endpoint", "nope"])
            self.assertEqual(ctx.exception.code, 2)
            self.assertIn("unknown endpoint: nope", err.getvalue())

    def test_unknown_endpoint_exits_2_in_json_format_too(self):
        with tempfile.TemporaryDirectory() as d:
            cfg_path = self._setup(d)
            err = io.StringIO()
            with redirect_stderr(err):
                with self.assertRaises(SystemExit) as ctx:
                    main(["--config", cfg_path, "--latency-p99-report",
                          "--latency-p99-format", "json",
                          "--endpoint", "nope"])
            self.assertEqual(ctx.exception.code, 2)
            self.assertIn("unknown endpoint: nope", err.getvalue())

    def test_endpoint_without_a_report_flag_exits_2(self):
        with tempfile.TemporaryDirectory() as d:
            cfg_path = self._setup(d)
            with self.assertRaises(SystemExit) as ctx:
                main(["--config", cfg_path, "--endpoint", "api"])
            self.assertEqual(ctx.exception.code, 2)

    def test_endpoint_still_works_with_latency_p95_report(self):
        # Sharing the flag must not break its previous user.
        with tempfile.TemporaryDirectory() as d:
            cfg_path = self._setup(d)
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(
                    main(["--config", cfg_path, "--latency-p95-report",
                          "--latency-p95-format", "json",
                          "--endpoint", "api"]), 0)
            payload = json.loads(out.getvalue())
            self.assertEqual([row["name"] for row in
                              payload["endpoints"]], ["api"])


class LatencyP99ReportEndpointLiveSmokeTests(unittest.TestCase):
    def test_filtered_cli_json_agrees_with_filtered_live_endpoint(self):
        # The one-shot report and the live endpoint both build
        # on the shared snapshot and payload builder, so the
        # filtered CLI JSON and the filtered live endpoint must
        # serve the same row and the same summary — a smoke test
        # across the two surfaces, not just within one.
        hist = _history()
        server = ThreadingHTTPServer(
            ("127.0.0.1", 0), make_handler(hist, ENDPOINTS))
        port = server.server_address[1]
        threading.Thread(target=server.serve_forever,
                         daemon=True).start()
        try:
            with urllib.request.urlopen(
                    f"http://127.0.0.1:{port}/api/latency-p99"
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
                         "latency_p99_threshold_ms": 1500},
                        {"name": "web", "type": "tcp",
                         "host": "127.0.0.1", "port": 1, "timeout": 1,
                         "latency_p99_threshold_ms": 1500},
                    ],
                }, fh)
            save_history(hist, hist_path)
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(
                    main(["--config", cfg_path, "--latency-p99-report",
                          "--latency-p99-format", "json",
                          "--endpoint", "api"]), 0)
            cli = json.loads(out.getvalue())
        # generated_at differs by the seconds between the two
        # calls; the rows, the window, and the summary served
        # must not.
        self.assertEqual(cli["endpoints"], live["endpoints"])
        self.assertEqual(cli["window_hours"], live["window_hours"])
        self.assertEqual(cli["summary"], live["summary"])


if __name__ == "__main__":
    unittest.main()
