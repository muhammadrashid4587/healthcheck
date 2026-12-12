"""Tests for the healthcheck_unconfirmed Prometheus gauge.

Maintenance (0.121.0) and skipped (0.122.0) completed the
non-up/down states, but one state was still invisible to a
scrape: a failed check below the flap threshold is recorded
unconfirmed and still reads UP, so healthcheck_up is 1 for an
endpoint accumulating failures exactly as for a genuinely
healthy one, and no rule could warn before the threshold
confirms it down.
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


def _unconfirmed(name, at):
    return CheckResult(name=name, ok=False, latency_ms=10.0,
                       checked_at=at, error="boom",
                       unconfirmed=True)


class UnconfirmedGaugeTests(unittest.TestCase):
    def test_unconfirmed_is_one_while_up_still_reads_one(self):
        now = time.time()
        hist = History()
        hist.record(_unconfirmed("api", now))
        metrics = render_metrics(hist, [{"name": "api"}], now=now)
        self.assertIn("# HELP healthcheck_unconfirmed", metrics)
        self.assertIn("# TYPE healthcheck_unconfirmed gauge",
                      metrics)
        self.assertIn('healthcheck_unconfirmed{name="api"} 1',
                      metrics)
        # The state this gauge exists to explain: up still reads
        # 1 (below the flap threshold is not down yet), and it is
        # neither maintenance nor skipped.
        self.assertIn('healthcheck_up{name="api"} 1', metrics)
        self.assertIn('healthcheck_maintenance{name="api"} 0',
                      metrics)
        self.assertIn('healthcheck_skipped{name="api"} 0', metrics)

    def test_up_down_skipped_and_maintenance_are_zero(self):
        now = time.time()
        hist = History()
        hist.record(CheckResult(name="api", ok=True, latency_ms=10.0,
                                checked_at=now))
        hist.record(CheckResult(name="web", ok=False, latency_ms=10.0,
                                checked_at=now, error="boom"))
        hist.record(skipped_result("app", "db",
                                   "dependency 'db' is DOWN"))
        hist.record(maintenance_result("db", "Sat 02:00-04:00"))
        endpoints = [{"name": "api"}, {"name": "web"},
                     {"name": "app"}, {"name": "db"}]
        metrics = render_metrics(hist, endpoints, now=now)
        for name in ("api", "web", "app", "db"):
            self.assertIn(
                f'healthcheck_unconfirmed{{name="{name}"}} 0',
                metrics)

    def test_omitted_when_never_checked(self):
        # No data is not unconfirmed, and not an all-clear
        # either — the same omission rule as the other boolean
        # gauges.
        now = time.time()
        hist = History()
        hist.record(_unconfirmed("api", now))
        endpoints = [{"name": "api"}, {"name": "never"}]
        metrics = render_metrics(hist, endpoints, now=now)
        self.assertIn('healthcheck_unconfirmed{name="api"} 1',
                      metrics)
        self.assertNotIn('healthcheck_unconfirmed{name="never"}',
                         metrics)

    def test_latest_round_wins(self):
        # Crossing the flap threshold flips the gauge back to 0
        # as the confirmed failure flips healthcheck_up to 0,
        # and a recovery after an unconfirmed failure clears it
        # too — matching the status GET /api/status derives from
        # the same latest entry.
        now = time.time()
        hist = History()
        hist.record(_unconfirmed("api", now - 120))
        endpoints = [{"name": "api"}]
        metrics = render_metrics(hist, endpoints, now=now)
        self.assertIn('healthcheck_unconfirmed{name="api"} 1',
                      metrics)
        hist.record(CheckResult(name="api", ok=False, latency_ms=10.0,
                                checked_at=now - 60, error="boom"))
        metrics = render_metrics(hist, endpoints, now=now)
        self.assertIn('healthcheck_unconfirmed{name="api"} 0',
                      metrics)
        self.assertIn('healthcheck_up{name="api"} 0', metrics)
        hist.record(_unconfirmed("api", now - 30))
        hist.record(CheckResult(name="api", ok=True, latency_ms=10.0,
                                checked_at=now))
        metrics = render_metrics(hist, endpoints, now=now)
        self.assertIn('healthcheck_unconfirmed{name="api"} 0',
                      metrics)
        self.assertIn('healthcheck_up{name="api"} 1', metrics)

    def test_scoped_metrics_serve_only_named_endpoint(self):
        # ?endpoint=NAME scopes every series, this gauge
        # included, via the shared _scoped_endpoints filter.
        now = time.time()
        hist = History()
        hist.record(_unconfirmed("api", now))
        hist.record(CheckResult(name="db", ok=False, latency_ms=10.0,
                                checked_at=now, error="boom"))
        endpoints = [{"name": "api", "type": "http",
                      "url": "http://example.com"},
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
        self.assertIn('healthcheck_unconfirmed{name="api"} 1', body)
        self.assertNotIn('name="db"', body)


if __name__ == "__main__":
    unittest.main()
