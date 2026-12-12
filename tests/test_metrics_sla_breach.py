"""Tests for the healthcheck_sla_breach Prometheus gauge.

The p95/p99 latency alerts both had gauges in GET /metrics; the
SLA breach — shown on the dashboard, in GET /api/status, in the
digest, and paged by webhook — had no series at all, so a
Prometheus rule could watch a latency breach but not the monthly
SLA breach.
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


class SlaBreachGaugeTests(unittest.TestCase):
    def _history(self, year, month):
        hist = History()
        # api: 9/10 up = 90.0% against a 99.9 target — breach.
        for minute in range(9):
            hist.record(_result("api", True,
                                _at(year, month, 5, 12, minute)))
        hist.record(_result("api", False, _at(year, month, 5, 12, 9)))
        # web: 10/10 up — meets the same target.
        for minute in range(10):
            hist.record(_result("web", True,
                                _at(year, month, 5, 12, minute)))
        # plain: failing, but no target opted into SLA alerting.
        hist.record(_result("plain", False, _at(year, month, 5, 12, 0)))
        return hist

    def test_gauge_one_when_breaching_zero_when_meeting(self):
        now = _at(2026, 11, 15, 12, 0)
        hist = self._history(2026, 11)
        endpoints = [
            {"name": "api", "sla_target": 99.9},
            {"name": "web", "sla_target": 99.9},
        ]
        metrics = render_metrics(hist, endpoints, now=now)
        self.assertIn("# HELP healthcheck_sla_breach", metrics)
        self.assertIn("# TYPE healthcheck_sla_breach gauge", metrics)
        self.assertIn('healthcheck_sla_breach{name="api"} 1', metrics)
        self.assertIn('healthcheck_sla_breach{name="web"} 0', metrics)

    def test_omitted_without_target_or_data_this_month(self):
        # No target means the endpoint never opted in; a target
        # with no counted checks this month is no data, not a
        # breach — both are omitted, like the latency gauges.
        now = _at(2026, 11, 15, 12, 0)
        hist = self._history(2026, 11)
        endpoints = [
            {"name": "plain"},
            {"name": "quiet", "sla_target": 99.9},
            # Last month's breach does not carry into this month.
            {"name": "api", "sla_target": 99.9},
        ]
        metrics = render_metrics(hist, endpoints,
                                 now=_at(2026, 12, 15, 12, 0))
        self.assertNotIn('healthcheck_sla_breach{name="plain"}',
                         metrics)
        self.assertNotIn('healthcheck_sla_breach{name="quiet"}',
                         metrics)
        self.assertNotIn('healthcheck_sla_breach{name="api"}',
                         metrics)
        # Sanity: the same history does breach in its own month.
        metrics = render_metrics(hist, endpoints, now=now)
        self.assertIn('healthcheck_sla_breach{name="api"} 1', metrics)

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
        self.assertTrue(by_name["api"]["sla_breach"])
        self.assertFalse(by_name["web"]["sla_breach"])
        metrics = render_metrics(hist, endpoints)
        self.assertIn('healthcheck_sla_breach{name="api"} 1', metrics)
        self.assertIn('healthcheck_sla_breach{name="web"} 0', metrics)


if __name__ == "__main__":
    unittest.main()
