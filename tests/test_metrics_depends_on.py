"""Tests for the healthcheck_depends_on Prometheus gauge.

healthcheck_skipped says a dependency was not UP, but not
which one: which endpoint each endpoint depends on was config
no series carried, so a scrape could not tell which
dependency to blame without hardcoding a copy of the config.
"""

import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer

from healthcheck.checker import CheckResult
from healthcheck.server import make_handler, render_metrics, status_snapshot
from healthcheck.store import History

NOW = 1_700_000_000.0


class DependsOnGaugeTests(unittest.TestCase):
    def test_present_only_with_dependency(self):
        endpoints = [{"name": "api", "depends_on": "db"},
                     {"name": "db"},
                     {"name": "web", "depends_on": None},
                     {"name": "job", "depends_on": ""}]
        metrics = render_metrics(History(), endpoints, now=NOW)
        self.assertIn("# HELP healthcheck_depends_on ", metrics)
        self.assertIn("# TYPE healthcheck_depends_on gauge", metrics)
        # Config, not a reading: present even never checked.
        self.assertIn(
            'healthcheck_depends_on{name="api",depends_on="db"} 1',
            metrics)
        # No dependency declared: omitted, like the API's null —
        # an empty label would read as a dependency.
        self.assertNotIn('healthcheck_depends_on{name="db"', metrics)
        self.assertNotIn('healthcheck_depends_on{name="web"', metrics)
        self.assertNotIn('healthcheck_depends_on{name="job"', metrics)

    def test_names_dependency_to_blame_for_skip(self):
        hist = History()
        hist.record(CheckResult(name="db", ok=False, latency_ms=5.0,
                                checked_at=NOW))
        hist.record(CheckResult(name="api", ok=False, latency_ms=0.0,
                                skipped=True, checked_at=NOW))
        endpoints = [{"name": "api", "depends_on": "db"},
                     {"name": "db"}]
        metrics = render_metrics(hist, endpoints, now=NOW)
        self.assertIn('healthcheck_skipped{name="api"} 1', metrics)
        self.assertIn(
            'healthcheck_depends_on{name="api",depends_on="db"} 1',
            metrics)

    def test_agrees_with_api_status(self):
        endpoints = [{"name": "api", "depends_on": "db"},
                     {"name": "db"}]
        snap = status_snapshot(History(), endpoints, now=NOW)
        by_name = {ep["name"]: ep for ep in snap["endpoints"]}
        self.assertEqual(by_name["api"]["depends_on"], "db")
        self.assertIsNone(by_name["db"]["depends_on"])
        metrics = render_metrics(History(), endpoints, now=NOW)
        self.assertIn(
            'healthcheck_depends_on{name="api",depends_on="db"} 1',
            metrics)
        self.assertNotIn('healthcheck_depends_on{name="db"', metrics)

    def test_label_values_escaped(self):
        endpoints = [{"name": 'a"pi', "depends_on": 'd\\b'}]
        metrics = render_metrics(History(), endpoints, now=NOW)
        self.assertIn(
            'healthcheck_depends_on{name="a\\"pi",'
            'depends_on="d\\\\b"} 1', metrics)

    def test_scoped_metrics_serve_only_named_endpoint(self):
        endpoints = [{"name": "api", "type": "http",
                      "url": "http://example.com",
                      "depends_on": "db"},
                     {"name": "health", "type": "http",
                      "url": "http://example.com",
                      "depends_on": "api"}]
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
            'healthcheck_depends_on{name="api",depends_on="db"} 1',
            body)
        self.assertNotIn('name="health"', body)


if __name__ == "__main__":
    unittest.main()
