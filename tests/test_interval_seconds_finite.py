"""Tests for finite global `interval_seconds` validation.

0.186.0 hardened the per-endpoint check interval and latency
budget and named the next step: the global `interval_seconds`
was still not validated at config load at all. Python's json
parses the `Infinity`/`NaN` literals, Infinity passes a
positive check while NaN passes every comparison, so either
loaded verbatim as an interval the scheduler could never
sleep until (and a zero, negative, string, bool or null
loaded just as freely). 0.187.0 requires the global interval,
when present, to be finite and positive; the monitor refuses
to start, and a SIGHUP reload keeps the running config.
"""

import argparse
import json
import math
import os
import tempfile
import unittest

from healthcheck import validate_interval_seconds as exported
from healthcheck.cli import (endpoint_interval, load_config,
                             reload_config,
                             validate_interval_seconds)

NON_FINITE = (math.inf, -math.inf, math.nan)


def _write(directory, cfg):
    path = os.path.join(directory, "config.json")
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(cfg, fh)
    return path


class IntervalSecondsFiniteTests(unittest.TestCase):
    def test_exported_from_package(self):
        self.assertIs(exported, validate_interval_seconds)

    def test_valid_values_are_accepted(self):
        for value in (30, 1, 0.05, 12.5):
            with self.subTest(value=value):
                validate_interval_seconds(
                    {"interval_seconds": value})

    def test_absent_setting_still_passes_and_defaults(self):
        # Absent is the documented default (30), not a
        # malformed figure.
        validate_interval_seconds({})
        validate_interval_seconds({"endpoints": []})
        self.assertEqual(
            endpoint_interval({}, {"name": "api"}), 30)
        with tempfile.TemporaryDirectory() as d:
            cfg = load_config(_write(d, {"endpoints": []}))
        self.assertNotIn("interval_seconds", cfg)

    def test_non_finite_values_rejected(self):
        for value in NON_FINITE:
            with self.subTest(value=value):
                with self.assertRaises(ValueError) as ctx:
                    validate_interval_seconds(
                        {"interval_seconds": value})
                self.assertIn("interval_seconds",
                              str(ctx.exception))
                self.assertIn("finite", str(ctx.exception))

    def test_zero_negative_and_wrong_types_rejected(self):
        # The global interval was not validated at all before,
        # so these loaded verbatim too; an explicit null is
        # not the absent/default state (cfg.get would hand
        # the scheduler None, not 30).
        for value in (0, -1, -0.5, True, False, "30", None,
                      [30], {"seconds": 30}):
            with self.subTest(value=value):
                with self.assertRaises(ValueError) as ctx:
                    validate_interval_seconds(
                        {"interval_seconds": value})
                self.assertIn("interval_seconds",
                              str(ctx.exception))

    def test_non_finite_rejected_at_config_load(self):
        # The real path: Python's json parses the
        # Infinity/NaN literals a hand-edited config might
        # carry, so load_config itself must refuse them.
        for value in NON_FINITE + (0, "30", None):
            with self.subTest(value=value):
                with tempfile.TemporaryDirectory() as d:
                    path = _write(d, {
                        "interval_seconds": value,
                        "endpoints": [{
                            "name": "api", "type": "http",
                            "url": "https://example.com"}]})
                    with self.assertRaises(ValueError):
                        load_config(path)

    def test_valid_config_loads_unchanged(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = load_config(_write(d, {
                "interval_seconds": 45, "endpoints": []}))
        self.assertEqual(cfg["interval_seconds"], 45)

    def test_bad_reload_keeps_running_config(self):
        # A bad edit must never take the monitor down: the
        # reload path shares load_config, so a non-finite
        # global interval keeps the current config (identity).
        current = {"interval_seconds": 30, "endpoints": []}
        with tempfile.TemporaryDirectory() as d:
            path = _write(d, {"interval_seconds": math.inf,
                              "endpoints": []})
            result = reload_config(
                path, argparse.Namespace(), current)
        self.assertIs(result, current)


if __name__ == "__main__":
    unittest.main()
