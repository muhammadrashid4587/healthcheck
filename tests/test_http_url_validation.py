"""Tests for http endpoint `url` validation at config load.

0.191.0 validated a tcp endpoint's `host` and named the next
step: an http endpoint's `url` was still only checked for
presence. A malformed URL loaded verbatim and surfaced only
as a failed request on every round — the endpoint sat DOWN
and paged forever for a config typo, indistinguishable from
the service actually being down. 0.192.0 requires an
absolute http:// or https:// URL with a host and, when
given, a port between 1 and 65535 (syntax only, no DNS
lookup or request at load); the monitor refuses to start,
and a SIGHUP reload keeps the running config.
"""

import argparse
import json
import os
import tempfile
import unittest

from healthcheck import validate_http_urls as exported
from healthcheck.cli import load_config, reload_config, validate_http_urls

GOOD = ("http://example.com", "https://example.com",
        "https://example.com/api?ready=1#status",
        "http://localhost:8000/health", "http://127.0.0.1:8080/",
        "https://db-1.internal.example.com.:8443/",
        "http://[::1]/", "https://[2001:db8::1]:8443/health",
        "http://[fe80::1%25eth0]/",
        "https://user:secret@example.com/health",
        "HTTP://EXAMPLE.COM/Path", "https://example.com/a%20b",
        "http://my_host:9000/")

BAD = ("", " ", " https://example.com", "https://example.com ",
       "https://exam ple.com", "https://example.com/\thealth",
       "https://example.com/\nhealth", "https://example.com/\x01",
       "https://example.com/\x7f", "example.com",
       "example.com/health", "//example.com/health",
       "ftp://example.com/health", "http:example.com",
       "http:/example.com", "http://", "http:///health",
       "http://?ready=1", "http://#status", "http://:8080/",
       "http://user@/health", "http://@example.com/health",
       "http://a@b@example.com/health",
       "http://example.com:abc/", "http://example.com:/",
       "http://example.com:0/", "http://example.com:65536/",
       "http://example.com:99999/", "http://example.com:-1/",
       "http://example.com:+80/", "http://example.com:80:90/",
       "http://[::1/health", "http://[example.com]/health",
       "http://::1/health", "http://999.1.1.1/health",
       "http://-bad.example.com/health",
       "http://*.example.com/health",
       "https://example.com\\health",
       "https://example.com/%zz",
       8080, 1.5, True, False, None, ["https://example.com"],
       {"url": "https://example.com"})


def _http(url):
    return {"name": "api", "type": "http", "url": url}


def _write(directory, cfg):
    path = os.path.join(directory, "config.json")
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(cfg, fh)
    return path


class HttpUrlValidationTests(unittest.TestCase):
    def test_exported_from_package(self):
        self.assertIs(exported, validate_http_urls)

    def test_valid_urls_are_accepted(self):
        for value in GOOD:
            with self.subTest(value=value):
                validate_http_urls([_http(value)])

    def test_unresolvable_name_still_loads(self):
        # Syntax only: no DNS lookup or request at config
        # load, so a name that does not resolve (yet) loads
        # and reports DOWN rather than refusing startup.
        validate_http_urls([_http("https://no-such-host.invalid/")])

    def test_tcp_endpoints_are_untouched(self):
        validate_http_urls([{"name": "db", "type": "tcp",
                             "host": "127.0.0.1", "port": 5432}])
        validate_http_urls([])

    def test_bad_urls_rejected(self):
        for value in BAD:
            with self.subTest(value=value):
                with self.assertRaises(ValueError) as ctx:
                    validate_http_urls([_http(value)])
                self.assertIn("'api'", str(ctx.exception))
                self.assertIn("url must be", str(ctx.exception))

    def test_bad_urls_rejected_at_config_load(self):
        for value in BAD:
            with self.subTest(value=value):
                with tempfile.TemporaryDirectory() as d:
                    path = _write(d, {"endpoints": [_http(value)]})
                    with self.assertRaises(ValueError):
                        load_config(path)

    def test_valid_config_loads_unchanged(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = load_config(_write(
                d, {"endpoints": [_http("https://example.com/api")]}))
        self.assertEqual(cfg["endpoints"][0]["url"],
                         "https://example.com/api")

    def test_bad_reload_keeps_running_config(self):
        # A bad edit must never take the monitor down: the
        # reload path shares load_config, so a malformed URL
        # keeps the current config (identity).
        current = {"endpoints": [_http("https://example.com")]}
        with tempfile.TemporaryDirectory() as d:
            path = _write(d, {"endpoints": [_http("example.com")]})
            result = reload_config(
                path, argparse.Namespace(), current)
        self.assertIs(result, current)


if __name__ == "__main__":
    unittest.main()
