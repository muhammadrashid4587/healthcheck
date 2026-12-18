"""Tests for the healthcheck_sla_failed_checks Prometheus gauge.

`healthcheck_sla_uptime_pct` and `healthcheck_sla_checks`
carry the current calendar month's uptime percentage and
its sample size, but no series carried how many of those
counted checks failed — that was only in the `sla_report`
row, so a scrape could only back-solve the failure count
from the rounded percentage, which loses the exact count
once the month is large.
"""

import time
import unittest

from healthcheck.checker import CheckResult
from healthcheck.server import render_metrics
from healthcheck.sla import sla_report
from healthcheck.store import History


def _at(year, month, day, hour, minute):
    return time.mktime((year, month, day, hour, minute, 0, 0, 0, -1))


def _result(name, ok, at, **kwargs):
    return CheckResult(name=name, ok=ok, latency_ms=10.0,
                       checked_at=at, **kwargs)


class SlaFailedChecksGaugeTests(unittest.TestCase):
    def _history(self, year, month):
        hist = History()
        # api: 10 counted checks (9 up, 1 down), plus failed
        # rounds that do not count toward the month.
        for minute in range(9):
            hist.record(_result("api", True,
                                _at(year, month, 5, 12, minute)))
        hist.record(_result("api", False, _at(year, month, 5, 12, 9)))
        hist.record(_result("api", False, _at(year, month, 5, 12, 10),
                            skipped=True))
        hist.record(_result("api", False, _at(year, month, 5, 12, 11),
                            unconfirmed=True))
        hist.record(_result("api", False, _at(year, month, 5, 12, 12),
                            maintenance=True))
        # plain: 2 counted checks (1 down), but no target
        # opted into SLA reporting.
        hist.record(_result("plain", True, _at(year, month, 5, 12, 0)))
        hist.record(_result("plain", False, _at(year, month, 5, 12, 1)))
        # green: counted checks, none failed.
        hist.record(_result("green", True, _at(year, month, 5, 12, 0)))
        hist.record(_result("green", True, _at(year, month, 5, 12, 1)))
        return hist

    def test_gauge_reports_failed_counted_checks_this_month(self):
        hist = self._history(2026, 11)
        endpoints = [{"name": "api", "sla_target": 99.9}]
        metrics = render_metrics(hist, endpoints,
                                 now=_at(2026, 11, 15, 12, 0))
        self.assertIn("# HELP healthcheck_sla_failed_checks",
                      metrics)
        self.assertIn("# TYPE healthcheck_sla_failed_checks gauge",
                      metrics)
        # Counted failures only: the skipped, unconfirmed, and
        # maintenance rounds are not in the 1.
        self.assertIn('healthcheck_sla_failed_checks{name="api"} 1',
                      metrics)

    def test_present_with_no_target_and_zero_with_no_failures(self):
        # A count of 0 is itself the reading — with no data,
        # with all checks passing, and whether or not a
        # target is configured.
        hist = self._history(2026, 11)
        endpoints = [
            {"name": "plain"},
            {"name": "green", "sla_target": 99.9},
            {"name": "quiet", "sla_target": 99.9},
        ]
        metrics = render_metrics(hist, endpoints,
                                 now=_at(2026, 11, 15, 12, 0))
        self.assertIn('healthcheck_sla_failed_checks{name="plain"} 1',
                      metrics)
        self.assertIn('healthcheck_sla_failed_checks{name="green"} 0',
                      metrics)
        self.assertIn('healthcheck_sla_failed_checks{name="quiet"} 0',
                      metrics)
        # Last month's failures do not carry into this month.
        metrics = render_metrics(
            hist, [{"name": "api", "sla_target": 99.9}],
            now=_at(2026, 12, 15, 12, 0))
        self.assertIn('healthcheck_sla_failed_checks{name="api"} 0',
                      metrics)

    def test_agrees_with_sla_report(self):
        hist = self._history(2026, 11)
        endpoints = [
            {"name": "api", "sla_target": 99.9},
            {"name": "plain"},
            {"name": "green", "sla_target": 99.9},
            {"name": "quiet", "sla_target": 99.9},
        ]
        rows = {row["name"]: row
                for row in sla_report(hist, endpoints, 2026, 11)}
        self.assertEqual(rows["api"]["failed_checks"], 1)
        self.assertEqual(rows["plain"]["failed_checks"], 1)
        self.assertEqual(rows["green"]["failed_checks"], 0)
        self.assertEqual(rows["quiet"]["failed_checks"], 0)
        metrics = render_metrics(hist, endpoints,
                                 now=_at(2026, 11, 15, 12, 0))
        for name in ("api", "plain", "green", "quiet"):
            self.assertIn(
                f'healthcheck_sla_failed_checks{{name="{name}"}} '
                f'{rows[name]["failed_checks"]}', metrics)


if __name__ == "__main__":
    unittest.main()
