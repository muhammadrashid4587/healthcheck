"""Tests for per-endpoint p99 latency alerts
(latency_p99_threshold_ms)."""

import json
import os
import tempfile
import threading
import time
import types
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import healthcheck.alerts as alerts
from healthcheck.alerts import (LatencyP99Alerter,
                                latency_p99_breach_payload)
from healthcheck.checker import CheckResult
from healthcheck.cli import (apply_latency_p99_threshold_overrides,
                             load_config, main, make_latency_p99_alerter,
                             monitor_loop, parse_latency_p99_threshold,
                             reload_config,
                             validate_latency_p99_thresholds)
from healthcheck.digest import build_digest, render_digest_body
from healthcheck.server import (endpoint_latency_p95_alert,
                                endpoint_latency_p99_alert,
                                endpoint_latency_p99_alert_text,
                                latency_p99_snapshot, render_dashboard,
                                render_metrics, status_snapshot)
from healthcheck.statuspage import render_status_page
from healthcheck.store import History

NOW = 1_700_000_000.0


def _result(name, latency, at):
    return CheckResult(name=name, ok=True, latency_ms=latency,
                       checked_at=at)


def _history(name, latencies):
    """History with one check per latency, all in the last hour."""
    hist = History()
    for i, latency in enumerate(latencies):
        hist.record(_result(name, latency, NOW - 3600 + i))
    return hist


def _slow_history():
    # 20 checks: 10 at 100 ms, 10 at 800 ms — nearest-rank p99
    # (rank 20 of 20) is 800 ms, same as the p95 here.
    return _history("api", [100.0] * 10 + [800.0] * 10)


def _tail_history():
    # 100 checks: 94 at 100 ms, 4 at 800 ms, 2 at 2000 ms —
    # nearest-rank p95 (rank 95 of 100) is 800 ms, p99 (rank 99)
    # is 2000 ms, so the tail breaches while the p95 stays quiet.
    return _history("api", [100.0] * 94 + [800.0] * 4 + [2000.0] * 2)


class EvaluationTests(unittest.TestCase):
    def test_p99_above_threshold_alerts(self):
        ep = {"name": "api", "latency_p99_threshold_ms": 500}
        state = endpoint_latency_p99_alert(_slow_history(), ep, now=NOW)
        self.assertTrue(state["alert"])
        self.assertEqual(state["p99_ms"], 800.0)
        self.assertEqual(state["threshold_ms"], 500)

    def test_p99_below_threshold_does_not_alert(self):
        ep = {"name": "api", "latency_p99_threshold_ms": 900}
        state = endpoint_latency_p99_alert(_slow_history(), ep, now=NOW)
        self.assertFalse(state["alert"])
        self.assertEqual(state["p99_ms"], 800.0)

    def test_p99_equal_to_threshold_does_not_alert(self):
        # The p99 must *cross* the threshold — exactly at it is
        # not a breach.
        ep = {"name": "api", "latency_p99_threshold_ms": 800}
        state = endpoint_latency_p99_alert(_slow_history(), ep, now=NOW)
        self.assertFalse(state["alert"])

    def test_no_threshold_never_alerts(self):
        ep = {"name": "api"}
        state = endpoint_latency_p99_alert(_slow_history(), ep, now=NOW)
        self.assertFalse(state["alert"])
        self.assertIsNone(state["threshold_ms"])
        self.assertEqual(state["p99_ms"], 800.0)

    def test_no_recorded_latencies_never_alerts(self):
        # No data is not a slowdown.
        ep = {"name": "api", "latency_p99_threshold_ms": 500}
        state = endpoint_latency_p99_alert(History(), ep, now=NOW)
        self.assertFalse(state["alert"])
        self.assertIsNone(state["p99_ms"])

    def test_old_latencies_outside_the_window_do_not_count(self):
        # A slow p99 a day ago is not today's slowdown: the
        # window is the last 24 hours, like the percentiles
        # column.
        hist = History()
        for i, latency in enumerate([100.0] * 10 + [800.0] * 10):
            hist.record(_result("api", latency, NOW - 25 * 3600 + i))
        hist.record(_result("api", 100.0, NOW - 60))
        ep = {"name": "api", "latency_p99_threshold_ms": 500}
        state = endpoint_latency_p99_alert(hist, ep, now=NOW)
        self.assertFalse(state["alert"])
        self.assertEqual(state["p99_ms"], 100.0)

    def test_p99_breaches_while_p95_stays_quiet(self):
        # The tail is what this threshold is for: with a p95
        # threshold of 900 and a p99 threshold of 1500, the p99
        # (2000 ms) alerts while the p95 (800 ms) does not.
        hist = _tail_history()
        ep = {"name": "api", "latency_p95_threshold_ms": 900,
              "latency_p99_threshold_ms": 1500}
        p95 = endpoint_latency_p95_alert(hist, ep, now=NOW)
        p99 = endpoint_latency_p99_alert(hist, ep, now=NOW)
        self.assertFalse(p95["alert"])
        self.assertEqual(p95["p95_ms"], 800.0)
        self.assertTrue(p99["alert"])
        self.assertEqual(p99["p99_ms"], 2000.0)

    def test_p95_breaches_while_p99_stays_quiet(self):
        # And the reverse: a p95 threshold of 500 fires while a
        # p99 threshold of 2500 stays quiet on the same history.
        hist = _tail_history()
        ep = {"name": "api", "latency_p95_threshold_ms": 500,
              "latency_p99_threshold_ms": 2500}
        p95 = endpoint_latency_p95_alert(hist, ep, now=NOW)
        p99 = endpoint_latency_p99_alert(hist, ep, now=NOW)
        self.assertTrue(p95["alert"])
        self.assertFalse(p99["alert"])
        self.assertEqual(p99["p99_ms"], 2000.0)

    def test_text_forms(self):
        slow = _slow_history()
        self.assertEqual(
            endpoint_latency_p99_alert_text(
                slow, {"name": "api", "latency_p99_threshold_ms": 500},
                now=NOW),
            "ALERT 800.0 > 500 ms")
        self.assertEqual(
            endpoint_latency_p99_alert_text(
                slow, {"name": "api", "latency_p99_threshold_ms": 900},
                now=NOW),
            "p99 800.0 / 900 ms")
        self.assertEqual(
            endpoint_latency_p99_alert_text(
                History(), {"name": "api",
                            "latency_p99_threshold_ms": 500}, now=NOW),
            "500 ms (no data)")
        self.assertEqual(
            endpoint_latency_p99_alert_text(slow, {"name": "api"},
                                            now=NOW),
            "-")


