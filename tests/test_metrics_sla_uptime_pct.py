"""Tests for the healthcheck_sla_uptime_pct Prometheus gauge.

`healthcheck_sla_target` carries the target,
`healthcheck_sla_breach` says whether it breached, and
`healthcheck_sla_shortfall_pct` sizes a breach, but no series
carried the current calendar month's uptime percentage itself
— that was only in the `sla_report` row, so a scrape could
not graph month-to-date uptime against the target (the
rolling-window `healthcheck_uptime_ratio` series judge a
different window than the calendar month the SLA is judged
on).
"""

import time
import unittest

from healthcheck.checker import CheckResult
from healthcheck.server import render_metrics
from healthcheck.sla import sla_report
from healthcheck.store import History


def _at(year, month, day, hour, minute):
    return time.mktime((year, month, day, hour, minute, 0, 0, 0, -1))


def _result(name, ok, at):
    return CheckResult(name=name, ok=ok, latency_ms=10.0,
                       checked_at=at)


class SlaUptimePctGaugeTests(unittest.TestCase):
    def _history(self, year, month):
        hist = History()
        # api: 9/10 up = 90.0% against a 99.9 target — breaching.
        for minute in range(9):
            hist.record(_result("api", True,
                                _at(year, month, 5, 12, minute)))
        hist.record(_result("api", False, _at(year, month, 5, 12, 9)))
        # web: 10/10 up — meets the same target.
        for minute in range(10):
            hist.record(_result("web", True,
                                _at(year, month, 5, 12, minute)))
        # edge: 9/10 up = 90.0% against a 90.0 target — exactly met.
        for minute in range(9):
            hist.record(_result("edge", True,
                                _at(year, month, 5, 12, minute)))
        hist.record(_result("edge", False, _at(year, month, 5, 12, 9)))
        # plain: 1/2 up, but no target opted into SLA reporting.
        hist.record(_result("plain", True, _at(year, month, 5, 12, 0)))
        hist.record(_result("plain", False, _at(year, month, 5, 12, 1)))
        return hist

    def test_gauge_reports_month_uptime_in_percent(self):
        hist = self._history(2026, 11)
        endpoints = [
            {"name": "api", "sla_target": 99.9},
            {"name": "web", "sla_target": 99.9},
        ]
        metrics = render_metrics(hist, endpoints,
                                 now=_at(2026, 11, 15, 12, 0))
        self.assertIn("# HELP healthcheck_sla_uptime_pct", metrics)
        self.assertIn("# TYPE healthcheck_sla_uptime_pct gauge",
                      metrics)
        # A percentage (90.0), not a 0-1 ratio — the same scale
        # as healthcheck_sla_target, so the two graph together.
        self.assertIn(
            'healthcheck_sla_uptime_pct{name="api"} 90.0', metrics)
        self.assertIn(
            'healthcheck_sla_uptime_pct{name="web"} 100.0', metrics)

    def test_present_when_met_exactly_met_or_no_target(self):
        # Unlike the shortfall gauge, the month's uptime is a
        # reading whether or not it breached — and whether or
        # not a target is configured at all.
        hist = self._history(2026, 11)
        endpoints = [
            {"name": "edge", "sla_target": 90.0},
            {"name": "plain"},
        ]
        metrics = render_metrics(hist, endpoints,
                                 now=_at(2026, 11, 15, 12, 0))
        self.assertIn(
            'healthcheck_sla_uptime_pct{name="edge"} 90.0', metrics)
        self.assertIn(
            'healthcheck_sla_uptime_pct{name="plain"} 50.0', metrics)

    def test_omitted_with_no_counted_checks_this_month(self):
        # No data is not 0% uptime: an endpoint never checked,
        # and last month's checks, both omit the series.
        hist = self._history(2026, 11)
        endpoints = [
            {"name": "api", "sla_target": 99.9},
            {"name": "quiet", "sla_target": 99.9},
        ]
        metrics = render_metrics(hist, endpoints,
                                 now=_at(2026, 11, 15, 12, 0))
        self.assertIn(
            'healthcheck_sla_uptime_pct{name="api"} 90.0', metrics)
        self.assertNotIn('healthcheck_sla_uptime_pct{name="quiet"}',
                         metrics)
        metrics = render_metrics(hist, endpoints,
                                 now=_at(2026, 12, 15, 12, 0))
        self.assertNotIn('healthcheck_sla_uptime_pct{name="api"}',
                         metrics)

    def test_agrees_with_sla_report(self):
        hist = self._history(2026, 11)
        endpoints = [
            {"name": "api", "sla_target": 99.9},
            {"name": "web", "sla_target": 99.9},
            {"name": "quiet", "sla_target": 99.9},
        ]
        rows = {row["name"]: row
                for row in sla_report(hist, endpoints, 2026, 11)}
        self.assertEqual(rows["api"]["uptime_pct"], 90.0)
        self.assertEqual(rows["web"]["uptime_pct"], 100.0)
        self.assertIsNone(rows["quiet"]["uptime_pct"])
        metrics = render_metrics(hist, endpoints,
                                 now=_at(2026, 11, 15, 12, 0))
        for name in ("api", "web"):
            self.assertIn(
                f'healthcheck_sla_uptime_pct{{name="{name}"}} '
                f'{rows[name]["uptime_pct"]}', metrics)
        self.assertNotIn('healthcheck_sla_uptime_pct{name="quiet"}',
                         metrics)


if __name__ == "__main__":
    unittest.main()
