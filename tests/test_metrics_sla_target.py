"""Tests for the healthcheck_sla_target gauge.

healthcheck_sla_breach says whether the endpoint is below its
target in the current calendar month, but the target itself
had no series, so a Prometheus rule had to hardcode a copy of
each endpoint's sla_target config.
"""

import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer

from healthcheck.checker import CheckResult
from healthcheck.server import make_handler, render_metrics, status_snapshot
from healthcheck.store import History

NOW = 1_700_000_000.0


def _result(name, ok=True, at=NOW):
    return CheckResult(name=name, ok=ok, latency_ms=10.0,
                       checked_at=at)


class SlaTargetGaugeTests(unittest.TestCase):
    def test_configured_targets_rendered_as_percent(self):
        hist = History()
        hist.record(_result("api"))
        hist.record(_result("web"))
        endpoints = [
            {"name": "api", "sla_target": 99.9},
            {"name": "web", "sla_target": 99},
        ]
        metrics = render_metrics(hist, endpoints, now=NOW)
        self.assertIn("# HELP healthcheck_sla_target", metrics)
        self.assertIn("# TYPE healthcheck_sla_target gauge", metrics)
        # The configured percentage itself, as GET /api/status
        # reports it — not a 0-1 ratio.
        self.assertIn('healthcheck_sla_target{name="api"} 99.9',
                      metrics)
        self.assertIn('healthcheck_sla_target{name="web"} 99',
                      metrics)

    def test_omitted_without_target(self):
        # No target means the endpoint never opted in; there
        # is no default to report.
        hist = History()
        hist.record(_result("plain"))
        metrics = render_metrics(hist, [{"name": "plain"}], now=NOW)
        self.assertNotIn('healthcheck_sla_target{name="plain"}',
                         metrics)

    def test_present_even_without_data(self):
        # The target is config, not a reading — like the
        # latency threshold gauges — so a never-checked
        # endpoint still carries it, even though its
        # healthcheck_sla_breach series is omitted (no data
        # is not a breach).
        hist = History()
        metrics = render_metrics(
            hist, [{"name": "quiet", "sla_target": 99.95}], now=NOW)
        self.assertIn('healthcheck_sla_target{name="quiet"} 99.95',
                      metrics)
        self.assertNotIn('healthcheck_sla_breach{name="quiet"}',
                         metrics)

    def test_agrees_with_api_status(self):
        hist = History()
        hist.record(_result("api"))
        endpoints = [{"name": "api", "sla_target": 99.9},
                     {"name": "plain"}]
        snap = status_snapshot(hist, endpoints, now=NOW)
        by_name = {ep["name"]: ep for ep in snap["endpoints"]}
        self.assertEqual(by_name["api"]["sla_target"], 99.9)
        self.assertIsNone(by_name["plain"]["sla_target"])
        metrics = render_metrics(hist, endpoints, now=NOW)
        self.assertIn('healthcheck_sla_target{name="api"} 99.9',
                      metrics)
        self.assertNotIn('healthcheck_sla_target{name="plain"}',
                         metrics)

    def test_scoped_metrics_serve_only_named_endpoint(self):
        # ?endpoint=NAME scopes every series, this gauge
        # included, via the shared _scoped_endpoints filter.
        hist = History()
        hist.record(_result("api"))
        hist.record(_result("db"))
        endpoints = [{"name": "api", "type": "http",
                      "url": "http://example.com",
                      "sla_target": 99.9},
                     {"name": "db", "type": "tcp",
                      "host": "127.0.0.1", "port": 5432,
                      "sla_target": 99.0}]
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
        self.assertIn('healthcheck_sla_target{name="api"} 99.9',
                      body)
        self.assertNotIn('name="db"', body)


if __name__ == "__main__":
    unittest.main()
