"""Tests for tcp endpoint `port` validation at config load.

0.188.0 hardened the global `history` and named the next step:
the other unvalidated numeric config keys (e.g. a tcp
endpoint's `port`) were still taken as-is. Only the port's
presence was checked, so a malformed port loaded verbatim and
surfaced only as a failed connect on every round — the
endpoint sat DOWN and paged forever for a config typo,
indistinguishable from the service actually being down.
0.189.0 requires the port to be an integer between 1 and
65535; the monitor refuses to start, and a SIGHUP reload
keeps the running config.
"""

import argparse
import json
import math
import os
import tempfile
import unittest

from healthcheck import validate_tcp_ports as exported
from healthcheck.cli import load_config, reload_config, validate_tcp_ports

BAD = (0, -1, 65536, 70000, 5432.0, 1.5, math.inf, -math.inf,
       math.nan, True, False, "5432", "http", None, [5432],
       {"port": 5432})


def _tcp(port):
    return {"name": "db", "type": "tcp", "host": "127.0.0.1",
            "port": port}


def _write(directory, cfg):
    path = os.path.join(directory, "config.json")
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(cfg, fh)
    return path


class TcpPortValidationTests(unittest.TestCase):
    def test_exported_from_package(self):
        self.assertIs(exported, validate_tcp_ports)

    def test_valid_ports_are_accepted(self):
        for value in (1, 22, 5432, 65535):
            with self.subTest(value=value):
                validate_tcp_ports([_tcp(value)])

    def test_http_endpoints_are_untouched(self):
        # An http endpoint has no port key to validate; its
        # absence is not a malformed tcp port.
        validate_tcp_ports([{"name": "api", "type": "http",
                             "url": "https://example.com"}])
        validate_tcp_ports([])

    def test_bad_ports_rejected(self):
        for value in BAD:
            with self.subTest(value=value):
                with self.assertRaises(ValueError) as ctx:
                    validate_tcp_ports([_tcp(value)])
                self.assertIn("'db'", str(ctx.exception))
                self.assertIn("port", str(ctx.exception))
                self.assertIn("between 1 and 65535",
                              str(ctx.exception))

    def test_bad_ports_rejected_at_config_load(self):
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
            cfg = load_config(_write(d, {"endpoints": [_tcp(5432)]}))
        self.assertEqual(cfg["endpoints"][0]["port"], 5432)

    def test_bad_reload_keeps_running_config(self):
        # A bad edit must never take the monitor down: the
        # reload path shares load_config, so an out-of-range
        # port keeps the current config (identity).
        current = {"endpoints": [_tcp(5432)]}
        with tempfile.TemporaryDirectory() as d:
            path = _write(d, {"endpoints": [_tcp(70000)]})
            result = reload_config(
                path, argparse.Namespace(), current)
        self.assertIs(result, current)


if __name__ == "__main__":
    unittest.main()
