"""Tests for `latency_p95_checks` / `latency_p99_checks` in
GET /api/status.

0.165.0 carried `latency_percentiles_checks` beside the
percentiles, but the p95/p99 alert booleans beside them still
came with no sample size, so a script could not weight an alert
from three checks against one from three thousand. Each
endpoint now also carries `latency_p95_checks` and
`latency_p99_checks`: each alert state's own `checks`, over the
same per-endpoint window, 0 when none ran, threshold or not.
"""

import json
import threading
import time
import unittest
import urllib.request
from http.server import ThreadingHTTPServer

from healthcheck.checker import CheckResult
from healthcheck.server import (endpoint_latency_p95_alert,
                                endpoint_latency_p99_alert,
                                make_handler, status_snapshot)
from healthcheck.store import History

NOW = 1_700_000_000.0


def _result(name, latency, at, ok=True, **kwargs):
    return CheckResult(name=name, ok=ok, latency_ms=latency,
                       checked_at=at, **kwargs)


def _history():
    hist = History()
    # Outside the 24-hour window: must not count.
    hist.record(_result("api", 999.0, NOW - 25 * 3600))
    for i, latency in enumerate((10.0, 20.0, 30.0)):
        hist.record(_result("api", latency, NOW - 60 + i))
    # A failed check still ran: its latency counts.
    hist.record(_result("api", 40.0, NOW, ok=False))
    # Skips and maintenance never ran: no latency, no count.
    hist.record(_result("api", 888.0, NOW, ok=False, skipped=True,
                        depends_on="db"))
    hist.record(_result("api", 777.0, NOW, ok=False, maintenance=True))
    hist.record(_result("one", 100.0, NOW))
    return hist


ENDPOINTS = [
    {"name": "api", "latency_p95_threshold_ms": 35,
     "latency_p99_threshold_ms": 35},
    {"name": "one"},
    {"name": "ghost", "latency_p95_threshold_ms": 35,
     "latency_p99_threshold_ms": 35},
]


def _by_name(snap):
    return {ep["name"]: ep for ep in snap["endpoints"]}


class StatusLatencyAlertChecksTests(unittest.TestCase):
    def test_snapshot_carries_both_sample_sizes(self):
        by_name = _by_name(status_snapshot(_history(), ENDPOINTS,
                                           now=NOW))
        # Alerting endpoint: both counts beside the booleans.
        self.assertTrue(by_name["api"]["latency_p95_alert"])
        self.assertTrue(by_name["api"]["latency_p99_alert"])
        self.assertEqual(by_name["api"]["latency_p95_checks"], 4)
        self.assertEqual(by_name["api"]["latency_p99_checks"], 4)
        # No threshold: the counts are still present.
        self.assertFalse(by_name["one"]["latency_p95_alert"])
        self.assertFalse(by_name["one"]["latency_p99_alert"])
        self.assertEqual(by_name["one"]["latency_p95_checks"], 1)
        self.assertEqual(by_name["one"]["latency_p99_checks"], 1)
        # No data: alert false, count 0 — itself the reading.
        self.assertFalse(by_name["ghost"]["latency_p95_alert"])
        self.assertFalse(by_name["ghost"]["latency_p99_alert"])
        self.assertEqual(by_name["ghost"]["latency_p95_checks"], 0)
        self.assertEqual(by_name["ghost"]["latency_p99_checks"], 0)

    def test_counts_agree_with_the_alert_states(self):
        # The fields are the alert states' own `checks`, the same
        # figures the dashboard columns and gauges carry — and,
        # over the same window, the percentiles count too.
        hist = _history()
        by_name = _by_name(status_snapshot(hist, ENDPOINTS, now=NOW))
        for ep in ENDPOINTS:
            p95 = endpoint_latency_p95_alert(hist, ep, now=NOW)
            p99 = endpoint_latency_p99_alert(hist, ep, now=NOW)
            row = by_name[ep["name"]]
            self.assertEqual(row["latency_p95_checks"],
                             p95["checks"], ep["name"])
            self.assertEqual(row["latency_p99_checks"],
                             p99["checks"], ep["name"])
            self.assertEqual(row["latency_p95_checks"],
                             row["latency_percentiles_checks"],
                             ep["name"])
            self.assertEqual(row["latency_p99_checks"],
                             row["latency_percentiles_checks"],
                             ep["name"])

    def test_counts_follow_the_window(self):
        # A per-endpoint window drops the older readings from
        # both counts, exactly as it drops them from the alerts.
        hist = History()
        hist.record(_result("api", 812.3, NOW - 2 * 3600))
        hist.record(_result("api", 210.0, NOW))
        endpoints = [{"name": "api", "latency_p95_window_hours": 1},
                     {"name": "api"}]
        snap = status_snapshot(hist, endpoints, now=NOW)
        self.assertEqual(
            snap["endpoints"][0]["latency_p95_checks"], 1)
        self.assertEqual(
            snap["endpoints"][0]["latency_p99_checks"], 1)
        self.assertEqual(
            snap["endpoints"][1]["latency_p95_checks"], 2)
        self.assertEqual(
            snap["endpoints"][1]["latency_p99_checks"], 2)

    def test_counts_served_over_http(self):
        now = time.time()
        hist = History()
        hist.record(_result("web", 10.0, now - 5))
        hist.record(_result("web", 20.0, now))
        endpoints = [{"name": "web",
                      "latency_p95_threshold_ms": 15,
                      "latency_p99_threshold_ms": 15}]
        server = ThreadingHTTPServer(
            ("127.0.0.1", 0), make_handler(hist, endpoints))
        port = server.server_address[1]
        threading.Thread(target=server.serve_forever,
                         daemon=True).start()
        try:
            with urllib.request.urlopen(
                    f"http://127.0.0.1:{port}/api/status") as resp:
                payload = json.loads(resp.read().decode("utf-8"))
        finally:
            server.shutdown()
            server.server_close()
        row = payload["endpoints"][0]
        self.assertTrue(row["latency_p95_alert"])
        self.assertTrue(row["latency_p99_alert"])
        self.assertEqual(row["latency_p95_checks"], 2)
        self.assertEqual(row["latency_p99_checks"], 2)


if __name__ == "__main__":
    unittest.main()
