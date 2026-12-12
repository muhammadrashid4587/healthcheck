"""Tests for the healthcheck_retry_on_failure Prometheus gauge.

healthcheck_retries says whether the latest check spent its
retry, but a 0 there is ambiguous: a clean first attempt with
retries armed, or retries switched off so no retry was ever
going to run. Whether retries are enabled (the effective
retry_on_failure: per-endpoint over global over the default,
with --no-retry-on-failure winning) was config no series
carried.
"""

import threading
import types
import unittest
import urllib.request
from http.server import ThreadingHTTPServer

from healthcheck.checker import CheckResult
from healthcheck.cli import resolve_retry_settings
from healthcheck.server import make_handler, render_metrics, status_snapshot
from healthcheck.store import History

NOW = 1_700_000_000.0


class RetryOnFailureGaugeTests(unittest.TestCase):
    def test_default_on_and_explicit_off(self):
        endpoints = [{"name": "api"},
                     {"name": "db", "retry_on_failure": False},
                     {"name": "web", "retry_on_failure": True}]
        metrics = render_metrics(History(), endpoints, now=NOW)
        self.assertIn("# HELP healthcheck_retry_on_failure ", metrics)
        self.assertIn(
            "# TYPE healthcheck_retry_on_failure gauge", metrics)
        # Config, not a reading: present even never checked,
        # and the default (on) is reported, not omitted.
        self.assertIn(
            'healthcheck_retry_on_failure{name="api"} 1', metrics)
        self.assertIn(
            'healthcheck_retry_on_failure{name="db"} 0', metrics)
        self.assertIn(
            'healthcheck_retry_on_failure{name="web"} 1', metrics)

    def test_resolved_global_and_flag_win(self):
        # The effective setting folds in the global config and
        # the flag, which render_metrics is not given, so
        # resolve_retry_settings stamps it onto each endpoint.
        cfg = {"retry_on_failure": False,
               "endpoints": [{"name": "api"},
                             {"name": "web",
                              "retry_on_failure": True}]}
        resolve_retry_settings(
            cfg, types.SimpleNamespace(no_retry_on_failure=False))
        metrics = render_metrics(History(), cfg["endpoints"],
                                 now=NOW)
        self.assertIn(
            'healthcheck_retry_on_failure{name="api"} 0', metrics)
        self.assertIn(
            'healthcheck_retry_on_failure{name="web"} 1', metrics)
        # The flag disables retries for every endpoint.
        cfg = {"retry_on_failure": True,
               "endpoints": [{"name": "api",
                              "retry_on_failure": True}]}
        resolve_retry_settings(
            cfg, types.SimpleNamespace(no_retry_on_failure=True))
        metrics = render_metrics(History(), cfg["endpoints"],
                                 now=NOW)
        self.assertIn(
            'healthcheck_retry_on_failure{name="api"} 0', metrics)

    def test_disambiguates_retries_zero(self):
        # Both endpoints read retries 0; only the config gauge
        # tells the armed one from the disabled one.
        hist = History()
        for name in ("api", "db"):
            hist.record(CheckResult(name=name, ok=True,
                                    latency_ms=10.0, retries=0,
                                    checked_at=NOW))
        endpoints = [{"name": "api"},
                     {"name": "db", "retry_on_failure": False}]
        metrics = render_metrics(hist, endpoints, now=NOW)
        self.assertIn('healthcheck_retries{name="api"} 0', metrics)
        self.assertIn('healthcheck_retries{name="db"} 0', metrics)
        self.assertIn(
            'healthcheck_retry_on_failure{name="api"} 1', metrics)
        self.assertIn(
            'healthcheck_retry_on_failure{name="db"} 0', metrics)

    def test_agrees_with_api_status(self):
        endpoints = [{"name": "api"},
                     {"name": "db", "retry_on_failure": False}]
        snap = status_snapshot(History(), endpoints, now=NOW)
        by_name = {ep["name"]: ep for ep in snap["endpoints"]}
        self.assertIs(by_name["api"]["retry_on_failure"], True)
        self.assertIs(by_name["db"]["retry_on_failure"], False)
        metrics = render_metrics(History(), endpoints, now=NOW)
        for name in ("api", "db"):
            self.assertIn(
                f'healthcheck_retry_on_failure{{name="{name}"}} '
                f'{1 if by_name[name]["retry_on_failure"] else 0}',
                metrics)

    def test_scoped_metrics_serve_only_named_endpoint(self):
        endpoints = [{"name": "api", "type": "http",
                      "url": "http://example.com",
                      "retry_on_failure": False},
                     {"name": "health", "type": "http",
                      "url": "http://example.com"}]
        server = ThreadingHTTPServer(
            ("127.0.0.1", 0), make_handler(History(), endpoints))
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
        self.assertIn(
            'healthcheck_retry_on_failure{name="api"} 0', body)
        self.assertNotIn('name="health"', body)


if __name__ == "__main__":
    unittest.main()
