"""Tests for the healthcheck_sla_incidents Prometheus gauge.

`healthcheck_sla_failed_checks` carries how many counted
checks failed in the current calendar month, but no series
carried how many confirmed outages those failures grouped
into — that was only in the `sla_report` row, so a scrape
could not tell one long outage from many short ones this
month (`healthcheck_incidents_total` counts the whole
recorded history, not the month the SLA is judged on).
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


class SlaIncidentsGaugeTests(unittest.TestCase):
    def _history(self, year, month):
        hist = History()
        # api: two separate outages this month — 3 failed
        # counted checks grouping into 2 incidents. Rounds
        # that do not count neither start nor end an outage:
        # the skipped passing round inside the first outage
        # does not split it, and the unconfirmed and
        # maintenance failures after it do not start one.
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
        # plain: one outage, but no target opted into SLA
        # reporting.
        hist.record(_result("plain", True, _at(year, month, 5, 12, 0)))
        hist.record(_result("plain", False,
                            _at(year, month, 5, 12, 1)))
        hist.record(_result("plain", True, _at(year, month, 5, 12, 2)))
        # green: counted checks, no outage.
        hist.record(_result("green", True, _at(year, month, 5, 12, 0)))
        hist.record(_result("green", True, _at(year, month, 5, 12, 1)))
        # carry: an outage that began last month and
        # recovered this month overlapped this month, even
        # though no counted check failed in it.
        hist.record(_result("carry", False,
                            _at(year, month - 1, 28, 23, 59)))
        hist.record(_result("carry", True, _at(year, month, 1, 0, 1)))
        # open: an outage still open at the end of the
        # recorded history counts for the month it overlaps.
        hist.record(_result("open", False, _at(year, month, 5, 12, 0)))
        hist.record(_result("open", False, _at(year, month, 5, 12, 1)))
        return hist

    def test_gauge_reports_incidents_overlapping_this_month(self):
        hist = self._history(2026, 11)
        endpoints = [{"name": "api", "sla_target": 99.9}]
        metrics = render_metrics(hist, endpoints,
                                 now=_at(2026, 11, 15, 12, 0))
        self.assertIn("# HELP healthcheck_sla_incidents", metrics)
        self.assertIn("# TYPE healthcheck_sla_incidents gauge",
                      metrics)
        # 3 failed counted checks, but 2 incidents: the
        # first outage's two failures are one incident, and
        # the skipped/unconfirmed/maintenance rounds do not
        # split or start one.
        self.assertIn('healthcheck_sla_incidents{name="api"} 2',
                      metrics)
        self.assertIn(
            'healthcheck_sla_failed_checks{name="api"} 3', metrics)

    def test_present_with_no_target_and_zero_with_no_incidents(self):
        # A count of 0 is itself the reading — with no data,
        # with all checks passing, and whether or not a
        # target is configured.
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
        self.assertIn('healthcheck_sla_incidents{name="plain"} 1',
                      metrics)
        self.assertIn('healthcheck_sla_incidents{name="green"} 0',
                      metrics)
        self.assertIn('healthcheck_sla_incidents{name="quiet"} 0',
                      metrics)
        # Began last month, recovered this month: it
        # overlapped this month, so it counts here.
        self.assertIn('healthcheck_sla_incidents{name="carry"} 1',
                      metrics)
        # Still open: counts for the month it overlaps.
        self.assertIn('healthcheck_sla_incidents{name="open"} 1',
                      metrics)
        # Last month's recovered outages do not carry into
        # this month.
        metrics = render_metrics(
            hist, [{"name": "api", "sla_target": 99.9}],
            now=_at(2026, 12, 15, 12, 0))
        self.assertIn('healthcheck_sla_incidents{name="api"} 0',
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
        self.assertEqual(rows["api"]["incidents"], 2)
        self.assertEqual(rows["plain"]["incidents"], 1)
        self.assertEqual(rows["green"]["incidents"], 0)
        self.assertEqual(rows["quiet"]["incidents"], 0)
        self.assertEqual(rows["carry"]["incidents"], 1)
        self.assertEqual(rows["open"]["incidents"], 1)
        metrics = render_metrics(hist, endpoints,
                                 now=_at(2026, 11, 15, 12, 0))
        for name in ("api", "plain", "green", "quiet", "carry",
                     "open"):
            self.assertIn(
                f'healthcheck_sla_incidents{{name="{name}"}} '
                f'{rows[name]["incidents"]}', metrics)


if __name__ == "__main__":
    unittest.main()
