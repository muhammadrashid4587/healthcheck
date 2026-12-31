"""Tests for the per-endpoint `timeout` key: wired + validated.

0.189.0 hardened the tcp `port` and named the next step: the
per-endpoint `timeout` key shown in the example config was
still not read at all — every check used the fixed 5-second
timeout whatever the operator configured, so a slow endpoint
could not be given longer and a hung one could not be cut off
sooner. 0.190.0 wires it: an endpoint's own `timeout` bounds
its check (either type), endpoints without one keep the
5-second default, and a malformed value (zero, negative, a
float Infinity/NaN, a string, a bool or null) is refused at
config load; a SIGHUP reload keeps the running config.
"""

import argparse
import json
import math
import os
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from healthcheck import endpoint_timeout as exported_timeout
from healthcheck import validate_endpoint_timeouts as exported
from healthcheck.cli import (check_all, endpoint_timeout, load_config,
                             reload_config, validate_endpoint_timeouts)
from healthcheck.store import History

BAD = (0, -1, -0.5, math.inf, -math.inf, math.nan, True, False,
       "5", "fast", None, [5], {"seconds": 5})


def _http(timeout_marker):
    ep = {"name": "api", "type": "http",
          "url": "https://example.com"}
    if timeout_marker is not ...:
        ep["timeout"] = timeout_marker
    return ep


def _tcp(timeout):
    return {"name": "db", "type": "tcp", "host": "127.0.0.1",
            "port": 5432, "timeout": timeout}


def _write(directory, cfg):
    path = os.path.join(directory, "config.json")
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(cfg, fh)
    return path


class _SlowHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        time.sleep(1.0)
        body = b"ok"
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except ConnectionError:
            pass  # the short-timeout client already hung up

    def log_message(self, *args):
        pass


class EndpointTimeoutTests(unittest.TestCase):
    def test_exported_from_package(self):
        self.assertIs(exported, validate_endpoint_timeouts)
        self.assertIs(exported_timeout, endpoint_timeout)

    def test_valid_timeouts_are_accepted(self):
        for value in (1, 5, 0.5, 2.5, 60):
            with self.subTest(value=value):
                validate_endpoint_timeouts([_http(value)])
                validate_endpoint_timeouts([_tcp(value)])

    def test_absent_timeout_is_untouched(self):
        validate_endpoint_timeouts([_http(...)])
        validate_endpoint_timeouts([])
        self.assertEqual(endpoint_timeout(_http(...)), 5.0)
        self.assertEqual(endpoint_timeout(_http(...), 9.0), 9.0)
        self.assertEqual(endpoint_timeout(_http(2.5), 9.0), 2.5)

    def test_bad_timeouts_rejected(self):
        for value in BAD:
            with self.subTest(value=value):
                with self.assertRaises(ValueError) as ctx:
                    validate_endpoint_timeouts([_http(value)])
                self.assertIn("'api'", str(ctx.exception))
                self.assertIn("timeout", str(ctx.exception))
                self.assertIn("finite positive",
                              str(ctx.exception))

    def test_bad_timeouts_rejected_at_config_load(self):
        # The real path: Python's json parses the
        # Infinity/NaN literals a hand-edited config might
        # carry, so load_config itself must refuse them.
        for value in BAD:
            with self.subTest(value=value):
                with tempfile.TemporaryDirectory() as d:
                    path = _write(d, {"endpoints": [_tcp(value)]})
                    with self.assertRaises(ValueError):
                        load_config(path)

    def test_valid_config_loads_unchanged(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = load_config(_write(d, {"endpoints": [_tcp(2.5)]}))
        self.assertEqual(cfg["endpoints"][0]["timeout"], 2.5)

    def test_bad_reload_keeps_running_config(self):
        # A bad edit must never take the monitor down: the
        # reload path shares load_config, so a malformed
        # timeout keeps the current config (identity).
        current = {"endpoints": [_tcp(5)]}
        with tempfile.TemporaryDirectory() as d:
            path = _write(d, {"endpoints": [_tcp(0)]})
            result = reload_config(
                path, argparse.Namespace(), current)
        self.assertIs(result, current)

    def test_endpoint_timeout_bounds_the_check(self):
        # Wiring, not just validation: a 1-second endpoint
        # with a 0.05-second timeout is DOWN, while the same
        # endpoint without its own timeout (5-second default)
        # answers UP.
        server = ThreadingHTTPServer(("127.0.0.1", 0), _SlowHandler)
        thread = threading.Thread(target=server.serve_forever,
                                  daemon=True)
        thread.start()
        try:
            url = f"http://127.0.0.1:{server.server_address[1]}/"
            slow = {"name": "slow", "type": "http", "url": url,
                    "timeout": 0.05}
            patient = {"name": "patient", "type": "http",
                       "url": url}
            results = check_all([slow, patient], History(),
                                retry=False)
        finally:
            server.shutdown()
            server.server_close()
        self.assertFalse(results["slow"].ok)
        self.assertTrue(results["patient"].ok)


if __name__ == "__main__":
    unittest.main()