class ValidationTests(unittest.TestCase):
    def test_bad_thresholds_rejected(self):
        for bad in [True, "500", 0, -100, 0.0]:
            with self.assertRaises(ValueError, msg=repr(bad)):
                validate_latency_p99_thresholds(
                    [{"name": "api",
                      "latency_p99_threshold_ms": bad}])

    def test_good_thresholds_accepted(self):
        validate_latency_p99_thresholds(
            [{"name": "api", "latency_p99_threshold_ms": 500},
             {"name": "db", "latency_p99_threshold_ms": 12.5}])

    def test_bad_threshold_rejected_at_config_load(self):
        cfg = {"endpoints": [
            {"name": "api", "type": "http",
             "url": "https://example.com",
             "latency_p99_threshold_ms": "fast"}]}
        with tempfile.NamedTemporaryFile(
                "w", suffix=".json", delete=False) as fh:
            json.dump(cfg, fh)
            path = fh.name
        try:
            with self.assertRaises(ValueError):
                load_config(path)
        finally:
            os.unlink(path)


class FlagTests(unittest.TestCase):
    def test_parse_flag(self):
        self.assertEqual(parse_latency_p99_threshold("api=1500"),
                         ("api", 1500.0))
        self.assertEqual(parse_latency_p99_threshold("api=12.5"),
                         ("api", 12.5))

    def test_parse_flag_rejects_bad_specs(self):
        for bad in ["api", "api=", "=1500", "api=fast", "api=0",
                    "api=-5"]:
            with self.assertRaises(ValueError, msg=repr(bad)):
                parse_latency_p99_threshold(bad)

    def test_flag_sets_threshold_and_wins_over_config(self):
        cfg = {"endpoints": [
            {"name": "api", "latency_p99_threshold_ms": 1500}]}
        args = types.SimpleNamespace(
            latency_p99_threshold=["api=900"])
        apply_latency_p99_threshold_overrides(cfg, args)
        self.assertEqual(cfg["endpoints"][0]["latency_p99_threshold_ms"],
                         900.0)

    def test_flag_naming_unknown_endpoint_rejected(self):
        cfg = {"endpoints": [{"name": "api"}]}
        args = types.SimpleNamespace(
            latency_p99_threshold=["nope=1500"])
        with self.assertRaises(ValueError):
            apply_latency_p99_threshold_overrides(cfg, args)

    def test_reload_picks_up_threshold_change(self):
        cfg = {"endpoints": [
            {"name": "api", "type": "http",
             "url": "https://example.com",
             "latency_p99_threshold_ms": 1500}]}
        with tempfile.NamedTemporaryFile(
                "w", suffix=".json", delete=False) as fh:
            json.dump(cfg, fh)
            path = fh.name
        try:
            current = load_config(path)
            cfg["endpoints"][0]["latency_p99_threshold_ms"] = 900
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(cfg, fh)
            args = types.SimpleNamespace()
            reloaded = reload_config(path, args, current)
            self.assertIsNot(reloaded, current)
            self.assertEqual(
                reloaded["endpoints"][0]["latency_p99_threshold_ms"],
                900)
        finally:
            os.unlink(path)


