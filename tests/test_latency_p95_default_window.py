"""Tests for the configured default p95 window: `latency_p95_window_hours`
in the config (or --latency-p95-default-window-hours, which wins)
threads through the dashboard, GET /api/status, the digest's
latency-p95 section, the live p95 breach alerts, GET
/api/latency-p95 (its default, overridable per call with
?window_hours=N), the one-shot report (its default, overridable
with --latency-p95-window-hours), and the static status page — all
on the same shared `latency_p95_snapshot`, so they can never
disagree about which window the p95 covers. The CSV export carries
the window too.
"""

import argparse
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

import healthcheck.alerts as alerts
from healthcheck.alerts import LatencyP95Alerter
from healthcheck.checker import CheckResult
from healthcheck.cli import (latency_p95_window_hours, load_config, main,
                             make_latency_p95_alerter, save_history,
                             validate_latency_p95_window_hours)
from healthcheck.digest import build_digest, render_digest_email
from healthcheck.server import (latency_p95_snapshot, make_handler,
                                render_dashboard,
                                render_latency_p95_report_csv,
                                status_snapshot)
from healthcheck.statuspage import render_status_page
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


def _namespace(**kwargs):
    """An argparse-like namespace for the resolver, with only the
    flag it reads set."""
    args = argparse.Namespace(latency_p95_default_window_hours=None)
    for key, value in kwargs.items():
        setattr(args, key, value)
    return args


class ResolverTests(unittest.TestCase):
    def test_default_is_24_hours(self):
        self.assertEqual(latency_p95_window_hours({}, _namespace()), 24)

    def test_config_value_is_used(self):
        self.assertEqual(
            latency_p95_window_hours({"latency_p95_window_hours": 1},
                                     _namespace()),
            1)

    def test_fractional_config_value_is_used(self):
        self.assertEqual(
            latency_p95_window_hours({"latency_p95_window_hours": 0.5},
                                     _namespace()),
            0.5)

    def test_flag_wins_over_config(self):
        self.assertEqual(
            latency_p95_window_hours(
                {"latency_p95_window_hours": 1},
                _namespace(latency_p95_default_window_hours=6)),
            6)

    def test_bad_values_are_rejected(self):
        for bad in (0, -1, "1", True, float("nan"), float("inf")):
            with self.subTest(value=bad), self.assertRaises(ValueError):
                validate_latency_p95_window_hours(bad)

    def test_bad_config_value_is_rejected_at_load(self):
        with tempfile.TemporaryDirectory() as d:
            cfg_path = os.path.join(d, "config.json")
            with open(cfg_path, "w", encoding="utf-8") as fh:
                json.dump({
                    "latency_p95_window_hours": 0,
                    "endpoints": [
                        {"name": "slow", "type": "http",
                         "url": "https://example.com"},
                    ],
                }, fh)
            with self.assertRaises(ValueError):
                load_config(cfg_path)


class AlerterWindowTests(unittest.TestCase):
    def setUp(self):
        self.history = _history()
        self._real_post = alerts.post_alert
        self.sent = []
        alerts.post_alert = lambda url, payload, timeout=5.0: (
            self.sent.append((url, payload)) or True)

    def tearDown(self):
        alerts.post_alert = self._real_post

    def test_narrow_window_does_not_fire(self):
        alerter = LatencyP95Alerter("http://hooks.example/p95",
                                    window_hours=1)
        sent = alerter.maybe_alert(self.history, ENDPOINTS, now=NOW)
        self.assertEqual(sent, [])
        self.assertEqual(self.sent, [])

    def test_default_window_fires_and_names_the_window(self):
        alerter = LatencyP95Alerter("http://hooks.example/p95")
        sent = alerter.maybe_alert(self.history, ENDPOINTS, now=NOW)
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0]["p95_ms"], 812.3)
        self.assertEqual(sent[0]["window_hours"], 24)

    def test_configured_window_is_carried_in_the_payload(self):
        alerter = LatencyP95Alerter("http://hooks.example/p95",
                                    window_hours=1)
        # A history whose p95 is over the threshold even in the
        # last hour: the payload must name the 1-hour window.
        hist = History()
        hist.record(_result("slow", 812.3, NOW - 1800))
        hist.record(_result("slow", 810.0, NOW))
        sent = alerter.maybe_alert(hist, ENDPOINTS, now=NOW)
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0]["window_hours"], 1)

    def test_make_alerter_reads_the_config_window(self):
        cfg = {"webhook_url": "http://hooks.example/p95",
               "latency_p95_window_hours": 1,
               "endpoints": ENDPOINTS}
        alerter = make_latency_p95_alerter(cfg, _namespace())
        self.assertIsNotNone(alerter)
        self.assertEqual(alerter.window_hours, 1)


