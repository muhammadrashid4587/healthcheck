"""Tests for the --endpoint NAME filter for the one-shot
--cert-expiry-report: the same filter the live `GET /api/cert-expiry`
gained in 0.88.0, now for the CLI report — text, CSV, and JSON
all scoped to one endpoint row, built from the same shared
`cert_expiry_snapshot` (and the same shared
`cert_expiry_report_payload` for the JSON) the unfiltered report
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
from healthcheck.server import (cert_expiry_report_payload,
                                cert_expiry_snapshot, make_handler)
from healthcheck.store import History

DAY = 24 * 3600


def _result(name, ok, at, **kwargs):
    return CheckResult(name=name, ok=ok, latency_ms=10.0,
                       checked_at=at, **kwargs)


def _history(now=None):
    """api: certificate expires in 12 days plus an hour (inside
    its 30-day warning window, so "soon"); web: no certificate
    ever seen. The extra hour matters: the report runs a
    fraction of a second after seeding, so a bare 12 days
    would floor to 11."""
    now = time.time() if now is None else now
    hist = History()
    hist.record(_result("api", True, now,
                        cert_expires_at=now + 12 * DAY + 3600))
    hist.record(_result("web", True, now))
    return hist


ENDPOINTS = [
    {"name": "api", "type": "http", "url": "https://example.com"},
    {"name": "web", "type": "tcp", "host": "127.0.0.1", "port": 1},
]


class CertExpiryReportEndpointCliTests(unittest.TestCase):
    def _setup(self, d):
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
        save_history(_history(), hist_path)
        return cfg_path

    def test_text_report_filters_to_one_endpoint(self):
        with tempfile.TemporaryDirectory() as d:
            cfg_path = self._setup(d)
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(
                    main(["--config", cfg_path, "--cert-expiry-report",
                          "--endpoint", "api"]), 0)
            text = out.getvalue()
            self.assertIn("  api: 12d (soon) (warn 30d)", text)
            self.assertNotIn("  web:", text)

    def test_text_report_summary_counts_only_the_row_served(self):
        with tempfile.TemporaryDirectory() as d:
            cfg_path = self._setup(d)
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(
                    main(["--config", cfg_path, "--cert-expiry-report",
                          "--endpoint", "api"]), 0)
            text = out.getvalue()
            self.assertIn("  Summary: 0 expired, 1 expiring soon, "
                          "0 ok, 0 unknown", text)

    def test_text_report_unknown_endpoint_row_counts_one_unknown(self):
        with tempfile.TemporaryDirectory() as d:
            cfg_path = self._setup(d)
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(
                    main(["--config", cfg_path, "--cert-expiry-report",
                          "--endpoint", "web"]), 0)
            text = out.getvalue()
            self.assertIn("  web: - (no certificate seen)", text)
            self.assertIn("  Summary: 0 expired, 0 expiring soon, "
                          "0 ok, 1 unknown", text)

    def test_csv_export_filters_to_one_row(self):
        with tempfile.TemporaryDirectory() as d:
            cfg_path = self._setup(d)
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(
                    main(["--config", cfg_path, "--cert-expiry-report",
                          "--cert-expiry-format", "csv",
                          "--endpoint", "api"]), 0)
            rows = list(csv.DictReader(io.StringIO(out.getvalue())))
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["endpoint"], "api")
            self.assertEqual(rows[0]["days_remaining"], "12")
            self.assertEqual(rows[0]["warn_days"], "30")
            self.assertEqual(rows[0]["text"], "12d (soon)")

    def test_json_export_filters_to_one_row(self):
        with tempfile.TemporaryDirectory() as d:
            cfg_path = self._setup(d)
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(
                    main(["--config", cfg_path, "--cert-expiry-report",
                          "--cert-expiry-format", "json",
                          "--endpoint", "api"]), 0)
            payload = json.loads(out.getvalue())
            self.assertEqual(
                [row["name"] for row in payload["endpoints"]],
                ["api"])
            self.assertEqual(
                payload["endpoints"][0]["days_remaining"], 12)
            self.assertEqual(payload["summary"],
                             {"expired": 0, "expiring_soon": 1,
                              "ok": 0, "unknown": 0})
            # The filtered JSON is the shared payload built
            # from the filtered snapshot — the same builder
            # the live endpoint reads. Rebuild it from the
            # history the CLI itself read, so the recorded
            # expiry is identical, not re-seeded a fraction
            # of a second later.
            history = load_history(os.path.join(d, "history.json"))
            expected = cert_expiry_report_payload(
                cert_expiry_snapshot(history, [ENDPOINTS[0]],
                                     now=payload["generated_at"]))
            self.assertEqual(payload, expected)

    def test_json_export_filters_to_the_other_endpoint(self):
        with tempfile.TemporaryDirectory() as d:
            cfg_path = self._setup(d)
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(
                    main(["--config", cfg_path, "--cert-expiry-report",
                          "--cert-expiry-format", "json",
                          "--endpoint", "web"]), 0)
            payload = json.loads(out.getvalue())
            self.assertEqual(
                [row["name"] for row in payload["endpoints"]],
                ["web"])
            self.assertIsNone(payload["endpoints"][0]["expires_at"])
            self.assertIsNone(payload["endpoints"][0]["days_remaining"])
            self.assertEqual(payload["summary"],
                             {"expired": 0, "expiring_soon": 0,
                              "ok": 0, "unknown": 1})

    def test_filtered_csv_writes_out_file(self):
        with tempfile.TemporaryDirectory() as d:
            cfg_path = self._setup(d)
            out_path = os.path.join(d, "certs.csv")
            self.assertEqual(
                main(["--config", cfg_path, "--cert-expiry-report",
                      "--cert-expiry-format", "csv",
                      "--endpoint", "web",
                      "--cert-expiry-out", out_path]), 0)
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
                    main(["--config", cfg_path, "--cert-expiry-report",
                          "--endpoint", "nope"])
            self.assertEqual(ctx.exception.code, 2)
            self.assertIn("unknown endpoint: nope", err.getvalue())

    def test_unknown_endpoint_exits_2_in_json_format_too(self):
        with tempfile.TemporaryDirectory() as d:
            cfg_path = self._setup(d)
            err = io.StringIO()
            with redirect_stderr(err):
                with self.assertRaises(SystemExit) as ctx:
                    main(["--config", cfg_path, "--cert-expiry-report",
                          "--cert-expiry-format", "json",
                          "--endpoint", "nope"])
            self.assertEqual(ctx.exception.code, 2)
            self.assertIn("unknown endpoint: nope", err.getvalue())

    def test_endpoint_without_a_report_flag_exits_2(self):
        with tempfile.TemporaryDirectory() as d:
            cfg_path = self._setup(d)
            with self.assertRaises(SystemExit) as ctx:
                main(["--config", cfg_path, "--endpoint", "api"])
            self.assertEqual(ctx.exception.code, 2)

    def test_endpoint_still_works_with_downtime_report(self):
        # Sharing the flag must not break its previous user.
        with tempfile.TemporaryDirectory() as d:
            cfg_path = self._setup(d)
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(
                    main(["--config", cfg_path, "--downtime-report",
                          "--downtime-format", "json",
                          "--endpoint", "api"]), 0)
            payload = json.loads(out.getvalue())
            self.assertEqual([row["name"] for row in
                              payload["endpoints"]], ["api"])


class CertExpiryReportEndpointLiveSmokeTests(unittest.TestCase):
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
                    f"http://127.0.0.1:{port}/api/cert-expiry"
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
                         "host": "127.0.0.1", "port": 1, "timeout": 1},
                        {"name": "web", "type": "tcp",
                         "host": "127.0.0.1", "port": 1, "timeout": 1},
                    ],
                }, fh)
            save_history(hist, hist_path)
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(
                    main(["--config", cfg_path, "--cert-expiry-report",
                          "--cert-expiry-format", "json",
                          "--endpoint", "api"]), 0)
            cli = json.loads(out.getvalue())
        # generated_at differs by the seconds between the two
        # calls; the rows and the summary served must not.
        self.assertEqual(cli["endpoints"], live["endpoints"])
        self.assertEqual(cli["summary"], live["summary"])


if __name__ == "__main__":
    unittest.main()