class SurfaceTests(unittest.TestCase):
    def test_api_carries_threshold_and_alert(self):
        hist = _slow_history()
        endpoints = [
            {"name": "api", "latency_p99_threshold_ms": 500},
            {"name": "web"}]
        snap = status_snapshot(hist, endpoints, now=NOW)
        by_name = {row["name"]: row for row in snap["endpoints"]}
        self.assertTrue(by_name["api"]["latency_p99_alert"])
        self.assertEqual(by_name["api"]["latency_p99_threshold_ms"],
                         500)
        # An endpoint with no threshold never alerts, and the
        # field is still present.
        self.assertFalse(by_name["web"]["latency_p99_alert"])
        self.assertIsNone(by_name["web"]["latency_p99_threshold_ms"])

    def test_api_p99_and_p95_can_disagree_on_the_same_history(self):
        # The tail breach shows in the p99 fields while the p95
        # fields stay quiet — the two thresholds are independent.
        hist = _tail_history()
        endpoints = [{"name": "api",
                      "latency_p95_threshold_ms": 900,
                      "latency_p99_threshold_ms": 1500}]
        row = status_snapshot(hist, endpoints, now=NOW)["endpoints"][0]
        self.assertFalse(row["latency_p95_alert"])
        self.assertTrue(row["latency_p99_alert"])
        self.assertEqual(row["latency_p99_threshold_ms"], 1500)

    def test_dashboard_column_shows_alert_and_dash(self):
        hist = _tail_history()
        endpoints = [
            {"name": "api", "latency_p95_threshold_ms": 900,
             "latency_p99_threshold_ms": 1500},
            {"name": "web"}]
        html = render_dashboard(hist, endpoints, now=NOW)
        self.assertIn("Latency p99 alert", html)
        self.assertIn("ALERT 2000.0 &gt; 1500 ms", html)
        # The p95 column stays quiet on the same history.
        self.assertIn("p95 800.0 / 900 ms", html)
        # The API and the dashboard read the same helper, so the
        # alert in one is the alert in the other.
        snap = status_snapshot(hist, endpoints, now=NOW)
        self.assertTrue(snap["endpoints"][0]["latency_p99_alert"])
        self.assertFalse(snap["endpoints"][0]["latency_p95_alert"])

    def test_api_carries_alerted_at(self):
        hist = _slow_history()
        endpoints = [{"name": "api", "latency_p99_threshold_ms": 500}]
        records = {"api": {"p99_ms": 800.0, "threshold_ms": 500,
                           "alerted_at": NOW - 60}}
        snap = status_snapshot(hist, endpoints, now=NOW,
                               latency_p99_alerts=records)
        row = snap["endpoints"][0]
        self.assertTrue(row["latency_p99_alert"])
        self.assertEqual(row["latency_p99_alerted_at"], NOW - 60)
        # No record: the alert fires on the page, but no webhook
        # time is shown.
        snap = status_snapshot(hist, endpoints, now=NOW)
        self.assertIsNone(
            snap["endpoints"][0]["latency_p99_alerted_at"])

    def test_stale_record_does_not_count_when_recovered(self):
        # A record for a crossing the p99 has since recovered
        # from is not shown: the alert re-armed.
        hist = _history("api", [100.0] * 20)
        endpoints = [{"name": "api", "latency_p99_threshold_ms": 500}]
        records = {"api": {"p99_ms": 800.0, "threshold_ms": 500,
                           "alerted_at": NOW - 60}}
        snap = status_snapshot(hist, endpoints, now=NOW,
                               latency_p99_alerts=records)
        row = snap["endpoints"][0]
        self.assertFalse(row["latency_p99_alert"])
        self.assertIsNone(row["latency_p99_alerted_at"])

    def test_dashboard_shows_alert_time(self):
        hist = _slow_history()
        endpoints = [{"name": "api", "latency_p99_threshold_ms": 500}]
        records = {"api": {"p99_ms": 800.0, "threshold_ms": 500,
                           "alerted_at": NOW - 60}}
        html = render_dashboard(hist, endpoints, now=NOW,
                                latency_p99_alerts=records)
        when = time.strftime("%H:%M", time.localtime(NOW - 60))
        self.assertIn(f"ALERT 800.0 &gt; 500 ms alerted {when}", html)
        # Without a record the alert shows without a time.
        html = render_dashboard(hist, endpoints, now=NOW)
        self.assertIn("ALERT 800.0 &gt; 500 ms", html)
        self.assertNotIn("alerted", html)

    def test_status_page_column_shows_alert(self):
        hist = _tail_history()
        endpoints = [{"name": "api", "latency_p95_threshold_ms": 900,
                      "latency_p99_threshold_ms": 1500}]
        page = render_status_page(hist, endpoints, now=NOW)
        self.assertIn("<th>Latency p99 alert</th>", page)
        self.assertIn("<td>ALERT 2000.0 &gt; 1500 ms (100 checks)</td>", page)
        self.assertIn("<td>p95 800.0 / 900 ms (100 checks)</td>", page)

    def test_metrics_gauge(self):
        hist = _tail_history()
        endpoints = [
            {"name": "api", "latency_p95_threshold_ms": 900,
             "latency_p99_threshold_ms": 1500},
            {"name": "quiet", "latency_p95_threshold_ms": 900,
             "latency_p99_threshold_ms": 2500},
            {"name": "plain"}]
        # "quiet" has no recorded latencies, so it is omitted —
        # no data is not a breach — and "plain" has no threshold.
        metrics = render_metrics(hist, endpoints, now=NOW)
        self.assertIn("# HELP healthcheck_latency_p99_alert", metrics)
        self.assertIn("latency_p99_threshold_ms", metrics)
        self.assertIn('healthcheck_latency_p99_alert{name="api"} 1',
                      metrics)
        self.assertNotIn('healthcheck_latency_p99_alert{name="quiet"}',
                         metrics)
        self.assertNotIn('healthcheck_latency_p99_alert{name="plain"}',
                         metrics)

    def test_snapshot_rows_sorted_alerting_first(self):
        hist = _tail_history()
        for i in range(20):
            hist.record(_result("web", 100.0, NOW - 3600 + i))
        endpoints = [
            {"name": "web", "latency_p99_threshold_ms": 500},
            {"name": "api", "latency_p99_threshold_ms": 1500}]
        snap = latency_p99_snapshot(hist, endpoints, now=NOW)
        self.assertEqual(snap["endpoints"][0]["name"], "api")
        self.assertTrue(snap["endpoints"][0]["alert"])
        self.assertEqual(snap["endpoints"][0]["p99_ms"], 2000.0)
        self.assertEqual(snap["endpoints"][0]["text"],
                         "ALERT 2000.0 > 1500 ms")
        self.assertEqual(snap["endpoints"][1]["name"], "web")
        self.assertFalse(snap["endpoints"][1]["alert"])

    def test_digest_carries_p99_section(self):
        hist = _tail_history()
        endpoints = [{"name": "api",
                      "latency_p95_threshold_ms": 900,
                      "latency_p99_threshold_ms": 1500}]
        snap = latency_p99_snapshot(hist, endpoints, now=NOW)
        digest = build_digest([], [], NOW - 3600, NOW,
                              latency_p99=snap)
        section = digest["latency_p99"]
        self.assertEqual(section["summary"]["alerting"], 1)
        self.assertEqual(section["endpoints"][0]["p99_ms"], 2000.0)
        body = render_digest_body(digest)
        self.assertIn("Latency p99 alerts (24h window", body)
        self.assertIn("  - api: ALERT 2000.0 > 1500 ms", body)
        self.assertIn("  Summary: 1 alerting, 0 within threshold, "
                      "0 no data, 0 no threshold", body)