class DashboardWindowTests(unittest.TestCase):
    def test_dashboard_uses_the_configured_window(self):
        page = render_dashboard(_history(), ENDPOINTS, now=NOW,
                                latency_p95_window_hours=1)
        self.assertIn("p95 210.0 / 400 ms", page)
        self.assertNotIn("ALERT 812.3", page)

    def test_dashboard_defaults_to_24_hours(self):
        page = render_dashboard(_history(), ENDPOINTS, now=NOW)
        self.assertIn("ALERT 812.3 &gt; 400 ms", page)

    def test_status_snapshot_uses_the_configured_window(self):
        snap = status_snapshot(_history(), ENDPOINTS, now=NOW,
                               latency_p95_window_hours=1)
        self.assertFalse(snap["endpoints"][0]["latency_p95_alert"])
        snap = status_snapshot(_history(), ENDPOINTS, now=NOW)
        self.assertTrue(snap["endpoints"][0]["latency_p95_alert"])


class HandlerWindowTests(unittest.TestCase):
    def setUp(self):
        now = time.time()
        self.history = History()
        self.history.record(_result("slow", 812.3, now - 2 * 3600))
        self.history.record(_result("slow", 210.0, now))
        # The shared-dict form run_forever passes: the server
        # reads it per request, so a reload can change it.
        self.window = {"hours": 1}
        self.server = ThreadingHTTPServer(
            ("127.0.0.1", 0),
            make_handler(self.history, ENDPOINTS,
                         latency_p95_window=self.window))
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

    def test_latency_p95_endpoint_defaults_to_the_configured_window(self):
        status, _, body = self._get("/api/latency-p95")
        self.assertEqual(status, 200)
        payload = json.loads(body)
        self.assertEqual(payload["window_hours"], 1)
        self.assertEqual(payload["endpoints"][0]["p95_ms"], 210.0)
        self.assertFalse(payload["endpoints"][0]["alert"])

    def test_query_window_still_overrides_the_default(self):
        status, _, body = self._get(
            "/api/latency-p95?window_hours=24")
        self.assertEqual(status, 200)
        payload = json.loads(body)
        self.assertEqual(payload["window_hours"], 24)
        self.assertTrue(payload["endpoints"][0]["alert"])

    def test_status_endpoint_uses_the_configured_window(self):
        status, _, body = self._get("/api/status")
        self.assertEqual(status, 200)
        payload = json.loads(body)
        self.assertFalse(
            payload["endpoints"][0]["latency_p95_alert"])

    def test_dashboard_uses_the_configured_window(self):
        status, _, body = self._get("/")
        self.assertEqual(status, 200)
        self.assertIn("p95 210.0 / 400 ms", body)
        self.assertNotIn("ALERT 812.3", body)

    def test_changing_the_shared_dict_changes_the_default(self):
        # A SIGHUP reload writes the new window into the same
        # dict; the next request must see it, with no restart.
        self.window["hours"] = 24
        status, _, body = self._get("/api/latency-p95")
        self.assertEqual(json.loads(body)["window_hours"], 24)

    def test_plain_number_window_works_too(self):
        server = ThreadingHTTPServer(
            ("127.0.0.1", 0),
            make_handler(self.history, ENDPOINTS,
                         latency_p95_window=1))
        port = server.server_address[1]
        threading.Thread(target=server.serve_forever,
                         daemon=True).start()
        try:
            with urllib.request.urlopen(
                    f"http://127.0.0.1:{port}/api/latency-p95") as resp:
                payload = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(payload["window_hours"], 1)
        finally:
            server.shutdown()
            server.server_close()


