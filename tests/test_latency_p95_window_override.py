"""Tests for the per-endpoint `latency_p95_window_hours` override:
an endpoint can set its own lookback window for the p95 latency
surfaces (the dashboard's percentiles and Latency p95 alert
columns, GET /api/status, the digest, the live breach alerts, GET
/metrics, and the static status page) instead of the configured
default — so a slow endpoint that only matters over the last hour
can watch the last hour while the rest of the estate watches the
last day. Set in the config file or with --latency-p95-window
NAME=HOURS (repeatable, flag wins). All surfaces resolve the
window through the same `endpoint_p95_window_hours` helper, so
they can never disagree; an explicit per-call window
(?window_hours=N, --latency-p95-window-hours) still wins over the
override. A SIGHUP reload picks up a changed override with no
restart.
"""

import argparse
import io
import json
import os
import tempfile
import threading
import time
import types
import unittest
import urllib.request
from contextlib import redirect_stdout
from http.server import ThreadingHTTPServer

import healthcheck.alerts as alerts
from healthcheck.alerts import LatencyP95Alerter
from healthcheck.checker import CheckResult
from healthcheck.cli import (apply_latency_p95_window_overrides, load_config,
                             main, make_latency_p95_alerter, monitor_loop,
                             parse_latency_p95_window, save_history,
                             validate_latency_p95_window_overrides)
from healthcheck.digest import build_digest, render_digest_email
from healthcheck.server import (endpoint_p95_window_hours,
                                latency_p95_report_payload,
                                latency_p95_snapshot, make_handler,
                                render_dashboard,
                                render_latency_p95_report,
                                render_latency_p95_report_csv,
                                render_metrics, status_snapshot)
from healthcheck.statuspage import render_status_page
from healthcheck.store import History

NOW = 1_700_000_000.0


def _result(name, latency, at):
    return CheckResult(name=name, ok=True, latency_ms=latency,
                       checked_at=at)


def _history():
    """Seed: slow and steady were both 812.3 ms two hours ago and
    210.0 ms just now; over 24 hours the p95 is 812.3 ms (over
    the 400 ms threshold), over the last hour it is 210.0 ms
    (inside it). Slow overrides its window to 1 hour; steady
    takes the 24-hour default."""
    hist = History()
    hist.record(_result("slow", 812.3, NOW - 2 * 3600))
    hist.record(_result("slow", 210.0, NOW))
    hist.record(_result("steady", 812.3, NOW - 2 * 3600))
    hist.record(_result("steady", 210.0, NOW))
    return hist


ENDPOINTS = [
    {"name": "slow", "type": "http", "url": "https://example.com",
     "latency_p95_threshold_ms": 400, "latency_p95_window_hours": 1},
    {"name": "steady", "type": "http", "url": "https://example.com",
     "latency_p95_threshold_ms": 400},
]


def _namespace(**kwargs):
    args = argparse.Namespace(latency_p95_default_window_hours=None,
                              latency_p95_window=None)
    for key, value in kwargs.items():
        setattr(args, key, value)
    return args


class ResolverTests(unittest.TestCase):
    def test_no_override_takes_the_default(self):
        self.assertEqual(
            endpoint_p95_window_hours({"name": "steady"}, 24), 24)

    def test_override_wins_over_the_default(self):
        self.assertEqual(
            endpoint_p95_window_hours(
                {"name": "slow", "latency_p95_window_hours": 1}, 24),
            1)

    def test_fractional_override(self):
        self.assertEqual(
            endpoint_p95_window_hours(
                {"name": "slow", "latency_p95_window_hours": 0.5}, 24),
            0.5)

    def test_shared_dict_default_resolves(self):
        # The {"hours": ...} dict the checker loop keeps in sync
        # across SIGHUP reloads resolves like a plain number.
        self.assertEqual(
            endpoint_p95_window_hours({"name": "steady"},
                                      {"hours": 6}),
            6)
        self.assertEqual(
            endpoint_p95_window_hours(
                {"name": "slow", "latency_p95_window_hours": 1},
                {"hours": 6}),
            1)


