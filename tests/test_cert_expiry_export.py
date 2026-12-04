"""Tests for the --cert-expiry-report CSV/JSON export: the same rows
as the text report — from the same shared snapshot the dashboard
and the live endpoint read, so the export can never disagree with
them — as CSV (one row per endpoint, expiry epoch and days
remaining as numbers) or JSON (the full snapshot rows plus the
summary counts)."""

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
from healthcheck.server import (cert_expiry_report_payload,
                                cert_expiry_snapshot,
                                endpoint_cert_expiry_text,
                                render_cert_expiry_report_csv,
                                render_cert_expiry_report_json)
from healthcheck.store import History

NOW = 1_700_000_000.0
DAY = 24 * 3600


def _result(name, ok, at, **kwargs):
    return CheckResult(name=name, ok=ok, latency_ms=10.0,
                       checked_at=at, **kwargs)


def _history():
    """Seed: stale's cert lapsed 2 days ago; edge expires in 5 days
    inside its 7-day warning window; api expires in 12 days inside
    its 30-day window; far expires in 20 days, outside its 7-day
    window; web expires in 89 days; db never showed a certificate
    (plain TCP)."""
    hist = History()
    hist.record(_result("stale", True, NOW,
                        cert_expires_at=NOW - 2 * DAY))
    hist.record(_result("edge", True, NOW,
                        cert_expires_at=NOW + 5 * DAY))
    hist.record(_result("api", True, NOW,
                        cert_expires_at=NOW + 12 * DAY))
    hist.record(_result("far", True, NOW,
                        cert_expires_at=NOW + 20 * DAY))
    hist.record(_result("web", True, NOW,
                        cert_expires_at=NOW + 89 * DAY))
    hist.record(_result("db", True, NOW))
    return hist


ENDPOINTS = [
    {"name": "stale", "type": "http", "url": "https://example.com"},
    {"name": "edge", "type": "http", "url": "https://example.com",
     "cert_expiry_warn_days": 7},
    {"name": "api", "type": "http", "url": "https://example.com"},
    {"name": "far", "type": "http", "url": "https://example.com",
     "cert_expiry_warn_days": 7},
    {"name": "web", "type": "http", "url": "https://example.com"},
    {"name": "db", "type": "tcp", "host": "127.0.0.1", "port": 5432},
]


def _snapshot():
    return cert_expiry_snapshot(_history(), ENDPOINTS, now=NOW)


def _csv_rows():
    text = render_cert_expiry_report_csv(_snapshot())
    return list(csv.DictReader(io.StringIO(text)))


class RenderCertExpiryReportCsvTests(unittest.TestCase):
    def test_header_columns(self):
        text = render_cert_expiry_report_csv(_snapshot())
        header = text.splitlines()[0]
        self.assertEqual(
            header,
            "generated_at,endpoint,expires_at,days_remaining,"
            "warn_days,text")

    def test_rows_in_soonest_first_order(self):
        rows = _csv_rows()
        self.assertEqual([row["endpoint"] for row in rows],
                         ["stale", "edge", "api", "far", "web", "db"])

    def test_expired_and_soon_rows_carry_numbers(self):
        rows = {row["endpoint"]: row for row in _csv_rows()}
        stale = rows["stale"]
        self.assertEqual(stale["expires_at"], str(NOW - 2 * DAY))
        self.assertEqual(stale["days_remaining"], "-2")
        self.assertEqual(stale["warn_days"], "30")
        self.assertEqual(stale["text"], "expired")
        edge = rows["edge"]
        self.assertEqual(edge["expires_at"], str(NOW + 5 * DAY))
        self.assertEqual(edge["days_remaining"], "5")
        self.assertEqual(edge["warn_days"], "7")
        self.assertEqual(edge["text"], "5d (soon)")

    def test_ok_row_carries_days_and_warn_window(self):
        rows = {row["endpoint"]: row for row in _csv_rows()}
        far = rows["far"]
        self.assertEqual(far["days_remaining"], "20")
        self.assertEqual(far["warn_days"], "7")
        self.assertEqual(far["text"], "20d")
        self.assertEqual(rows["web"]["days_remaining"], "89")
        self.assertEqual(rows["web"]["text"], "89d")

    def test_unknown_row_is_empty_where_missing(self):
        rows = {row["endpoint"]: row for row in _csv_rows()}
        db = rows["db"]
        self.assertEqual(db["expires_at"], "")
        self.assertEqual(db["days_remaining"], "")
        self.assertEqual(db["warn_days"], "30")
        self.assertEqual(db["text"], "-")

    def test_csv_text_matches_dashboard_text(self):
        # Every row's text is the dashboard's own text for that
        # endpoint, so the export can never disagree with it.
        rows = {row["endpoint"]: row for row in _csv_rows()}
        for ep in ENDPOINTS:
            shown = endpoint_cert_expiry_text(
                _history(), ep["name"], ep, now=NOW)
            self.assertEqual(rows[ep["name"]]["text"], shown)


