"""Tests for the healthcheck_headers Prometheus gauge.

Which extra request headers an endpoint sends was config no
series carried, so a scrape could not tell an authenticated
check from a bare one without hardcoding a copy of the config.
Header names are not numbers, so — like healthcheck_method —
they ride in a label on an info-style gauge, one series per
header. Values are often secrets and must never be emitted.
"""

import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer

from healthcheck.server import make_handler, render_metrics, status_snapshot
from healthcheck.store import History

NOW = 1_700_000_000.0


class HeadersGaugeTests(unittest.TestCase):
    def test_one_series_per_header_name_sorted(self):
        endpoints = [
            {"name": "web",
             "headers": {"X-Api-Key": "s3cr3t-key",
                         "Authorization": "Bearer s3cr3t-token"}},
            {"name": "plain"},
            {"name": "none", "headers": None},
            {"name": "empty", "headers": {}},
            {"name": "db", "type": "tcp",
             "host": "127.0.0.1", "port": 5432}]
        metrics = render_metrics(History(), endpoints, now=NOW)
        self.assertIn("# HELP healthcheck_headers ", metrics)
        self.assertIn("# TYPE healthcheck_headers gauge", metrics)
        # Config, not a reading: present even never checked,
        # one series per header, in sorted name order.
        auth = 'healthcheck_headers{name="web",' \
               'header="Authorization"} 1'
        key = 'healthcheck_headers{name="web",' \
              'header="X-Api-Key"} 1'
        self.assertIn(auth, metrics)
        self.assertIn(key, metrics)
        self.assertLess(metrics.index(auth), metrics.index(key))
        # No headers configured: omitted, like the API's null —
        # there is no header to name.
        for name in ("plain", "none", "empty", "db"):
            self.assertNotIn(
                f'healthcheck_headers{{name="{name}"', metrics)

    def test_values_never_emitted(self):
        endpoints = [{"name": "web",
                      "headers": {"Authorization":
                                  "Bearer s3cr3t-token",
                                  "X-Api-Key": "s3cr3t-key"}}]
        metrics = render_metrics(History(), endpoints, now=NOW)
        self.assertNotIn("s3cr3t-token", metrics)
        self.assertNotIn("s3cr3t-key", metrics)
        self.assertNotIn("Bearer", metrics)

    def test_agrees_with_api_status(self):
        endpoints = [{"name": "web",
                      "headers": {"X-Api-Key": "k",
                                  "Authorization": "Bearer t"}},
                     {"name": "plain"}]
        snap = status_snapshot(History(), endpoints, now=NOW)
        by_name = {ep["name"]: ep for ep in snap["endpoints"]}
        self.assertEqual(by_name["web"]["headers"],
                         ["Authorization", "X-Api-Key"])
        self.assertIsNone(by_name["plain"]["headers"])
        metrics = render_metrics(History(), endpoints, now=NOW)
        for header in by_name["web"]["headers"]:
            self.assertIn(
                f'healthcheck_headers{{name="web",'
                f'header="{header}"}} 1', metrics)
        self.assertNotIn('healthcheck_headers{name="plain"',
                         metrics)

    def test_label_values_escaped(self):
        endpoints = [{"name": 'w"eb',
                      "headers": {'X-\\Odd"': "v"}}]
        metrics = render_metrics(History(), endpoints, now=NOW)
        self.assertIn(
            'healthcheck_headers{name="w\\"eb",'
            'header="X-\\\\Odd\\""} 1', metrics)

    def test_scoped_metrics_serve_only_named_endpoint(self):
        endpoints = [{"name": "web", "type": "http",
                      "url": "http://example.com",
                      "headers": {"Authorization": "Bearer t"}},
                     {"name": "api", "type": "http",
                      "url": "http://example.com",
                      "headers": {"X-Api-Key": "k"}}]
        server = ThreadingHTTPServer(
            ("127.0.0.1", 0), make_handler(History(), endpoints))
        port = server.server_address[1]
        threading.Thread(target=server.serve_forever,
                         daemon=True).start()
        try:
            with urllib.request.urlopen(
                    f"http://127.0.0.1:{port}"
                    "/metrics?endpoint=web") as resp:
                body = resp.read().decode("utf-8")
        finally:
            server.shutdown()
            server.server_close()
        self.assertIn(
            'healthcheck_headers{name="web",'
            'header="Authorization"} 1', body)
        self.assertNotIn('name="api"', body)
        self.assertNotIn("Bearer t", body)


if __name__ == "__main__":
    unittest.main()
