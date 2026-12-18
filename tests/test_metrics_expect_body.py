"""Tests for the healthcheck_expect_body Prometheus gauge.

Whether an endpoint asserts on its response body or judges the
status alone was config no series carried, so a scrape could
not tell a body-checked endpoint from a status-only one
without hardcoding a copy of the config. The gauge is presence
alone: never the substring or the pattern, either of which can
carry a token or other secret.
"""

import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer

from healthcheck.server import (endpoint_has_body_assertion,
                                make_handler, render_metrics)
from healthcheck.store import History

NOW = 1_700_000_000.0
SUBSTRING = "s3cr3t-body-token"
PATTERN = r"version-\d+-hidden-token"


class ExpectBodyGaugeTests(unittest.TestCase):
    def test_presence_present_never_checked(self):
        endpoints = [
            {"name": "web", "url": "http://example.com",
             "expect_body": SUBSTRING},
            # A regex alone asserts on the body just as a
            # substring does, so it reads 1 too.
            {"name": "regex", "url": "http://example.com",
             "expect_body_regex": PATTERN},
            {"name": "both", "url": "http://example.com",
             "expect_body": SUBSTRING,
             "expect_body_regex": PATTERN},
            # Neither declared reads as the true 0: the check
            # judges the status alone. TCP reads 0 too.
            {"name": "plain", "url": "http://example.com"},
            {"name": "db", "type": "tcp", "host": "127.0.0.1",
             "port": 5432},
            # An empty substring/pattern is satisfied by every
            # body, so it asserts nothing and reads 0.
            {"name": "empty", "expect_body": ""},
            {"name": "emptyregex", "expect_body_regex": ""},
            # Declarations config load rejects are omitted,
            # never reported as body-checked or echoed.
            {"name": "null", "expect_body": None},
            {"name": "num", "expect_body": 1},
            {"name": "flag", "expect_body": True},
            {"name": "obj", "expect_body": {"x": SUBSTRING}},
            {"name": "badregex", "expect_body_regex": "("},
            {"name": "tcpbody", "type": "tcp",
             "expect_body": SUBSTRING},
            {"name": "headbody", "method": "HEAD",
             "expect_body": SUBSTRING},
            {"name": "unknown", "type": "udp",
             "expect_body": SUBSTRING}]
        metrics = render_metrics(History(), endpoints, now=NOW)
        self.assertIn("# HELP healthcheck_expect_body ", metrics)
        self.assertIn("# TYPE healthcheck_expect_body gauge",
                      metrics)
        # Config, not a reading: present even never checked.
        for name in ("web", "regex", "both"):
            self.assertIn(
                f'healthcheck_expect_body{{name="{name}"}} 1',
                metrics)
        for name in ("plain", "db", "empty", "emptyregex"):
            self.assertIn(
                f'healthcheck_expect_body{{name="{name}"}} 0',
                metrics)
        for name in ("null", "num", "flag", "obj", "badregex",
                     "tcpbody", "headbody", "unknown"):
            self.assertNotIn(
                f'healthcheck_expect_body{{name="{name}"',
                metrics)
        # Only the presence is emitted — never the substring
        # or the pattern.
        for leaked in (SUBSTRING, PATTERN, "s3cr3t",
                       "hidden-token", r"version-\d+"):
            self.assertNotIn(leaked, metrics)

    def test_presence_helper(self):
        self.assertEqual(
            endpoint_has_body_assertion(
                {"expect_body": SUBSTRING}), 1)
        self.assertEqual(
            endpoint_has_body_assertion(
                {"expect_body_regex": PATTERN}), 1)
        self.assertEqual(
            endpoint_has_body_assertion(
                {"expect_body": "", "expect_body_regex": "ok"}),
            1)
        self.assertEqual(endpoint_has_body_assertion({}), 0)
        self.assertEqual(
            endpoint_has_body_assertion({"type": "tcp"}), 0)
        self.assertEqual(
            endpoint_has_body_assertion({"expect_body": ""}), 0)
        self.assertEqual(
            endpoint_has_body_assertion(
                {"expect_body_regex": ""}), 0)
        for bad in ({"expect_body": None},
                    {"expect_body": 1},
                    {"expect_body": True},
                    {"expect_body": [SUBSTRING]},
                    {"expect_body_regex": "("},
                    {"expect_body": "ok",
                     "expect_body_regex": "("},
                    {"type": "tcp", "expect_body": "ok"},
                    {"method": "HEAD", "expect_body": "ok"},
                    {"method": "head",
                     "expect_body_regex": "ok"}):
            self.assertIsNone(endpoint_has_body_assertion(bad))

    def test_label_values_escaped(self):
        endpoints = [{"name": 'w"eb', "expect_body": SUBSTRING}]
        metrics = render_metrics(History(), endpoints, now=NOW)
        self.assertIn(
            'healthcheck_expect_body{name="w\\"eb"} 1', metrics)
        self.assertNotIn(SUBSTRING, metrics)

    def test_scoped_metrics_serve_only_named_endpoint(self):
        endpoints = [
            {"name": "web", "url": "http://example.com",
             "expect_body": SUBSTRING},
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
        self.assertIn(
            'healthcheck_expect_body{name="db"} 0', body)
        self.assertNotIn('name="web"', body)
        self.assertNotIn(SUBSTRING, body)


if __name__ == "__main__":
    unittest.main()