class _CaptureHandler(BaseHTTPRequestHandler):
    """Records POST bodies; status code comes from the server attribute."""
    received = []
    status = 200

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(length)
        type(self).received.append(
            (self.path, self.headers.get("Content-Type"), body))
        self.send_response(type(self).status)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *args):
        pass


def _run_server(status=200):
    _CaptureHandler.received = []
    _CaptureHandler.status = status
    server = ThreadingHTTPServer(("127.0.0.1", 0), _CaptureHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server


_ENDPOINTS = [{"name": "api", "latency_p99_threshold_ms": 1500}]


class PayloadTests(unittest.TestCase):
    def test_breach_payload(self):
        payload = latency_p99_breach_payload("api", 2000.0, 1500, NOW)
        self.assertEqual(payload, {
            "type": "latency_p99_breach",
            "endpoint": "api",
            "p99_ms": 2000.0,
            "threshold_ms": 1500,
            "window_hours": 24,
            "checked_at": NOW,
        })


class WebhookTests(unittest.TestCase):
    def setUp(self):
        self.history = _tail_history()
        self._real_post = alerts.post_alert
        self.sent = []
        alerts.post_alert = lambda url, payload, timeout=5.0: (
            self.sent.append((url, payload)) or True)

    def tearDown(self):
        alerts.post_alert = self._real_post

    def test_fires_once_on_crossing(self):
        alerter = LatencyP99Alerter("http://hooks.example/p99")
        sent = alerter.maybe_alert(self.history, _ENDPOINTS, now=NOW)
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0]["endpoint"], "api")
        self.assertEqual(sent[0]["type"], "latency_p99_breach")
        self.assertEqual(sent[0]["p99_ms"], 2000.0)
        self.assertEqual(sent[0]["threshold_ms"], 1500)
        self.assertEqual(sent[0]["window_hours"], 24)
        self.assertEqual(self.sent[0][0], "http://hooks.example/p99")

    def test_sustained_breach_fires_exactly_once(self):
        alerter = LatencyP99Alerter("http://hooks.example/p99")
        alerter.maybe_alert(self.history, _ENDPOINTS, now=NOW)
        # More slow checks: the breach is still going, but no
        # second page goes out.
        for i in range(5):
            self.history.record(_result("api", 2000.0, NOW + 60 + i))
        sent = alerter.maybe_alert(self.history, _ENDPOINTS, now=NOW + 300)
        self.assertEqual(sent, [])
        self.assertEqual(len(self.sent), 1)

    def test_rearms_after_recovery(self):
        alerter = LatencyP99Alerter("http://hooks.example/p99")
        alerter.maybe_alert(self.history, _ENDPOINTS, now=NOW)
        # Fast checks push the p99 back under the threshold: the
        # history holds 100 checks, so 100 fast ones evict the
        # slow ones entirely.
        for i in range(100):
            self.history.record(_result("api", 100.0, NOW + 60 + i))
        sent = alerter.maybe_alert(self.history, _ENDPOINTS, now=NOW + 300)
        self.assertEqual(sent, [])
        self.assertEqual(alerter.records, {})
        self.assertIsNone(alerter.alerted_for("api"))
        # Slow again: the next crossing fires a second time.
        for i in range(10):
            self.history.record(_result("api", 2000.0, NOW + 600 + i))
        sent = alerter.maybe_alert(self.history, _ENDPOINTS, now=NOW + 900)
        self.assertEqual(len(sent), 1)
        self.assertEqual(len(self.sent), 2)

    def test_no_threshold_sends_nothing(self):
        alerter = LatencyP99Alerter("http://hooks.example/p99")
        sent = alerter.maybe_alert(self.history, [{"name": "api"}],
                                   now=NOW)
        self.assertEqual(sent, [])
        self.assertEqual(self.sent, [])

    def test_no_data_sends_nothing(self):
        alerter = LatencyP99Alerter("http://hooks.example/p99")
        sent = alerter.maybe_alert(History(), _ENDPOINTS, now=NOW)
        self.assertEqual(sent, [])

    def test_per_endpoint_webhook_wins(self):
        alerter = LatencyP99Alerter(
            "http://hooks.example/global",
            routes={"api": "http://hooks.example/api"})
        alerter.maybe_alert(self.history, _ENDPOINTS, now=NOW)
        self.assertEqual(self.sent[0][0], "http://hooks.example/api")

    def test_no_webhook_anywhere_sends_nothing(self):
        alerter = LatencyP99Alerter(None)
        sent = alerter.maybe_alert(self.history, _ENDPOINTS, now=NOW)
        self.assertEqual(sent, [])
        self.assertEqual(self.sent, [])
        self.assertEqual(alerter.records, {})

    def test_breach_without_url_is_not_consumed(self):
        # An endpoint in breach with nowhere to send to is not
        # marked alerted: when a webhook appears, the crossing
        # still pages.
        alerter = LatencyP99Alerter(None)
        alerter.maybe_alert(self.history, _ENDPOINTS, now=NOW)
        self.assertEqual(alerter.records, {})
        wired = LatencyP99Alerter("http://hooks.example/p99")
        sent = wired.maybe_alert(self.history, _ENDPOINTS, now=NOW)
        self.assertEqual(len(sent), 1)

    def test_records_the_alert_and_survives_recreation(self):
        records = {}
        alerter = LatencyP99Alerter("http://hooks.example/p99",
                                   records=records)
        alerter.maybe_alert(self.history, _ENDPOINTS, now=NOW)
        self.assertEqual(records["api"]["p99_ms"], 2000.0)
        self.assertEqual(records["api"]["threshold_ms"], 1500)
        self.assertEqual(records["api"]["alerted_at"], NOW)
        self.assertEqual(alerter.alerted_for("api"), records["api"])
        # A fresh alerter sharing the records (a SIGHUP reload)
        # does not re-fire for the ongoing breach.
        fresh = LatencyP99Alerter("http://hooks.example/p99",
                                  records=records)
        self.assertEqual(
            fresh.maybe_alert(self.history, _ENDPOINTS, now=NOW), [])
        self.assertEqual(len(self.sent), 1)

    def test_failed_delivery_is_still_recorded_not_resent(self):
        alerts.post_alert = lambda url, payload, timeout=5.0: False
        alerter = LatencyP99Alerter("http://hooks.example/p99")
        sent = alerter.maybe_alert(self.history, _ENDPOINTS, now=NOW)
        self.assertEqual(len(sent), 1)
        self.assertEqual(
            alerter.maybe_alert(self.history, _ENDPOINTS, now=NOW), [])


