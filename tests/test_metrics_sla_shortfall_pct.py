"""Tests for the healthcheck_sla_shortfall_pct Prometheus gauge.

`healthcheck_sla_breach` says an endpoint fell below its
`sla_target` this month and `healthcheck_sla_target` carries the
target, but no series carried how far short it fell — that was
only in GET /api/status as `sla_shortfall_pct`, so a scrape
could see a breach but not size it.
"""

import time
import unittest

from healthcheck.checker import CheckResult
from healthcheck.server import render_metrics, status_snapshot
from healthcheck.store import History


def _at(year, month, day, hour, minute):
    return time.mktime((year, month, day, hour, minute, 0, 0, 0, -1))


def _result(name, ok, at):
    return CheckResult(name=name, ok=ok, latency_ms=10.0,
                       checked_at=at)


class SlaShortfallPctGaugeTests(unittest.TestCase):
    def _history(self, year, month):
        hist = History()
        # api: 9/10 up = 90.0% against a 99.9 target — short 9.9pp.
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
        # plain: failing, but no target opted into SLA reporting.
        hist.record(_result("plain", False, _at(year, month, 5, 12, 0)))
        return hist

    def test_gauge_reports_shortfall_in_percentage_points(self):
        now = _at(2026, 11, 15, 12, 0)
        hist = self._history(2026, 11)
        endpoints = [
            {"name": "api", "sla_target": 99.9},
            {"name": "web", "sla_target": 99.9},
        ]
        metrics = render_metrics(hist, endpoints, now=now)
        self.assertIn("# HELP healthcheck_sla_shortfall_pct", metrics)
        self.assertIn("# TYPE healthcheck_sla_shortfall_pct gauge",
                      metrics)
        # 99.9 target - 90.0 uptime = 9.9 percentage points,
        # not a 0-1 ratio.
        self.assertIn(
            'healthcheck_sla_shortfall_pct{name="api"} 9.9', metrics)

    def test_omitted_when_met_no_target_or_no_data(self):
        # The API reports sla_shortfall_pct null unless the
        # endpoint breached; the gauge mirrors that — meeting
        # the target (even exactly) is not a 0 reading, and
        # healthcheck_sla_breach tells met (0) from no data.
        hist = self._history(2026, 11)
        endpoints = [
            {"name": "web", "sla_target": 99.9},
            {"name": "edge", "sla_target": 90.0},
            {"name": "plain"},
            {"name": "quiet", "sla_target": 99.9},
            # Last month's breach does not carry into this month.
            {"name": "api", "sla_target": 99.9},
        ]
        metrics = render_metrics(hist, endpoints,
                                 now=_at(2026, 11, 15, 12, 0))
        for name in ("web", "edge", "plain", "quiet"):
            self.assertNotIn(
                f'healthcheck_sla_shortfall_pct{{name="{name}"}}',
                metrics)
        self.assertIn(
            'healthcheck_sla_shortfall_pct{name="api"} 9.9', metrics)
        metrics = render_metrics(hist, endpoints,
                                 now=_at(2026, 12, 15, 12, 0))
        self.assertNotIn('healthcheck_sla_shortfall_pct{name="api"}',
                         metrics)

    def test_agrees_with_api_status(self):
        # The API judges the current month, so build the history
        # in this month rather than a fixed past one.
        current = time.localtime()
        hist = self._history(current.tm_year, current.tm_mon)
        endpoints = [
            {"name": "api", "sla_target": 99.9},
            {"name": "web", "sla_target": 99.9},
        ]
        snap = status_snapshot(hist, endpoints)
        by_name = {ep["name"]: ep for ep in snap["endpoints"]}
        self.assertEqual(by_name["api"]["sla_shortfall_pct"], 9.9)
        self.assertIsNone(by_name["web"]["sla_shortfall_pct"])
        metrics = render_metrics(hist, endpoints)
        self.assertIn(
            'healthcheck_sla_shortfall_pct{name="api"} 9.9', metrics)
        self.assertNotIn(
            'healthcheck_sla_shortfall_pct{name="web"}', metrics)


if __name__ == "__main__":
    unittest.main()
