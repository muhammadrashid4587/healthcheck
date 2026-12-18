"""Tests for the healthcheck_type Prometheus gauge.

Whether an endpoint is checked over HTTP or TCP was config no
series carried, so a scrape could not tell a bare TCP connect
from an HTTP check without hardcoding a copy of the config.
The kind is not a number, so — like healthcheck_method — it
rides in a label on an info-style gauge that is 1 for every
endpoint whose type is a known check kind.
"""

import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer

from healthcheck.server import (endpoint_type, make_handler,
                                render_metrics, status_snapshot)
from healthcheck.store import History

NOW = 1_700_000_000.0


class TypeGaugeTests(unittest.TestCase):
    def test_http_and_tcp_present_never_checked(self):
        endpoints = [
            {"name": "web", "type": "http",
             "url": "http://example.com/?token=s3cr3t"},
            {"name": "db", "type": "tcp",
             "host": "db.internal", "port": 5432},
            # No type set: the checker dispatches it as http,
            # so the gauge says http too.
            {"name": "plain", "url": "http://example.com"},
            {"name": "none", "type": None},
            {"name": "empty", "type": ""},
            # A type the checker would reject as unknown is
            # never echoed into a label.
            {"name": "odd", "type": "udp"},
            {"name": "shouty", "type": "HTTP"}]
        metrics = render_metrics(History(), endpoints, now=NOW)
        self.assertIn("# HELP healthcheck_type ", metrics)
        self.assertIn("# TYPE healthcheck_type gauge", metrics)
        # Config, not a reading: present even never checked.
        self.assertIn(
            'healthcheck_type{name="web",type="http"} 1', metrics)
        self.assertIn(
            'healthcheck_type{name="db",type="tcp"} 1', metrics)
        self.assertIn(
            'healthcheck_type{name="plain",type="http"} 1',
            metrics)
        for name in ("none", "empty", "odd", "shouty"):
            self.assertNotIn(
                f'healthcheck_type{{name="{name}"', metrics)
        # Only the kind is emitted — never where it is checked.
        self.assertNotIn("s3cr3t", metrics)
        self.assertNotIn("db.internal", metrics)
        self.assertNotIn("5432", metrics)

    def test_endpoint_type_helper(self):
        self.assertEqual(endpoint_type({"type": "http"}), "http")
        self.assertEqual(endpoint_type({"type": "tcp"}), "tcp")
        self.assertEqual(endpoint_type({}), "http")
        self.assertIsNone(endpoint_type({"type": None}))
        self.assertIsNone(endpoint_type({"type": ""}))
        self.assertIsNone(endpoint_type({"type": "udp"}))
        self.assertIsNone(endpoint_type({"type": 42}))

    def test_agrees_with_api_status(self):
        endpoints = [{"name": "web", "type": "http",
                      "url": "http://example.com"},
                     {"name": "db", "type": "tcp",
                      "host": "127.0.0.1", "port": 5432},
                     {"name": "plain",
                      "url": "http://example.com"},
                     {"name": "odd", "type": "udp"}]
        snap = status_snapshot(History(), endpoints, now=NOW)
        by_name = {ep["name"]: ep for ep in snap["endpoints"]}
        self.assertEqual(by_name["web"]["type"], "http")
        self.assertEqual(by_name["db"]["type"], "tcp")
        self.assertEqual(by_name["plain"]["type"], "http")
        self.assertIsNone(by_name["odd"]["type"])
        metrics = render_metrics(History(), endpoints, now=NOW)
        for name in ("web", "db", "plain"):
            self.assertIn(
                f'healthcheck_type{{name="{name}",'
                f'type="{by_name[name]["type"]}"}} 1', metrics)
        self.assertNotIn('healthcheck_type{name="odd"', metrics)

    def test_label_values_escaped(self):
        endpoints = [{"name": 'w"eb', "type": "tcp",
                      "host": "127.0.0.1", "port": 1}]
        metrics = render_metrics(History(), endpoints, now=NOW)
        self.assertIn(
            'healthcheck_type{name="w\\"eb",type="tcp"} 1',
            metrics)

    def test_scoped_metrics_serve_only_named_endpoint(self):
        endpoints = [{"name": "web", "type": "http",
                      "url": "http://example.com"},
                     {"name": "db", "type": "tcp",
                      "host": "127.0.0.1", "port": 5432}]
        server = ThreadingHTTPServer(
            ("127.0.0.1", 0), make_handler(History(), endpoints))
        port = server.server_address[1]
        threading.Thread(target=server.serve_forever,
                         daemon=True).start()
        try:
            with urllib.request.urlopen(
                    f"http://127.0.0.1:{port}"
                    "/metrics?endpoint=db") as resp:
                body = resp.read().decode("utf-8")
        finally:
            server.shutdown()
            server.server_close()
        self.assertIn(
            'healthcheck_type{name="db",type="tcp"} 1', body)
        self.assertNotIn('name="web"', body)


if __name__ == "__main__":
    unittest.main()