class ValidationTests(unittest.TestCase):
    def test_bad_override_values_are_rejected(self):
        for bad in (0, -1, "1", True, float("nan"), float("inf")):
            with self.subTest(value=bad), self.assertRaises(ValueError):
                validate_latency_p95_window_overrides(
                    [{"name": "slow", "latency_p95_window_hours": bad}])

    def test_good_override_values_pass(self):
        validate_latency_p95_window_overrides(
            [{"name": "slow", "latency_p95_window_hours": 1},
             {"name": "steady", "latency_p95_window_hours": 0.5}])

    def test_bad_override_is_rejected_at_load(self):
        with tempfile.TemporaryDirectory() as d:
            cfg_path = os.path.join(d, "config.json")
            with open(cfg_path, "w", encoding="utf-8") as fh:
                json.dump({
                    "endpoints": [
                        {"name": "slow", "type": "http",
                         "url": "https://example.com",
                         "latency_p95_window_hours": 0},
                    ],
                }, fh)
            with self.assertRaises(ValueError):
                load_config(cfg_path)


class FlagTests(unittest.TestCase):
    def test_parse_valid_spec(self):
        self.assertEqual(parse_latency_p95_window("slow=1"),
                         ("slow", 1.0))
        self.assertEqual(parse_latency_p95_window("slow=0.5"),
                         ("slow", 0.5))

    def test_parse_rejects_bad_specs(self):
        for bad in ("slow", "slow=", "=1", "slow=0", "slow=-1",
                    "slow=abc", "slow=inf", "slow=nan"):
            with self.subTest(spec=bad), self.assertRaises(ValueError):
                parse_latency_p95_window(bad)

    def test_flag_sets_the_override(self):
        cfg = {"endpoints": [{"name": "slow", "type": "http",
                              "url": "https://example.com"}]}
        apply_latency_p95_window_overrides(
            cfg, _namespace(latency_p95_window=["slow=1"]))
        self.assertEqual(
            cfg["endpoints"][0]["latency_p95_window_hours"], 1.0)

    def test_flag_wins_over_the_config(self):
        cfg = {"endpoints": [{"name": "slow", "type": "http",
                              "url": "https://example.com",
                              "latency_p95_window_hours": 6}]}
        apply_latency_p95_window_overrides(
            cfg, _namespace(latency_p95_window=["slow=1"]))
        self.assertEqual(
            cfg["endpoints"][0]["latency_p95_window_hours"], 1.0)

    def test_flag_naming_an_unknown_endpoint_is_rejected(self):
        cfg = {"endpoints": [{"name": "slow", "type": "http",
                              "url": "https://example.com"}]}
        with self.assertRaises(ValueError):
            apply_latency_p95_window_overrides(
                cfg, _namespace(latency_p95_window=["ghost=1"]))


