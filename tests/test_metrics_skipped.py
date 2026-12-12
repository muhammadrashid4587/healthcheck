"""Tests for the healthcheck_skipped Prometheus gauge.

The boolean alert states (latency p95/p99, SLA breach, cert expiry
warning) and, since 0.121.0, maintenance all had gauges, but the
last non-up/down endpoint state had none: healthcheck_up is
omitted for a SKIPPED endpoint exactly as it is for a MAINTENANCE
or never-checked one, so a scrape could not tell an endpoint
blocked on a down dependency from a deliberately paused one or
from no data at all, and no rule could alert on the dependency
instead of paging for every dependent behind it.
"""

import threading
import time
import unittest
import urllib.request
from http.server import ThreadingHTTPServer

from healthcheck.checker import (CheckResult, maintenance_result,
                                 skipped_result)
from healthcheck.server import make_handler, render_metrics
from healthcheck.store import History


class SkippedGaugeTests(unittest.TestCase):
    def test_skipped_is_one_and_up_is_omitted(self):
        hist = History()
        hist.record(skipped_result("api", "db",
                                   "dependency 'db' is DOWN"))
        metrics = render_metrics(
            hist, [{"name": "api", "depends_on": "db"}],
            now=time.time())
        self.assertIn("# HELP healthcheck_skipped", metrics)
        self.assertIn("# TYPE healthcheck_skipped gauge", metrics)
        self.assertIn('healthcheck_skipped{name="api"} 1', metrics)
        # The state this gauge exists to explain: no up reading,
        # and it is not maintenance either.
        self.assertNotIn('healthcheck_up{name="api"}', metrics)
        self.assertIn('healthcheck_maintenance{name="api"} 0',
                      metrics)

    def test_up_down_and_maintenance_are_zero(self):
        now = time.time()
        hist = History()
        hist.record(CheckResult(name="api", ok=True, latency_ms=10.0,
                                checked_at=now))
        hist.record(CheckResult(name="web", ok=False, latency_ms=10.0,
                                checked_at=now, error="boom"))
        hist.record(maintenance_result("db", "Sat 02:00-04:00"))
        endpoints = [{"name": "api"}, {"name": "web"}, {"name": "db"}]
        metrics = render_metrics(hist, endpoints, now=now)
        for name in ("api", "web", "db"):
            self.assertIn(
                f'healthcheck_skipped{{name="{name}"}} 0', metrics)

    def test_omitted_when_never_checked(self):
        # No data is not skipped, and not an all-clear either —
        # the same omission rule as the other boolean gauges.
        hist = History()
        hist.record(skipped_result("api", "db",
                                   "dependency 'db' is DOWN"))
        endpoints = [{"name": "api", "depends_on": "db"},
                     {"name": "never"}]
        metrics = render_metrics(hist, endpoints, now=time.time())
        self.assertIn('healthcheck_skipped{name="api"} 1', metrics)
        self.assertNotIn('healthcheck_skipped{name="never"}',
                         metrics)

    def test_latest_round_wins(self):
        # A dependency going down flips the gauge to 1 and the
        # first real check after it recovers flips it back to 0,
        # matching the SKIPPED status GET /api/status derives from
        # the same latest entry.
        now = time.time()
        hist = History()
        hist.record(CheckResult(name="api", ok=True, latency_ms=10.0,
                                checked_at=now - 120))
        hist.record(skipped_result("api", "db",
                                   "dependency 'db' is DOWN"))
        endpoints = [{"name": "api", "depends_on": "db"}]
        metrics = render_metrics(hist, endpoints, now=now)
        self.assertIn('healthcheck_skipped{name="api"} 1', metrics)
        hist.record(CheckResult(name="api", ok=True, latency_ms=10.0,
                                checked_at=now))
        metrics = render_metrics(hist, endpoints, now=now)
        self.assertIn('healthcheck_skipped{name="api"} 0', metrics)
        self.assertIn('healthcheck_up{name="api"} 1', metrics)

    def test_scoped_metrics_serve_only_named_endpoint(self):
        # ?endpoint=NAME scopes every series, this gauge included,
        # via the shared _scoped_endpoints filter.
        hist = History()
        hist.record(skipped_result("api", "db",
                                   "dependency 'db' is DOWN"))
        hist.record(CheckResult(name="db", ok=False, latency_ms=10.0,
                                checked_at=time.time(),
                                error="boom"))
        endpoints = [{"name": "api", "type": "http",
                      "url": "http://example.com",
                      "depends_on": "db"},
                     {"name": "db", "type": "tcp",
                      "host": "127.0.0.1", "port": 5432}]
        server = ThreadingHTTPServer(
            ("127.0.0.1", 0), make_handler(hist, endpoints))
        port = server.server_address[1]
        threading.Thread(target=server.serve_forever,
                         daemon=True).start()
        try:
            with urllib.request.urlopen(
                    f"http://127.0.0.1:{port}"
                    "/metrics?endpoint=api") as resp:
                body = resp.read().decode("utf-8")
        finally:
            server.shutdown()
            server.server_close()
        self.assertIn('healthcheck_skipped{name="api"} 1', body)
        self.assertNotIn('name="db"', body)


if __name__ == "__main__":
    unittest.main()
