"""Tests for tcp endpoint `host` validation at config load.

0.190.0 wired and validated the per-endpoint `timeout` and
named the next step: a tcp endpoint's `host` was still only
checked for presence. A malformed host loaded verbatim and
surfaced only as a failed connect on every round — the
endpoint sat DOWN and paged forever for a config typo,
indistinguishable from the service actually being down.
0.191.0 requires a bare hostname or IP address (syntax only,
no DNS lookup at load); the monitor refuses to start, and a
SIGHUP reload keeps the running config.
"""

import argparse
import json
import os
import tempfile
import unittest

from healthcheck import validate_tcp_hosts as exported
from healthcheck.cli import load_config, reload_config, validate_tcp_hosts

GOOD = ("127.0.0.1", "0.0.0.0", "255.255.255.255", "localhost",
        "db.internal", "db-1.example.com", "example.com.",
        "my_host", "::1", "2001:db8::1", "fe80::1%eth0")

BAD = ("", " ", " db.internal", "db.internal ", "db internal",
       "db\tinternal", "https://db.internal", "db.internal:5432",
       "db.internal/path", "user@db.internal", "[::1]",
       "999.1.1.1", "1.2.3", "1.2.3.4.5", "010.0.0.1",
       ".db.internal", "db..internal", "-db.internal",
       "db-.internal", "db_internal!", "*.example.com",
       "fe80::1%", "not:an:ipv6", "a" * 64 + ".example.com",
       127001, 1.5, True, False, None, ["db.internal"],
       {"host": "db.internal"})


def _tcp(host):
    return {"name": "db", "type": "tcp", "host": host, "port": 5432}


def _write(directory, cfg):
    path = os.path.join(directory, "config.json")
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(cfg, fh)
    return path


class TcpHostValidationTests(unittest.TestCase):
    def test_exported_from_package(self):
        self.assertIs(exported, validate_tcp_hosts)

    def test_valid_hosts_are_accepted(self):
        for value in GOOD:
            with self.subTest(value=value):
                validate_tcp_hosts([_tcp(value)])

    def test_unresolvable_name_still_loads(self):
        # Syntax only: no DNS lookup at config load, so a name
        # that does not resolve (yet) loads and reports DOWN
        # rather than refusing startup.
        validate_tcp_hosts([_tcp("no-such-host.invalid")])

    def test_http_endpoints_are_untouched(self):
        validate_tcp_hosts([{"name": "api", "type": "http",
                             "url": "https://example.com"}])
        validate_tcp_hosts([])

    def test_bad_hosts_rejected(self):
        for value in BAD:
            with self.subTest(value=value):
                with self.assertRaises(ValueError) as ctx:
                    validate_tcp_hosts([_tcp(value)])
                self.assertIn("'db'", str(ctx.exception))
                self.assertIn("host must be", str(ctx.exception))

    def test_bad_hosts_rejected_at_config_load(self):
        for value in BAD:
            with self.subTest(value=value):
                with tempfile.TemporaryDirectory() as d:
                    path = _write(d, {"endpoints": [_tcp(value)]})
                    with self.assertRaises(ValueError):
                        load_config(path)

    def test_valid_config_loads_unchanged(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = load_config(
                _write(d, {"endpoints": [_tcp("db.internal")]}))
        self.assertEqual(cfg["endpoints"][0]["host"], "db.internal")

    def test_bad_reload_keeps_running_config(self):
        # A bad edit must never take the monitor down: the
        # reload path shares load_config, so a malformed host
        # keeps the current config (identity).
        current = {"endpoints": [_tcp("db.internal")]}
        with tempfile.TemporaryDirectory() as d:
            path = _write(d, {"endpoints": [_tcp("db.internal:5432")]})
            result = reload_config(
                path, argparse.Namespace(), current)
        self.assertIs(result, current)


if __name__ == "__main__":
    unittest.main()