class SnapshotTests(unittest.TestCase):
    def test_each_endpoint_is_judged_over_its_own_window(self):
        snap = latency_p95_snapshot(_history(), ENDPOINTS, now=NOW)
        by_name = {row["name"]: row for row in snap["endpoints"]}
        self.assertEqual(by_name["slow"]["p95_ms"], 210.0)
        self.assertEqual(by_name["slow"]["window_hours"], 1)
        self.assertFalse(by_name["slow"]["alert"])
        self.assertEqual(by_name["steady"]["p95_ms"], 812.3)
        self.assertEqual(by_name["steady"]["window_hours"], 24)
        self.assertTrue(by_name["steady"]["alert"])
        self.assertEqual(snap["window_hours"], 24)

    def test_uniform_window_overrides_the_per_endpoint_windows(self):
        snap = latency_p95_snapshot(_history(), ENDPOINTS, now=NOW,
                                    window_hours=24,
                                    uniform_window_hours=24)
        by_name = {row["name"]: row for row in snap["endpoints"]}
        self.assertEqual(by_name["slow"]["p95_ms"], 812.3)
        self.assertEqual(by_name["slow"]["window_hours"], 24)
        self.assertTrue(by_name["slow"]["alert"])

    def test_payload_carries_each_rows_window(self):
        payload = latency_p95_report_payload(
            latency_p95_snapshot(_history(), ENDPOINTS, now=NOW))
        by_name = {row["name"]: row
                   for row in payload["endpoints"]}
        self.assertEqual(by_name["slow"]["window_hours"], 1)
        self.assertEqual(by_name["steady"]["window_hours"], 24)

    def test_text_report_names_the_override_on_its_row(self):
        text = render_latency_p95_report(
            latency_p95_snapshot(_history(), ENDPOINTS, now=NOW))
        self.assertIn("Window: last 24 hours", text)
        self.assertIn(
            "slow: p95 210.0 / 400 ms (threshold 400 ms) "
            "(window 1h)", text)
        self.assertIn("steady: ALERT 812.3 > 400 ms "
                      "(threshold 400 ms)", text)

    def test_csv_export_carries_each_rows_window(self):
        csv_text = render_latency_p95_report_csv(
            latency_p95_snapshot(_history(), ENDPOINTS, now=NOW))
        lines = csv_text.strip().splitlines()
        # Rows sort alerting first: steady (alerting) is line 1,
        # slow (within) is line 2.
        self.assertIn(",steady,24,812.3,2,400,412.3,true,", lines[1])
        self.assertIn(",slow,1,210.0,1,400,", lines[2])


class SurfaceTests(unittest.TestCase):
    def test_dashboard_uses_each_endpoints_window(self):
        page = render_dashboard(_history(), ENDPOINTS, now=NOW)
        self.assertIn("p95 210.0 / 400 ms", page)
        self.assertIn("ALERT 812.3 &gt; 400 ms", page)

    def test_status_snapshot_names_each_endpoints_window(self):
        snap = status_snapshot(_history(), ENDPOINTS, now=NOW)
        by_name = {row["name"]: row for row in snap["endpoints"]}
        self.assertEqual(by_name["slow"]["latency_p95_window_hours"], 1)
        self.assertFalse(by_name["slow"]["latency_p95_alert"])
        self.assertEqual(by_name["slow"]["latency_percentiles"]["p95"],
                         210.0)
        self.assertEqual(
            by_name["steady"]["latency_p95_window_hours"], 24)
        self.assertTrue(by_name["steady"]["latency_p95_alert"])
        self.assertEqual(
            by_name["steady"]["latency_percentiles"]["p95"], 812.3)

    def test_metrics_summary_uses_each_endpoints_window(self):
        text = render_metrics(_history(), ENDPOINTS, now=NOW)
        self.assertIn('healthcheck_latency_ms_count{name="slow"} 1',
                      text)
        self.assertIn('healthcheck_latency_ms_sum{name="slow"} 210.0',
                      text)
        self.assertIn('healthcheck_latency_ms_count{name="steady"} 2',
                      text)
        self.assertIn(
            'healthcheck_latency_ms_sum{name="steady"} 1022.3', text)

    def test_status_page_uses_each_endpoints_window(self):
        page = render_status_page(_history(), ENDPOINTS, now=NOW)
        self.assertIn("p95 210.0 / 400 ms", page)
        self.assertIn("ALERT 812.3 &gt; 400 ms", page)


