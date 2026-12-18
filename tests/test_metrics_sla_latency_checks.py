"""Tests for the healthcheck_sla_latency_checks gauge.

The SLA latency gauges carry this calendar month's p50, p95,
and p99 check latency, but no series carried how many
latency readings those percentiles are based on — that was
not in the `sla_report` row at all, so a scrape could not
tell a p99 backed by 10,000 checks from one that is just
the slowest of three, nor require a minimum sample size
before trusting the month's percentiles.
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


class SlaLatencyChecksGaugeTests(unittest.TestCase):
    def _history(self, year, month):
        # maxlen above the default 100 so api's 100 readings
        # this month (plus the out-of-month and excluded
        # rounds) are not trimmed before they are counted.
        hist = History(maxlen=1000)
        # api: 98 counted checks plus two unconfirmed
        # failures, which ran and so count toward latency
        # (monthly_detail excludes only skipped and
        # maintenance rounds there) — 100 latency readings,
        # but only 98 counted checks. Skipped and
        # maintenance rounds ran no check and are in
        # neither count. Last month's and next month's
        # checks are outside the calendar month.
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
        # plain: 3 readings, but no target opted into SLA
        # reporting.
        for minute, latency in enumerate((5.0, 15.0, 25.0)):
            hist.record(_result("plain", True,
                                _at(year, month, 5, 12, minute),
                                latency))
        # down: only failed checks ran; they still have a
        # latency reading — 3 readings.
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

    def test_gauge_reports_latency_readings_this_month(self):
        hist = self._history(2026, 11)
        endpoints = [{"name": "api", "sla_target": 99.9}]
        metrics = render_metrics(hist, endpoints,
                                 now=_at(2026, 11, 15, 12, 0))
        self.assertIn("# HELP healthcheck_sla_latency_checks",
                      metrics)
        self.assertIn(
            "# TYPE healthcheck_sla_latency_checks gauge", metrics)
        # Every check that ran: the 98 counted checks plus
        # the two unconfirmed failures — not the 98 in
        # healthcheck_sla_checks, and not the skipped or
        # maintenance rounds.
        self.assertIn(
            'healthcheck_sla_latency_checks{name="api"} 100',
            metrics)
        self.assertIn('healthcheck_sla_checks{name="api"} 98',
                      metrics)

    def test_present_with_no_target_and_zero_with_no_reading(self):
        # Present target or not; unlike the percentiles, a
        # count of 0 is itself the reading — no check ran
        # this month.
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
            'healthcheck_sla_latency_checks{name="plain"} 3',
            metrics)
        self.assertIn(
            'healthcheck_sla_latency_checks{name="down"} 3',
            metrics)
        self.assertIn(
            'healthcheck_sla_latency_checks{name="quiet"} 0',
            metrics)
        self.assertIn(
            'healthcheck_sla_latency_checks{name="idle"} 0',
            metrics)
        # Next month api's only reading is the one check
        # recorded there; November's 100 do not carry.
        metrics = render_metrics(
            hist, [{"name": "api", "sla_target": 99.9}],
            now=_at(2026, 12, 15, 12, 0))
        self.assertIn(
            'healthcheck_sla_latency_checks{name="api"} 1',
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
        self.assertEqual(rows["api"]["latency"]["checks"], 100)
        self.assertEqual(rows["plain"]["latency"]["checks"], 3)
        self.assertEqual(rows["down"]["latency"]["checks"], 3)
        self.assertIsNone(rows["quiet"]["latency"])
        self.assertIsNone(rows["idle"]["latency"])
        metrics = render_metrics(hist, endpoints,
                                 now=_at(2026, 11, 15, 12, 0))
        for name in ("api", "plain", "down"):
            self.assertIn(
                f'healthcheck_sla_latency_checks'
                f'{{name="{name}"}} '
                f'{rows[name]["latency"]["checks"]}', metrics)
        for name in ("quiet", "idle"):
            self.assertIn(
                f'healthcheck_sla_latency_checks'
                f'{{name="{name}"}} 0', metrics)


if __name__ == "__main__":
    unittest.main()