class MakeLatencyP99AlerterTests(unittest.TestCase):
    def test_none_when_no_webhook_configured(self):
        cfg = {"endpoints": [{"name": "api", "type": "http",
                              "url": "http://example.com"}]}
        self.assertIsNone(make_latency_p99_alerter(cfg, None))

    def test_exists_when_an_endpoint_has_its_own_webhook(self):
        cfg = {"endpoints": [
            {"name": "api", "type": "http", "url": "http://example.com",
             "webhook": "http://hooks.example/api"}]}
        alerter = make_latency_p99_alerter(cfg, None)
        self.assertIsNotNone(alerter)
        self.assertIsNone(alerter.url)
        self.assertEqual(alerter.url_for("api"),
                         "http://hooks.example/api")


class MonitorLoopTests(unittest.TestCase):
    def test_loop_fires_one_webhook_per_crossing(self):
        # A TCP check against a closed localhost port: a fast,
        # deterministic result with no network access — the
        # pre-seeded tail history keeps the p99 above the
        # threshold, so the round fires once. The history is
        # seeded around the real clock, since the loop evaluates
        # the p99 over the last 24 hours from now.
        server = _run_server(status=200)
        try:
            url = f"http://127.0.0.1:{server.server_port}/hook"
            ref = time.time()
            history = History()
            for i, latency in enumerate(
                    [100.0] * 94 + [800.0] * 4 + [2000.0] * 2):
                history.record(_result("api", latency, ref - 3600 + i))
            cfg = {"interval_seconds": 1, "webhook_url": url,
                   "endpoints": [
                       {"name": "api", "type": "tcp",
                        "host": "127.0.0.1", "port": 1, "timeout": 1,
                        "latency_p95_threshold_ms": 900,
                        "latency_p99_threshold_ms": 1500}]}
            args = types.SimpleNamespace(history_file=None,
                                         webhook_url=None,
                                         flap_threshold=None)
            records = {}
            stop = threading.Event()
            monitor_loop(cfg, history, None, args, stop, max_rounds=1,
                         latency_p99_alerts=records)
            # Only the p99 breach pages: the p95 (800 ms) is
            # inside its 900 ms threshold.
            self.assertEqual(len(_CaptureHandler.received), 1)
            path, ctype, body = _CaptureHandler.received[0]
            self.assertEqual(path, "/hook")
            self.assertEqual(ctype, "application/json")
            payload = json.loads(body)
            self.assertEqual(payload["type"], "latency_p99_breach")
            self.assertEqual(payload["endpoint"], "api")
            self.assertEqual(payload["p99_ms"], 2000.0)
            self.assertIn("api", records)
            # A second round (a fresh alerter sharing the records,
            # like a SIGHUP reload) does not re-fire for the same
            # crossing.
            monitor_loop(cfg, history, None, args, stop, max_rounds=1,
                         latency_p99_alerts=records)
            self.assertEqual(len(_CaptureHandler.received), 1)
        finally:
            server.shutdown()
            server.server_close()


