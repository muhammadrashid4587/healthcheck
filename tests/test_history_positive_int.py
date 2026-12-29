"""Tests for positive-integer global `history` validation.

0.187.0 hardened the global `interval_seconds` and named the
next step: the other unvalidated numeric config keys (e.g.
`history`) were still taken as-is. `history` becomes the
`maxlen` of each endpoint's deque, so `null` silently meant
unbounded instead of the default 100, zero discarded every
check as it was recorded, `true` kept exactly one, and a
float (including the `Infinity`/`NaN` literals Python's json
parses), a string or a negative only failed later, when the
first check was recorded, as a bare TypeError/ValueError from
deque. 0.188.0 requires the bound, when present, to be a
positive integer; the monitor refuses to start, and a SIGHUP
reload keeps the running config.
"""

import argparse
import json
import math
import os
import tempfile
import unittest

from healthcheck import validate_history as exported
from healthcheck.cli import load_config, reload_config, validate_history
from healthcheck.store import History

BAD = (0, -1, 1.5, 100.0, math.inf, -math.inf, math.nan,
       True, False, "100", None, [100], {"checks": 100})


def _write(directory, cfg):
    path = os.path.join(directory, "config.json")
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(cfg, fh)
    return path


class HistoryPositiveIntTests(unittest.TestCase):
    def test_exported_from_package(self):
        self.assertIs(exported, validate_history)

    def test_valid_values_are_accepted(self):
        for value in (100, 1, 10000):
            with self.subTest(value=value):
                validate_history({"history": value})

    def test_absent_setting_still_passes_and_defaults(self):
        # Absent is the documented default (100), not a
        # malformed figure.
        validate_history({})
        validate_history({"endpoints": []})
        self.assertEqual(History().maxlen, 100)
        with tempfile.TemporaryDirectory() as d:
            cfg = load_config(_write(d, {"endpoints": []}))
        self.assertNotIn("history", cfg)

    def test_bad_values_rejected(self):
        # Explicit null is not the absent/default state: it
        # would hand the deque maxlen=None (unbounded), and
        # zero would discard every check as recorded.
        for value in BAD:
            with self.subTest(value=value):
                with self.assertRaises(ValueError) as ctx:
                    validate_history({"history": value})
                self.assertIn("history", str(ctx.exception))
                self.assertIn("positive integer",
                              str(ctx.exception))

    def test_bad_values_rejected_at_config_load(self):
        # The real path: Python's json parses the
        # Infinity/NaN literals a hand-edited config might
        # carry, so load_config itself must refuse them.
        for value in BAD:
            with self.subTest(value=value):
                with tempfile.TemporaryDirectory() as d:
                    path = _write(d, {
                        "history": value,
                        "endpoints": [{
                            "name": "api", "type": "http",
                            "url": "https://example.com"}]})
                    with self.assertRaises(ValueError):
                        load_config(path)

    def test_valid_config_loads_unchanged(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = load_config(_write(d, {
                "history": 250, "endpoints": []}))
        self.assertEqual(cfg["history"], 250)

    def test_bad_reload_keeps_running_config(self):
        # A bad edit must never take the monitor down: the
        # reload path shares load_config, so a null history
        # bound keeps the current config (identity).
        current = {"history": 100, "endpoints": []}
        with tempfile.TemporaryDirectory() as d:
            path = _write(d, {"history": None, "endpoints": []})
            result = reload_config(
                path, argparse.Namespace(), current)
        self.assertIs(result, current)


if __name__ == "__main__":
    unittest.main()