class AlerterTests(unittest.TestCase):
    def setUp(self):
        self._real_post = alerts.post_alert
        self.sent = []
        alerts.post_alert = lambda url, payload, timeout=5.0: (
            self.sent.append((url, payload)) or True)

    def tearDown(self):
        alerts.post_alert = self._real_post

    def test_override_keeps_a_breach_from_firing(self):
        alerter = LatencyP95Alerter("http://hooks.example/p95")
        sent = alerter.maybe_alert(_history(), ENDPOINTS, now=NOW)
        self.assertEqual([p["endpoint"] for p in sent], ["steady"])
        self.assertEqual(sent[0]["window_hours"], 24)

    def test_breach_payload_names_the_overridden_window(self):
        # Slow is over its threshold even in the last hour: the
        # alert fires, and the payload must name the 1-hour
        # window it was measured over.
        hist = History()
        hist.record(_result("slow", 812.3, NOW - 1800))
        hist.record(_result("slow", 810.0, NOW))
        alerter = LatencyP95Alerter("http://hooks.example/p95")
        sent = alerter.maybe_alert(hist, ENDPOINTS[:1], now=NOW)
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0]["p95_ms"], 812.3)
        self.assertEqual(sent[0]["window_hours"], 1)

    def test_make_alerter_keeps_the_default_window(self):
        cfg = {"webhook_url": "http://hooks.example/p95",
               "latency_p95_window_hours": 6,
               "endpoints": ENDPOINTS}
        alerter = make_latency_p95_alerter(cfg, _namespace())
        self.assertIsNotNone(alerter)
        self.assertEqual(alerter.window_hours, 6)


class DigestTests(unittest.TestCase):
    def test_email_names_the_overridden_window_on_its_row(self):
        snapshot = latency_p95_snapshot(_history(), ENDPOINTS, now=NOW)
        digest = build_digest([], [], 0.0, 60.0, latency_p95=snapshot)
        text = render_digest_email(digest, "monitor@example.com",
                                   ["ops@example.com"])
        self.assertIn("Latency p95 alerts (24h window, "
                      "2 endpoint(s)):", text)
        self.assertIn("slow: p95 210.0 / 400 ms (1h window)", text)
        self.assertIn("steady: ALERT 812.3 > 400 ms", text)


class HandlerTests(unittest.TestCase):
    def setUp(self):
        now = time.time()
        self.history = History()
        self.history.record(_result("slow", 812.3, now - 2 * 3600))
        self.history.record(_result("slow", 210.0, now))
        self.history.record(_result("steady", 812.3, now - 2 * 3600))
        self.history.record(_result("steady", 210.0, now))
        self.server = ThreadingHTTPServer(
            ("127.0.0.1", 0),
            make_handler(self.history, ENDPOINTS))
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever,
                         daemon=True).start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def _get(self, path):
        with urllib.request.urlopen(
                f"http://127.0.0.1:{self.port}{path}") as resp:
            return (resp.status, resp.read().decode("utf-8"))

    def test_latency_p95_endpoint_uses_each_endpoints_window(self):
        status, body = self._get("/api/latency-p95")
        self.assertEqual(status, 200)
        payload = json.loads(body)
        by_name = {row["name"]: row
                   for row in payload["endpoints"]}
        self.assertEqual(by_name["slow"]["p95_ms"], 210.0)
        self.assertEqual(by_name["slow"]["window_hours"], 1)
        self.assertFalse(by_name["slow"]["alert"])
        self.assertTrue(by_name["steady"]["alert"])

    def test_query_window_overrides_the_per_endpoint_windows(self):
        status, body = self._get("/api/latency-p95?window_hours=24")
        self.assertEqual(status, 200)
        payload = json.loads(body)
        by_name = {row["name"]: row
                   for row in payload["endpoints"]}
        self.assertEqual(payload["window_hours"], 24)
        self.assertEqual(by_name["slow"]["window_hours"], 24)
        self.assertTrue(by_name["slow"]["alert"])

    def test_status_endpoint_names_each_endpoints_window(self):
        status, body = self._get("/api/status")
        self.assertEqual(status, 200)
        payload = json.loads(body)
        by_name = {row["name"]: row
                   for row in payload["endpoints"]}
        self.assertEqual(by_name["slow"]["latency_p95_window_hours"], 1)
        self.assertFalse(by_name["slow"]["latency_p95_alert"])
        self.assertEqual(
            by_name["steady"]["latency_p95_window_hours"], 24)
        self.assertTrue(by_name["steady"]["latency_p95_alert"])


