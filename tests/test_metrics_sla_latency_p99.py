"""Tests for the healthcheck_sla_latency_p99_ms gauge.

The SLA gauges carry this calendar month's uptime, checks,
failures, incidents, downtime, and median and p95 latency,
but no series carried its p99 check latency — that was
only in the `sla_report` row, so a scrape could not graph
month-to-date extreme tail latency on the calendar month
the SLA is judged on (the rolling-window latency series
judge different windows).
"""

import time
import unittest

from healthcheck.checker import CheckResult
from healthcheck.server import render_metrics
from healthcheck.sla import sla_report
from healthcheck.store import History


def _at(year, month, day, hour, minute):
    return time.mktime((year, month, day, hour, minute, 0, 0, 0, -1))


def _result(name, ok, at, latency_ms, **kwargs):
    return CheckResult(name=name, ok=ok, latency_ms=latency_ms,
                       checked_at=at, **kwargs)


class SlaLatencyP99GaugeTests(unittest.TestCase):
    def _history(self, year, month):
        # maxlen above the default 100 so api's 100 readings
        # this month (plus the out-of-month and excluded
        # rounds) are not trimmed before the p99 is taken.
        hist = History(maxlen=1000)
        # api: counted latencies 10..980 step 10 (98 checks)
        # plus two unconfirmed failures at 990 and 1000,
        # which ran and so count toward latency
        # (monthly_detail excludes only skipped and
        # maintenance rounds there); skipped 5000 and
        # maintenance 9000 do not. Sorted 10..1000 step 10
        # (n=100), nearest-rank p99 is rank ceil(0.99*100)=99,
        # i.e. 990 — not the 1000 max, not the 950 p95, and
        # not the 980 it would be if the unconfirmed
        # failures were dropped. Last month's 9999 and next
        # month's 1 are outside the calendar month.
        hist.record(_result("api", True,
                            _at(year, month - 1, 28, 12, 0), 9999.0))
        for i in range(98):
            hist.record(_result(
                "api", True,
                _at(year, month, 5 + i // 24, i % 24, 0),
                10.0 * (i + 1)))
        hist.record(_result("api", False, _at(year, month, 10, 12, 0),
                            990.0, unconfirmed=True))
        hist.record(_result("api", False, _at(year, month, 10, 12, 1),
                            1000.0, unconfirmed=True))
        hist.record(_result("api", True, _at(year, month, 10, 12, 2),
                            5000.0, skipped=True))
        hist.record(_result("api", False, _at(year, month, 10, 12, 3),
                            9000.0, maintenance=True))
        hist.record(_result("api", True,
                            _at(year, month + 1, 1, 12, 0), 1.0))
        # plain: latencies 5/15/25, p99 25, but no target
        # opted into SLA reporting.
        for minute, latency in enumerate((5.0, 15.0, 25.0)):
            hist.record(_result("plain", True,
                                _at(year, month, 5, 12, minute),
                                latency))
        # down: only failed checks ran; they still have a
        # latency reading. Sorted [80, 90, 100], p99 100.
        for minute, latency in enumerate((80.0, 90.0, 100.0)):
            hist.record(_result("down", False,
                                _at(year, month, 5, 12, minute),
                                latency))
        # idle: entries this month, but none ran — skipped
        # and maintenance rounds carry no latency reading.
        hist.record(_result("idle", True, _at(year, month, 5, 12, 0),
                            10.0, skipped=True))
        hist.record(_result("idle", False,
                            _at(year, month, 5, 12, 1),
                            20.0, maintenance=True))
        return hist

    def test_gauge_reports_p99_latency_this_month(self):
        hist = self._history(2026, 11)
        endpoints = [{"name": "api", "sla_target": 99.9}]
        metrics = render_metrics(hist, endpoints,
                                 now=_at(2026, 11, 15, 12, 0))
        self.assertIn("# HELP healthcheck_sla_latency_p99_ms",
                      metrics)
        self.assertIn(
            "# TYPE healthcheck_sla_latency_p99_ms gauge", metrics)
        self.assertIn(
            'healthcheck_sla_latency_p99_ms{name="api"} 990.0',
            metrics)

    def test_present_with_no_target_and_absent_with_no_reading(self):
        # Present target or not whenever a check ran this
        # month; omitted — not 0 — when none did, since no
        # reading is not a 0ms p99.
        hist = self._history(2026, 11)
        endpoints = [
            {"name": "plain"},
            {"name": "down", "sla_target": 99.9},
            {"name": "quiet", "sla_target": 99.9},
            {"name": "idle", "sla_target": 99.9},
        ]
        metrics = render_metrics(hist, endpoints,
                                 now=_at(2026, 11, 15, 12, 0))
        self.assertIn(
            'healthcheck_sla_latency_p99_ms{name="plain"} 25.0',
            metrics)
        self.assertIn(
            'healthcheck_sla_latency_p99_ms{name="down"} 100.0',
            metrics)
        self.assertNotIn(
            'healthcheck_sla_latency_p99_ms{name="quiet"}', metrics)
        self.assertNotIn(
            'healthcheck_sla_latency_p99_ms{name="idle"}', metrics)
        # HELP/TYPE are still declared with no samples.
        self.assertIn(
            "# TYPE healthcheck_sla_latency_p99_ms gauge", metrics)
        # Next month api's only reading is the 1ms check
        # recorded there; November's p99 does not carry.
        metrics = render_metrics(
            hist, [{"name": "api", "sla_target": 99.9}],
            now=_at(2026, 12, 15, 12, 0))
        self.assertIn(
            'healthcheck_sla_latency_p99_ms{name="api"} 1.0',
            metrics)

    def test_agrees_with_sla_report(self):
        hist = self._history(2026, 11)
        endpoints = [
            {"name": "api", "sla_target": 99.9},
            {"name": "plain"},
            {"name": "down", "sla_target": 99.9},
            {"name": "quiet", "sla_target": 99.9},
            {"name": "idle", "sla_target": 99.9},
        ]
        rows = {row["name"]: row
                for row in sla_report(hist, endpoints, 2026, 11)}
        self.assertEqual(rows["api"]["latency"]["p99"], 990.0)
        self.assertEqual(rows["plain"]["latency"]["p99"], 25.0)
        self.assertEqual(rows["down"]["latency"]["p99"], 100.0)
        self.assertIsNone(rows["quiet"]["latency"])
        self.assertIsNone(rows["idle"]["latency"])
        metrics = render_metrics(hist, endpoints,
                                 now=_at(2026, 11, 15, 12, 0))
        for name in ("api", "plain", "down"):
            self.assertIn(
                f'healthcheck_sla_latency_p99_ms'
                f'{{name="{name}"}} '
                f'{rows[name]["latency"]["p99"]}', metrics)


if __name__ == "__main__":
    unittest.main()