class RenderCertExpiryReportJsonTests(unittest.TestCase):
    def test_payload_shape(self):
        payload = cert_expiry_report_payload(_snapshot())
        self.assertEqual(payload["generated_at"], NOW)
        self.assertEqual(
            [row["name"] for row in payload["endpoints"]],
            ["stale", "edge", "api", "far", "web", "db"])
        self.assertEqual(payload["summary"], {
            "expired": 1, "expiring_soon": 2,
            "ok": 2, "unknown": 1})

    def test_json_round_trip(self):
        text = render_cert_expiry_report_json(_snapshot())
        payload = json.loads(text)
        self.assertEqual(payload["generated_at"], NOW)
        by_name = {row["name"]: row
                   for row in payload["endpoints"]}
        self.assertEqual(by_name["stale"]["days_remaining"], -2)
        self.assertEqual(by_name["stale"]["expires_at"],
                         NOW - 2 * DAY)
        self.assertEqual(by_name["stale"]["text"], "expired")
        self.assertEqual(by_name["edge"]["days_remaining"], 5)
        self.assertEqual(by_name["edge"]["warn_days"], 7)
        self.assertEqual(by_name["edge"]["text"], "5d (soon)")
        self.assertIsNone(by_name["db"]["expires_at"])
        self.assertIsNone(by_name["db"]["days_remaining"])
        self.assertEqual(by_name["db"]["text"], "-")
        self.assertEqual(payload["summary"]["expired"], 1)
        self.assertEqual(payload["summary"]["expiring_soon"], 2)
        self.assertEqual(payload["summary"]["ok"], 2)
        self.assertEqual(payload["summary"]["unknown"], 1)


class CertExpiryExportCliTests(unittest.TestCase):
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
        hist = History()
        now = time.time()
        # 12 days plus an hour: the report runs a fraction of a
        # second later, so a bare 12 days would floor to 11.
        hist.record(_result("api", True, now,
                            cert_expires_at=now + 12 * DAY + 3600))
        hist.record(_result("web", True, now))
        save_history(hist, hist_path)
        return cfg_path

    def test_cert_expiry_format_csv_prints_csv(self):
        with tempfile.TemporaryDirectory() as d:
            cfg_path = self._setup(d)
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(
                    main(["--config", cfg_path,
                          "--cert-expiry-report",
                          "--cert-expiry-format", "csv"]),
                    0)
            rows = list(csv.DictReader(io.StringIO(out.getvalue())))
            self.assertEqual([row["endpoint"] for row in rows],
                             ["api", "web"])
            api = rows[0]
            self.assertEqual(api["days_remaining"], "12")
            self.assertEqual(api["warn_days"], "30")
            self.assertEqual(api["text"], "12d (soon)")
            self.assertEqual(rows[1]["expires_at"], "")
            self.assertEqual(rows[1]["days_remaining"], "")
            self.assertEqual(rows[1]["text"], "-")

    def test_cert_expiry_format_json_prints_json(self):
        with tempfile.TemporaryDirectory() as d:
            cfg_path = self._setup(d)
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(
                    main(["--config", cfg_path,
                          "--cert-expiry-report",
                          "--cert-expiry-format", "json"]),
                    0)
            payload = json.loads(out.getvalue())
            self.assertEqual(
                [row["name"] for row in payload["endpoints"]],
                ["api", "web"])
            self.assertEqual(payload["endpoints"][0]["days_remaining"],
                             12)
            self.assertEqual(payload["endpoints"][0]["text"],
                             "12d (soon)")
            self.assertIsNone(payload["endpoints"][1]["expires_at"])
            self.assertEqual(payload["summary"]["expiring_soon"], 1)
            self.assertEqual(payload["summary"]["unknown"], 1)

    def test_cert_expiry_format_csv_writes_out_file(self):
        with tempfile.TemporaryDirectory() as d:
            cfg_path = self._setup(d)
            out_path = os.path.join(d, "cert.csv")
            self.assertEqual(
                main(["--config", cfg_path, "--cert-expiry-report",
                      "--cert-expiry-format", "csv",
                      "--cert-expiry-out", out_path]), 0)
            with open(out_path, encoding="utf-8") as fh:
                rows = list(csv.DictReader(fh))
            self.assertEqual([row["endpoint"] for row in rows],
                             ["api", "web"])

    def test_cert_expiry_format_without_flag_exits_2(self):
        with tempfile.TemporaryDirectory() as d:
            cfg_path = self._setup(d)
            with self.assertRaises(SystemExit) as ctx:
                main(["--config", cfg_path,
                      "--cert-expiry-format", "csv"])
            self.assertEqual(ctx.exception.code, 2)

    def test_bad_format_choice_exits_2(self):
        with tempfile.TemporaryDirectory() as d:
            cfg_path = self._setup(d)
            with self.assertRaises(SystemExit) as ctx:
                main(["--config", cfg_path, "--cert-expiry-report",
                      "--cert-expiry-format", "yaml"])
            self.assertEqual(ctx.exception.code, 2)


if __name__ == "__main__":
    unittest.main()
