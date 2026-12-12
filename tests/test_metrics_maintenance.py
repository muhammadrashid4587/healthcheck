"""Tests for the healthcheck_maintenance Prometheus gauge.

The boolean alert states (latency p95/p99, SLA breach, cert expiry
warning) all had gauges, but the two non-up/down endpoint states
had none: healthcheck_up is omitted for a MAINTENANCE endpoint
exactly as it is for a SKIPPED or never-checked one, so a scrape
could not tell a deliberately paused endpoint from a skipped one
or from no data at all, and no rule could suppress or annotate
alerts during a maintenance window.
"""

import time
import unittest

from healthcheck.checker import (CheckResult, maintenance_result,
                                 skipped_result)
from healthcheck.server import render_metrics
from healthcheck.store import History


class MaintenanceGaugeTests(unittest.TestCase):
    def test_maintenance_is_one_and_up_is_omitted(self):
        hist = History()
        hist.record(maintenance_result("api", "Sat 02:00-04:00"))
        metrics = render_metrics(hist, [{"name": "api"}],
                                 now=time.time())
        self.assertIn("# HELP healthcheck_maintenance", metrics)
        self.assertIn("# TYPE healthcheck_maintenance gauge", metrics)
        self.assertIn('healthcheck_maintenance{name="api"} 1', metrics)
        # The state this gauge exists to explain: no up reading.
        self.assertNotIn('healthcheck_up{name="api"}', metrics)

    def test_up_down_and_skipped_are_zero(self):
        now = time.time()
        hist = History()
        hist.record(CheckResult(name="api", ok=True, latency_ms=10.0,
                                checked_at=now))
        hist.record(CheckResult(name="web", ok=False, latency_ms=10.0,
                                checked_at=now, error="boom"))
        hist.record(skipped_result("db", "api",
                                   "dependency 'api' is DOWN"))
        endpoints = [{"name": "api"}, {"name": "web"},
                     {"name": "db", "depends_on": "api"}]
        metrics = render_metrics(hist, endpoints, now=now)
        for name in ("api", "web", "db"):
            self.assertIn(
                f'healthcheck_maintenance{{name="{name}"}} 0', metrics)

    def test_omitted_when_never_checked(self):
        # No data is not maintenance, and not an all-clear either —
        # the same omission rule as the other boolean gauges.
        hist = History()
        hist.record(maintenance_result("api", "Sat 02:00-04:00"))
        endpoints = [{"name": "api"}, {"name": "never"}]
        metrics = render_metrics(hist, endpoints, now=time.time())
        self.assertIn('healthcheck_maintenance{name="api"} 1', metrics)
        self.assertNotIn('healthcheck_maintenance{name="never"}',
                         metrics)

    def test_latest_round_wins(self):
        # Entering maintenance flips the gauge to 1 and the first
        # real check after the window flips it back to 0, matching
        # the MAINTENANCE status GET /api/status derives from the
        # same latest entry.
        now = time.time()
        hist = History()
        hist.record(CheckResult(name="api", ok=True, latency_ms=10.0,
                                checked_at=now - 120))
        hist.record(maintenance_result("api", "Sat 02:00-04:00"))
        metrics = render_metrics(hist, [{"name": "api"}], now=now)
        self.assertIn('healthcheck_maintenance{name="api"} 1', metrics)
        hist.record(CheckResult(name="api", ok=True, latency_ms=10.0,
                                checked_at=now))
        metrics = render_metrics(hist, [{"name": "api"}], now=now)
        self.assertIn('healthcheck_maintenance{name="api"} 0', metrics)
        self.assertIn('healthcheck_up{name="api"} 1', metrics)


if __name__ == "__main__":
    unittest.main()