class ReportCliTests(unittest.TestCase):
    def _setup(self, d, override=None, default=None):
        cfg_path = os.path.join(d, "config.json")
        hist_path = os.path.join(d, "history.json")
        slow = {"name": "slow", "type": "http",
                "url": "https://example.com",
                "latency_p95_threshold_ms": 400}
        if override is not None:
            slow["latency_p95_window_hours"] = override
        cfg = {"history_file": hist_path, "endpoints": [slow]}
        if default is not None:
            cfg["latency_p95_window_hours"] = default
        with open(cfg_path, "w", encoding="utf-8") as fh:
            json.dump(cfg, fh)
        hist = History()
        now = time.time()
        hist.record(_result("slow", 812.3, now - 2 * 3600))
        hist.record(_result("slow", 210.0, now))
        save_history(hist, hist_path)
        return cfg_path

    def test_report_applies_the_config_override(self):
        with tempfile.TemporaryDirectory() as d:
            cfg_path = self._setup(d, override=1)
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(
                    main(["--config", cfg_path,
                          "--latency-p95-report"]),
                    0)
            text = out.getvalue()
            self.assertIn("Window: last 24 hours", text)
            self.assertIn(
                "slow: p95 210.0 / 400 ms (threshold 400 ms) "
                "(window 1h)", text)

    def test_report_flag_window_wins_over_the_override(self):
        with tempfile.TemporaryDirectory() as d:
            cfg_path = self._setup(d, override=1)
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
            self.assertNotIn("(window", text)

    def test_latency_p95_window_flag_sets_the_override(self):
        with tempfile.TemporaryDirectory() as d:
            cfg_path = self._setup(d)
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(
                    main(["--config", cfg_path,
                          "--latency-p95-report",
                          "--latency-p95-window", "slow=1"]),
                    0)
            text = out.getvalue()
            self.assertIn(
                "slow: p95 210.0 / 400 ms (threshold 400 ms) "
                "(window 1h)", text)

    def test_bad_override_flag_exits_2(self):
        with tempfile.TemporaryDirectory() as d:
            cfg_path = self._setup(d)
            with self.assertRaises(SystemExit) as ctx:
                main(["--config", cfg_path,
                      "--latency-p95-report",
                      "--latency-p95-window", "slow=0"])
            self.assertEqual(ctx.exception.code, 2)


class ReloadTests(unittest.TestCase):
    def test_loop_picks_up_a_changed_override(self):
        # The override rides on the reloaded endpoint dicts, so a
        # SIGHUP reload that adds one applies from the next round
        # with no restart.
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "config.json")
            with open(path, "w", encoding="utf-8") as fh:
                json.dump({"interval_seconds": 1,
                           "endpoints": [
                               {"name": "a", "type": "tcp",
                                "host": "127.0.0.1", "port": 1,
                                "timeout": 1}]}, fh)
            cfg = load_config(path)
            with open(path, "w", encoding="utf-8") as fh:
                json.dump({"interval_seconds": 1,
                           "endpoints": [
                               {"name": "a", "type": "tcp",
                                "host": "127.0.0.1", "port": 1,
                                "timeout": 1,
                                "latency_p95_window_hours": 1}]}, fh)
            history = History()
            stop = threading.Event()
            event = threading.Event()
            event.set()  # reload before the first round
            args = types.SimpleNamespace(history_file=None,
                                         webhook_url=None,
                                         flap_threshold=None)
            final = monitor_loop(cfg, history, None, args, stop,
                                 config_path=path,
                                 reload_requested=event,
                                 max_rounds=1)
            self.assertEqual(
                final["endpoints"][0]["latency_p95_window_hours"], 1)


if __name__ == "__main__":
    unittest.main()
