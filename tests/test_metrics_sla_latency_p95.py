"""Tests for the healthcheck_sla_latency_p95_ms gauge.

The SLA gauges carry this calendar month's uptime, checks,
failures, incidents, downtime, and median latency, but no
series carried its p95 check latency — that was only in
the `sla_report` row, so a scrape could not graph
month-to-date tail latency on the calendar month the SLA
is judged on (the rolling-window latency series judge
different windows).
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


class SlaLatencyP95GaugeTests(unittest.TestCase):
    def _history(self, year, month):
        hist = History()
        # api: counted latencies 10..180 step 10 (18 checks)
        # plus two unconfirmed failures at 190 and 200,
        # which ran and so count toward latency
        # (monthly_detail excludes only skipped and
        # maintenance rounds there); skipped 1000 and
        # maintenance 2000 do not. Sorted 10..200 step 10
        # (n=20), nearest-rank p95 is rank ceil(0.95*20)=19,
        # i.e. 190 — not the 200 max, and not the 180 it
        # would be if the unconfirmed failures were dropped.
        # Last month's 999 and next month's 1 are outside
        # the calendar month.
        hist.record(_result("api", True,
                            _at(year, month - 1, 28, 12, 0), 999.0))
        for i in range(18):
            hist.record(_result("api", True,
                                _at(year, month, 5, 12, i),
                                10.0 * (i + 1)))
        hist.record(_result("api", False, _at(year, month, 5, 12, 18),
                            190.0, unconfirmed=True))
        hist.record(_result("api", False, _at(year, month, 5, 12, 19),
                            200.0, unconfirmed=True))
        hist.record(_result("api", True, _at(year, month, 5, 12, 20),
                            1000.0, skipped=True))
        hist.record(_result("api", False, _at(year, month, 5, 12, 21),
                            2000.0, maintenance=True))
        hist.record(_result("api", True,
                            _at(year, month + 1, 1, 12, 0), 1.0))
        # plain: latencies 5/15/25, p95 25, but no target
        # opted into SLA reporting.
        for minute, latency in enumerate((5.0, 15.0, 25.0)):
            hist.record(_result("plain", True,
                                _at(year, month, 5, 12, minute),
                                latency))
        # down: only failed checks ran; they still have a
        # latency reading. Sorted [80, 90, 100], p95 100.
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

    def test_gauge_reports_p95_latency_this_month(self):
        hist = self._history(2026, 11)
        endpoints = [{"name": "api", "sla_target": 99.9}]
        metrics = render_metrics(hist, endpoints,
                                 now=_at(2026, 11, 15, 12, 0))
        self.assertIn("# HELP healthcheck_sla_latency_p95_ms",
                      metrics)
        self.assertIn(
            "# TYPE healthcheck_sla_latency_p95_ms gauge", metrics)
        self.assertIn(
            'healthcheck_sla_latency_p95_ms{name="api"} 190.0',
            metrics)

    def test_present_with_no_target_and_absent_with_no_reading(self):
        # Present target or not whenever a check ran this
        # month; omitted — not 0 — when none did, since no
        # reading is not a 0ms p95.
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
            'healthcheck_sla_latency_p95_ms{name="plain"} 25.0',
            metrics)
        self.assertIn(
            'healthcheck_sla_latency_p95_ms{name="down"} 100.0',
            metrics)
        self.assertNotIn(
            'healthcheck_sla_latency_p95_ms{name="quiet"}', metrics)
        self.assertNotIn(
            'healthcheck_sla_latency_p95_ms{name="idle"}', metrics)
        # HELP/TYPE are still declared with no samples.
        self.assertIn(
            "# TYPE healthcheck_sla_latency_p95_ms gauge", metrics)
        # Next month api's only reading is the 1ms check
        # recorded there; November's p95 does not carry.
        metrics = render_metrics(
            hist, [{"name": "api", "sla_target": 99.9}],
            now=_at(2026, 12, 15, 12, 0))
        self.assertIn(
            'healthcheck_sla_latency_p95_ms{name="api"} 1.0',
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
        self.assertEqual(rows["api"]["latency"]["p95"], 190.0)
        self.assertEqual(rows["plain"]["latency"]["p95"], 25.0)
        self.assertEqual(rows["down"]["latency"]["p95"], 100.0)
        self.assertIsNone(rows["quiet"]["latency"])
        self.assertIsNone(rows["idle"]["latency"])
        metrics = render_metrics(hist, endpoints,
                                 now=_at(2026, 11, 15, 12, 0))
        for name in ("api", "plain", "down"):
            self.assertIn(
                f'healthcheck_sla_latency_p95_ms'
                f'{{name="{name}"}} '
                f'{rows[name]["latency"]["p95"]}', metrics)


if __name__ == "__main__":
    unittest.main()
