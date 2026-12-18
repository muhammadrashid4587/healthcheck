"""Tests for the healthcheck_method Prometheus gauge.

Which HTTP method an endpoint is checked with was config no
series carried, so a scrape could not tell a HEAD check (no
body ever read) from a GET one without hardcoding a copy of
the config. The method is not a number, so — like
healthcheck_depends_on — it rides in a label on an
info-style gauge that is 1 when a method is configured.
"""

import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer

from healthcheck.server import make_handler, render_metrics, status_snapshot
from healthcheck.store import History

NOW = 1_700_000_000.0


class MethodGaugeTests(unittest.TestCase):
    def test_present_only_with_configured_method(self):
        endpoints = [{"name": "web", "method": "HEAD"},
                     {"name": "api", "method": "POST"},
                     # An explicitly configured GET is config the
                     # API reports, so it renders too.
                     {"name": "plain", "method": "GET"},
                     {"name": "default"},
                     {"name": "none", "method": None},
                     {"name": "empty", "method": ""},
                     {"name": "db", "type": "tcp",
                      "host": "127.0.0.1", "port": 5432}]
        metrics = render_metrics(History(), endpoints, now=NOW)
        self.assertIn("# HELP healthcheck_method ", metrics)
        self.assertIn("# TYPE healthcheck_method gauge", metrics)
        # Config, not a reading: present even never checked.
        self.assertIn(
            'healthcheck_method{name="web",method="HEAD"} 1',
            metrics)
        self.assertIn(
            'healthcheck_method{name="api",method="POST"} 1',
            metrics)
        self.assertIn(
            'healthcheck_method{name="plain",method="GET"} 1',
            metrics)
        # No method configured: omitted, like the API's null —
        # the endpoint uses the default GET (or, for TCP, has
        # no method at all), and an invented method="GET"
        # label would claim a setting nobody configured.
        self.assertNotIn('healthcheck_method{name="default"', metrics)
        self.assertNotIn('healthcheck_method{name="none"', metrics)
        self.assertNotIn('healthcheck_method{name="empty"', metrics)
        self.assertNotIn('healthcheck_method{name="db"', metrics)

    def test_agrees_with_api_status(self):
        endpoints = [{"name": "web", "method": "HEAD"},
                     {"name": "plain"}]
        snap = status_snapshot(History(), endpoints, now=NOW)
        by_name = {ep["name"]: ep for ep in snap["endpoints"]}
        self.assertEqual(by_name["web"]["method"], "HEAD")
        self.assertIsNone(by_name["plain"]["method"])
        metrics = render_metrics(History(), endpoints, now=NOW)
        self.assertIn(
            'healthcheck_method{name="web",method="HEAD"} 1',
            metrics)
        self.assertNotIn('healthcheck_method{name="plain"', metrics)

    def test_label_values_escaped(self):
        endpoints = [{"name": 'w"eb', "method": 'HE\\AD'}]
        metrics = render_metrics(History(), endpoints, now=NOW)
        self.assertIn(
            'healthcheck_method{name="w\\"eb",'
            'method="HE\\\\AD"} 1', metrics)

    def test_scoped_metrics_serve_only_named_endpoint(self):
        endpoints = [{"name": "web", "type": "http",
                      "url": "http://example.com",
                      "method": "HEAD"},
                     {"name": "api", "type": "http",
                      "url": "http://example.com",
                      "method": "POST"}]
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
            'healthcheck_method{name="web",method="HEAD"} 1',
            body)
        self.assertNotIn('name="api"', body)


if __name__ == "__main__":
    unittest.main()
