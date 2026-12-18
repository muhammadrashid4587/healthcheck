"""Tests for the healthcheck_webhook Prometheus gauge.

Whether an endpoint pages its own webhook URL or falls back to
the global one was config no series carried, so a scrape could
not tell where an endpoint's alerts go without hardcoding a
copy of the config. The gauge is presence alone: never the
URL, host, path, or any token in it, which often carries a
secret.
"""

import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer

from healthcheck.server import (endpoint_has_own_webhook,
                                make_handler, render_metrics)
from healthcheck.store import History

NOW = 1_700_000_000.0
OWN = "https://hooks.example.com/services/T000/B000/secret-token"
OWN_HTTP = "http://127.0.0.1:9999/hook?token=abc123"


class WebhookGaugeTests(unittest.TestCase):
    def test_presence_present_never_checked(self):
        endpoints = [
            {"name": "web", "url": "http://example.com",
             "webhook": OWN},
            {"name": "db", "type": "tcp", "host": "127.0.0.1",
             "port": 5432, "webhook": OWN_HTTP},
            # None declared reads as the true routing 0: fall
            # back to the global webhook / log lines.
            {"name": "plain", "url": "http://example.com"},
            {"name": "none", "webhook": None},
            # Values config load rejects are omitted, never
            # reported as paging anywhere or echoed.
            {"name": "empty", "webhook": ""},
            {"name": "ftp", "webhook": "ftp://example.com/x"},
            {"name": "bare", "webhook": "hooks.example.com/x"},
            {"name": "num", "webhook": 1},
            {"name": "flag", "webhook": True},
            {"name": "obj", "webhook": {"url": OWN}}]
        metrics = render_metrics(History(), endpoints, now=NOW)
        self.assertIn("# HELP healthcheck_webhook ", metrics)
        self.assertIn("# TYPE healthcheck_webhook gauge",
                      metrics)
        # Config, not a reading: present even never checked.
        self.assertIn('healthcheck_webhook{name="web"} 1',
                      metrics)
        self.assertIn('healthcheck_webhook{name="db"} 1',
                      metrics)
        for name in ("plain", "none"):
            self.assertIn(
                f'healthcheck_webhook{{name="{name}"}} 0',
                metrics)
        for name in ("empty", "ftp", "bare", "num", "flag",
                     "obj"):
            self.assertNotIn(
                f'healthcheck_webhook{{name="{name}"', metrics)
        # Only the presence is emitted — never the URL, host,
        # path, or token.
        for leaked in (OWN, OWN_HTTP, "hooks.example.com",
                       "secret-token", "abc123", "9999",
                       "/services/", "ftp://"):
            self.assertNotIn(leaked, metrics)

    def test_presence_helper(self):
        self.assertEqual(
            endpoint_has_own_webhook({"webhook": OWN}), 1)
        self.assertEqual(
            endpoint_has_own_webhook({"webhook": OWN_HTTP}), 1)
        self.assertEqual(endpoint_has_own_webhook({}), 0)
        self.assertEqual(
            endpoint_has_own_webhook({"webhook": None}), 0)
        for bad in ("", "ftp://example.com/x", "example.com",
                    1, True, [OWN], {"url": OWN}):
            self.assertIsNone(
                endpoint_has_own_webhook({"webhook": bad}))

    def test_label_values_escaped(self):
        endpoints = [{"name": 'w"eb', "webhook": OWN}]
        metrics = render_metrics(History(), endpoints, now=NOW)
        self.assertIn(
            'healthcheck_webhook{name="w\\"eb"} 1', metrics)
        self.assertNotIn("secret-token", metrics)

    def test_scoped_metrics_serve_only_named_endpoint(self):
        endpoints = [
            {"name": "web", "url": "http://example.com",
             "webhook": OWN},
            {"name": "db", "type": "tcp", "host": "127.0.0.1",
             "port": 5432}]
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
        self.assertIn('healthcheck_webhook{name="db"} 0', body)
        self.assertNotIn('name="web"', body)
        self.assertNotIn("secret-token", body)


if __name__ == "__main__":
    unittest.main()
