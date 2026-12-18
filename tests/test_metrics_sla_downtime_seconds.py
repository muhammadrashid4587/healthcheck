"""Tests for the healthcheck_sla_downtime_seconds gauge.

`healthcheck_sla_incidents` carries how many confirmed
outages overlapped the current calendar month, but no
series carried how long they lasted inside that month —
that was only in the `sla_report` row, so a scrape could
not size this month's downtime on the calendar month the
SLA is judged on (the rolling-window
`healthcheck_downtime_seconds_*` series judge different
windows).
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


class SlaDowntimeSecondsGaugeTests(unittest.TestCase):
    def _history(self, year, month):
        hist = History()
        # api: two outages this month totalling 240s — the
        # first runs 12:01-12:04 (the skipped passing round
        # inside it does not end it), the second 12:07-12:08
        # (the unconfirmed and maintenance failures before
        # it do not start it).
        hist.record(_result("api", True, _at(year, month, 5, 12, 0)))
        hist.record(_result("api", False, _at(year, month, 5, 12, 1)))
        hist.record(_result("api", True, _at(year, month, 5, 12, 2),
                            skipped=True))
        hist.record(_result("api", False, _at(year, month, 5, 12, 3)))
        hist.record(_result("api", True, _at(year, month, 5, 12, 4)))
        hist.record(_result("api", False, _at(year, month, 5, 12, 5),
                            unconfirmed=True))
        hist.record(_result("api", False, _at(year, month, 5, 12, 6),
                            maintenance=True))
        hist.record(_result("api", False, _at(year, month, 5, 12, 7)))
        hist.record(_result("api", True, _at(year, month, 5, 12, 8)))
        # plain: one 60s outage, but no target opted into
        # SLA reporting.
        hist.record(_result("plain", True, _at(year, month, 5, 12, 0)))
        hist.record(_result("plain", False,
                            _at(year, month, 5, 12, 1)))
        hist.record(_result("plain", True, _at(year, month, 5, 12, 2)))
        # green: counted checks, no outage.
        hist.record(_result("green", True, _at(year, month, 5, 12, 0)))
        hist.record(_result("green", True, _at(year, month, 5, 12, 1)))
        # carry: an outage that began last month and
        # recovered one minute into this month counts only
        # its 60s overlap with this month.
        hist.record(_result("carry", False,
                            _at(year, month - 1, 28, 23, 59)))
        hist.record(_result("carry", True, _at(year, month, 1, 0, 1)))
        # open: an outage still open at the end of the
        # recorded history accrues to the month's end,
        # inheriting sla_report's clipping.
        hist.record(_result("open", False, _at(year, month, 5, 12, 0)))
        hist.record(_result("open", False, _at(year, month, 5, 12, 1)))
        return hist

    def test_gauge_reports_downtime_inside_this_month(self):
        hist = self._history(2026, 11)
        endpoints = [{"name": "api", "sla_target": 99.9}]
        metrics = render_metrics(hist, endpoints,
                                 now=_at(2026, 11, 15, 12, 0))
        self.assertIn("# HELP healthcheck_sla_downtime_seconds",
                      metrics)
        self.assertIn(
            "# TYPE healthcheck_sla_downtime_seconds gauge", metrics)
        # 180s + 60s: skipped/unconfirmed/maintenance rounds
        # neither end nor start an outage.
        self.assertIn(
            'healthcheck_sla_downtime_seconds{name="api"} 240.0',
            metrics)
        self.assertIn('healthcheck_sla_incidents{name="api"} 2',
                      metrics)

    def test_present_with_no_target_and_zero_with_no_downtime(self):
        # 0 is itself the reading — with no data, with all
        # checks passing, and whether or not a target is
        # configured.
        hist = self._history(2026, 11)
        endpoints = [
            {"name": "plain"},
            {"name": "green", "sla_target": 99.9},
            {"name": "quiet", "sla_target": 99.9},
            {"name": "carry", "sla_target": 99.9},
            {"name": "open", "sla_target": 99.9},
        ]
        metrics = render_metrics(hist, endpoints,
                                 now=_at(2026, 11, 15, 12, 0))
        self.assertIn(
            'healthcheck_sla_downtime_seconds{name="plain"} 60.0',
            metrics)
        self.assertIn(
            'healthcheck_sla_downtime_seconds{name="green"} 0.0',
            metrics)
        self.assertIn(
            'healthcheck_sla_downtime_seconds{name="quiet"} 0.0',
            metrics)
        # Began last month: only the overlap counts here.
        self.assertIn(
            'healthcheck_sla_downtime_seconds{name="carry"} 60.0',
            metrics)
        # Still open since Nov 5 12:00: accrues to the
        # month's end (Dec 1 00:00), 25.5 days.
        self.assertIn(
            'healthcheck_sla_downtime_seconds{name="open"} '
            '2203200.0', metrics)
        # Last month's closed outages do not carry into
        # this month.
        metrics = render_metrics(
            hist, [{"name": "api", "sla_target": 99.9}],
            now=_at(2026, 12, 15, 12, 0))
        self.assertIn(
            'healthcheck_sla_downtime_seconds{name="api"} 0.0',
            metrics)

    def test_agrees_with_sla_report(self):
        hist = self._history(2026, 11)
        endpoints = [
            {"name": "api", "sla_target": 99.9},
            {"name": "plain"},
            {"name": "green", "sla_target": 99.9},
            {"name": "quiet", "sla_target": 99.9},
            {"name": "carry", "sla_target": 99.9},
            {"name": "open", "sla_target": 99.9},
        ]
        rows = {row["name"]: row
                for row in sla_report(hist, endpoints, 2026, 11)}
        self.assertEqual(rows["api"]["downtime_seconds"], 240.0)
        self.assertEqual(rows["plain"]["downtime_seconds"], 60.0)
        self.assertEqual(rows["green"]["downtime_seconds"], 0.0)
        self.assertEqual(rows["quiet"]["downtime_seconds"], 0.0)
        self.assertEqual(rows["carry"]["downtime_seconds"], 60.0)
        self.assertEqual(rows["open"]["downtime_seconds"], 2203200.0)
        metrics = render_metrics(hist, endpoints,
                                 now=_at(2026, 11, 15, 12, 0))
        for name in ("api", "plain", "green", "quiet", "carry",
                     "open"):
            self.assertIn(
                f'healthcheck_sla_downtime_seconds'
                f'{{name="{name}"}} '
                f'{rows[name]["downtime_seconds"]}', metrics)


if __name__ == "__main__":
    unittest.main()