class DigestWindowTests(unittest.TestCase):
    def test_email_names_the_configured_window(self):
        snapshot = latency_p95_snapshot(_history(), ENDPOINTS, now=NOW,
                                        window_hours=1)
        digest = build_digest([], [], 0.0, 60.0, latency_p95=snapshot)
        text = render_digest_email(digest, "monitor@example.com",
                                   ["ops@example.com"])
        self.assertIn("Latency p95 alerts (1h window, "
                      "1 endpoint(s)):", text)
        self.assertIn("slow: p95 210.0 / 400 ms", text)
        self.assertIn("Summary: 0 alerting, 1 within threshold, "
                      "0 no data, 0 no threshold", text)

    def test_fractional_window_formats_cleanly(self):
        snapshot = latency_p95_snapshot(_history(), ENDPOINTS, now=NOW,
                                        window_hours=0.5)
        digest = build_digest([], [], 0.0, 60.0, latency_p95=snapshot)
        text = render_digest_email(digest, "monitor@example.com",
                                   ["ops@example.com"])
        self.assertIn("Latency p95 alerts (0.5h window, ", text)


class StatusPageWindowTests(unittest.TestCase):
    def test_status_page_uses_the_configured_window(self):
        page = render_status_page(_history(), ENDPOINTS, now=NOW,
                                  latency_p95_window_hours=1)
        self.assertIn("p95 210.0 / 400 ms", page)
        self.assertNotIn("ALERT 812.3", page)

    def test_status_page_defaults_to_24_hours(self):
        page = render_status_page(_history(), ENDPOINTS, now=NOW)
        self.assertIn("ALERT 812.3 &gt; 400 ms", page)


class ReportDefaultWindowTests(unittest.TestCase):
    def _setup(self, d, window=None):
        cfg_path = os.path.join(d, "config.json")
        hist_path = os.path.join(d, "history.json")
        cfg = {
            "history_file": hist_path,
            "endpoints": [
                {"name": "slow", "type": "http",
                 "url": "https://example.com",
                 "latency_p95_threshold_ms": 400},
            ],
        }
        if window is not None:
            cfg["latency_p95_window_hours"] = window
        with open(cfg_path, "w", encoding="utf-8") as fh:
            json.dump(cfg, fh)
        hist = History()
        now = time.time()
        hist.record(_result("slow", 812.3, now - 2 * 3600))
        hist.record(_result("slow", 210.0, now))
        save_history(hist, hist_path)
        return cfg_path

    def test_report_defaults_to_the_configured_window(self):
        with tempfile.TemporaryDirectory() as d:
            cfg_path = self._setup(d, window=1)
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(
                    main(["--config", cfg_path,
                          "--latency-p95-report"]),
                    0)
            text = out.getvalue()
            self.assertIn("Window: last 1 hours", text)
            self.assertIn("slow: p95 210.0 / 400 ms", text)

    def test_report_flag_window_wins_over_the_config(self):
        with tempfile.TemporaryDirectory() as d:
            cfg_path = self._setup(d, window=1)
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(
                    main(["--config", cfg_path,
                          "--latency-p95-report",
                          "--latency-p95-window-hours", "24"]),
                    0)
            text = out.getvalue()
            self.assertIn("Window: last 24 hours", text)
            self.assertIn("slow: ALERT 812.3 > 400 ms", text)

    def test_csv_export_carries_the_window(self):
        snapshot = latency_p95_snapshot(_history(), ENDPOINTS, now=NOW,
                                        window_hours=1)
        csv_text = render_latency_p95_report_csv(snapshot)
        lines = csv_text.strip().splitlines()
        self.assertEqual(
            lines[0],
            "generated_at,endpoint,window_hours,p95_ms,checks,"
            "threshold_ms,"
            "overage_ms,alert,text")
        self.assertIn(",slow,1,210.0,1,400,", lines[1])

    def test_bad_default_window_flag_exits_2(self):
        # A non-positive default window is a usage error, even
        # though the flag needs no --latency-p95-report (it
        # configures the running monitor).
        with tempfile.TemporaryDirectory() as d:
            cfg_path = self._setup(d)
            with self.assertRaises(SystemExit) as ctx:
                main(["--config", cfg_path,
                      "--latency-p95-default-window-hours", "0"])
            self.assertEqual(ctx.exception.code, 2)

    def test_default_window_flag_wins_over_config_for_the_report(self):
        with tempfile.TemporaryDirectory() as d:
            cfg_path = self._setup(d, window=1)
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(
                    main(["--config", cfg_path,
                          "--latency-p95-report",
                          "--latency-p95-default-window-hours", "24"]),
                    0)
            text = out.getvalue()
            self.assertIn("Window: last 24 hours", text)
            self.assertIn("slow: ALERT 812.3 > 400 ms", text)


if __name__ == "__main__":
    unittest.main()
