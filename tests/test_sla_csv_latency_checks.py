"""Tests for the latency_checks column in the SLA CSV export.

The JSON export and the healthcheck_sla_latency_checks gauge
carry how many latency readings the month's p50/p95/p99 are
based on; the CSV now carries the same count as its own
column, so a spreadsheet can weight or filter the percentiles
by sample size.
"""

import csv
import io
import json
import time
import unittest

from healthcheck.checker import CheckResult
from healthcheck.sla import (render_sla_report_csv,
                             render_sla_report_json, sla_report)
from healthcheck.store import History


def _at(year, month, day, hour=12, minute=0):
    return time.mktime((year, month, day, hour, minute, 0, 0, 0, -1))


def _result(name, ok, at, **kwargs):
    return CheckResult(name=name, ok=ok, latency_ms=10.0,
                       checked_at=at, **kwargs)


def _rows(report):
    return list(csv.DictReader(
        io.StringIO(render_sla_report_csv(report, 2026, 11))))


class SlaCsvLatencyChecksTests(unittest.TestCase):
    def test_column_sits_after_the_percentiles(self):
        text = render_sla_report_csv([], 2026, 11)
        header = text.splitlines()[0].split(",")
        self.assertEqual(
            header[header.index("latency_p99_ms") + 1],
            "latency_checks")

    def test_counts_the_readings_behind_the_percentiles(self):
        endpoints = [{"name": "api", "sla_target": 99.9},
                     {"name": "web"}]
        hist = History()
        for minute in range(3):
            hist.record(_result("api", True,
                                _at(2026, 11, 2, 12, minute)))
        hist.record(_result("web", True, _at(2026, 11, 2, 12, 0)))
        api, web = _rows(sla_report(hist, endpoints, 2026, 11))
        self.assertEqual(api["latency_checks"], "3")
        # No target does not hide the count.
        self.assertEqual(web["latency_checks"], "1")

    def test_zero_not_empty_when_no_check_ran(self):
        endpoints = [{"name": "idle", "sla_target": 99.9}]
        idle, = _rows(sla_report(History(), endpoints, 2026, 11))
        self.assertEqual(idle["latency_checks"], "0")
        # The percentiles themselves stay empty: no reading is
        # not a 0ms p99, but a count of 0 is the reading.
        self.assertEqual(idle["latency_p50_ms"], "")
        self.assertEqual(idle["latency_p99_ms"], "")

    def test_unconfirmed_counts_but_skips_and_maintenance_do_not(self):
        # Same rules as monthly_detail: an unconfirmed failure
        # really ran, so its latency counts here even though it
        # is not in the uptime `checks` column; skipped and
        # maintenance rounds never ran and count in neither.
        endpoints = [{"name": "api", "sla_target": 99.9}]
        hist = History()
        hist.record(_result("api", True, _at(2026, 11, 2, 12, 0)))
        hist.record(_result("api", False, _at(2026, 11, 2, 12, 1),
                            unconfirmed=True))
        hist.record(_result("api", False, _at(2026, 11, 2, 12, 2),
                            skipped=True))
        hist.record(_result("api", False, _at(2026, 11, 2, 12, 3),
                            maintenance=True))
        api, = _rows(sla_report(hist, endpoints, 2026, 11))
        self.assertEqual(api["checks"], "1")
        self.assertEqual(api["latency_checks"], "2")

    def test_agrees_with_the_json_export(self):
        endpoints = [{"name": "api", "sla_target": 99.9},
                     {"name": "idle"}]
        hist = History()
        for minute in range(4):
            hist.record(_result("api", True,
                                _at(2026, 11, 2, 12, minute)))
        report = sla_report(hist, endpoints, 2026, 11)
        payload = json.loads(render_sla_report_json(report, 2026, 11))
        for csv_row, json_row in zip(_rows(report),
                                     payload["endpoints"]):
            latency = json_row["latency"] or {}
            self.assertEqual(int(csv_row["latency_checks"]),
                             latency.get("checks", 0))


if __name__ == "__main__":
    unittest.main()