class LatencyP99AlertCliTests(unittest.TestCase):
    _CLI_ENDPOINTS = [
        {"name": "api", "type": "http", "url": "http://example.com",
         "latency_p95_threshold_ms": 900,
         "latency_p99_threshold_ms": 1500},
        {"name": "web", "type": "http", "url": "http://example.com",
         "latency_p95_threshold_ms": 500,
         "latency_p99_threshold_ms": 500},
        {"name": "quiet", "type": "tcp", "host": "127.0.0.1",
         "port": 5432},
    ]

    def _history(self, slow=True):
        # Seeded around the real clock: the one-shot evaluates
        # the p99 over the last 24 hours from now.
        ref = time.time()
        history = History()
        latencies = ([100.0] * 94 + [800.0] * 4 + [2000.0] * 2 if slow
                     else [100.0] * 100)
        for i, latency in enumerate(latencies):
            history.record(_result("api", latency, ref - 3600 + i))
        for i in range(100):
            history.record(_result("web", 100.0, ref - 3600 + i))
        return history

    def _write(self, d, history, webhook_url=None):
        hist_path = os.path.join(d, "history.json")
        history.save(hist_path)
        cfg = {"history_file": hist_path,
               "endpoints": self._CLI_ENDPOINTS}
        if webhook_url is not None:
            cfg["webhook_url"] = webhook_url
        cfg_path = os.path.join(d, "config.json")
        with open(cfg_path, "w", encoding="utf-8") as fh:
            json.dump(cfg, fh)
        return cfg_path

    def test_latency_p99_alert_posts_the_breach_and_exits_zero(self):
        server = _run_server(status=200)
        try:
            url = f"http://127.0.0.1:{server.server_port}/hook"
            with tempfile.TemporaryDirectory() as d:
                cfg_path = self._write(d, self._history(), url)
                code = main(["--config", cfg_path,
                             "--latency-p99-alert"])
            self.assertEqual(code, 0)
            self.assertEqual(len(_CaptureHandler.received), 1)
            path, content_type, body = _CaptureHandler.received[0]
            self.assertEqual(path, "/hook")
            self.assertEqual(content_type, "application/json")
            payload = json.loads(body)
            self.assertEqual(payload["type"], "latency_p99_breach")
            self.assertEqual(payload["endpoint"], "api")
            self.assertEqual(payload["p99_ms"], 2000.0)
            self.assertEqual(payload["threshold_ms"], 1500)
            self.assertEqual(payload["window_hours"], 24)
        finally:
            server.shutdown()
            server.server_close()

    def test_latency_p99_alert_with_no_breach_sends_nothing(self):
        server = _run_server(status=200)
        try:
            url = f"http://127.0.0.1:{server.server_port}/hook"
            with tempfile.TemporaryDirectory() as d:
                cfg_path = self._write(d, self._history(slow=False), url)
                self.assertEqual(
                    main(["--config", cfg_path, "--latency-p99-alert"]),
                    0)
            self.assertEqual(_CaptureHandler.received, [])
        finally:
            server.shutdown()
            server.server_close()

    def test_latency_p99_alert_with_no_webhook_sends_nothing(self):
        with tempfile.TemporaryDirectory() as d:
            cfg_path = self._write(d, self._history())
            self.assertEqual(
                main(["--config", cfg_path, "--latency-p99-alert"]), 0)


if __name__ == "__main__":
    unittest.main()
