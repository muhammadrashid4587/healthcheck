"""Tests for finite check-interval / max-latency validation.

0.185.0 hardened the per-state numeric flag parsers and named
the next step: the remaining numeric flag parsers
(`--check-interval`, `--max-latency`) and their config-load
validators (`check_interval_s`, `max_latency_ms`) were only
checked positive. `float()` parses `inf`, `Infinity` and `nan`
(and an overflowing literal like `1e999` becomes inf), and
Python's json parses the `Infinity`/`NaN` literals, Infinity
passes a positive check and NaN passes every comparison, so
either loaded verbatim as an interval the monitor could never
schedule or a budget it could never judge. 0.186.0 requires
each to be finite and positive, at config load and on the
command line alike; the monitor refuses to start, exactly as
it already did for a zero/negative one.
"""

import argparse
import json
import math
import os
import tempfile
import unittest

from healthcheck.cli import (apply_check_interval_overrides,
                             apply_max_latency_overrides,
                             load_config, parse_check_interval,
                             parse_max_latency,
                             validate_check_intervals,
                             validate_latency_budgets)

PARSERS = (
    ("--check-interval", parse_check_interval),
    ("--max-latency", parse_max_latency),
)

VALIDATORS = (
    (validate_check_intervals, "check_interval_s"),
    (validate_latency_budgets, "max_latency_ms"),
)

NON_FINITE_FLAGS = ("inf", "-inf", "Infinity", "-Infinity",
                    "nan", "NaN", "1e999")
NON_FINITE = (math.inf, -math.inf, math.nan)


def _http(**extra):
    ep = {"name": "api", "type": "http",
          "url": "https://example.com"}
    ep.update(extra)
    return ep


class CheckIntervalMaxLatencyFiniteTests(unittest.TestCase):
    def test_valid_values_are_accepted(self):
        for flag, parse in PARSERS:
            with self.subTest(flag=flag):
                self.assertEqual(parse("api=500"), ("api", 500.0))
                self.assertEqual(parse("api=12.5"), ("api", 12.5))
        for validate, key in VALIDATORS:
            with self.subTest(key=key):
                validate([_http(**{key: 60})])
                validate([_http(**{key: 2.5})])

    def test_absent_and_null_settings_still_pass(self):
        # No setting (or an explicit null) is the documented
        # "not configured" state, not a malformed figure.
        for validate, key in VALIDATORS:
            with self.subTest(key=key):
                validate([_http(), _http(**{key: None})])

    def test_non_finite_flag_values_rejected(self):
        for flag, parse in PARSERS:
            for value in NON_FINITE_FLAGS:
                with self.subTest(flag=flag, value=value):
                    with self.assertRaises(ValueError) as ctx:
                        parse(f"api={value}")
                    self.assertIn(flag, str(ctx.exception))
                    self.assertIn("finite", str(ctx.exception))

    def test_non_finite_config_values_rejected(self):
        for validate, key in VALIDATORS:
            for value in NON_FINITE:
                with self.subTest(key=key, value=value):
                    with self.assertRaises(ValueError) as ctx:
                        validate([_http(**{key: value})])
                    self.assertIn(key, str(ctx.exception))

    def test_zero_and_negative_still_rejected(self):
        for flag, parse in PARSERS:
            for value in ("0", "-1", "-0.5"):
                with self.subTest(flag=flag, value=value):
                    with self.assertRaises(ValueError):
                        parse(f"api={value}")
        for validate, key in VALIDATORS:
            for value in (0, -1, -0.5, True, "60"):
                with self.subTest(key=key, value=value):
                    with self.assertRaises(ValueError):
                        validate([_http(**{key: value})])

    def test_non_finite_flag_does_not_override_config(self):
        # The real path: applying the flag must refuse rather
        # than write a non-finite setting over the configured
        # one.
        cases = (
            (apply_check_interval_overrides, "check_interval",
             "check_interval_s", 60),
            (apply_max_latency_overrides, "max_latency",
             "max_latency_ms", 500),
        )
        for apply_overrides, attr, key, configured in cases:
            for value in ("inf", "nan"):
                with self.subTest(attr=attr, value=value):
                    cfg = {"endpoints": [
                        {"name": "api", key: configured}]}
                    args = argparse.Namespace(
                        **{attr: [f"api={value}"]})
                    with self.assertRaises(ValueError):
                        apply_overrides(cfg, args)
                    self.assertEqual(
                        cfg["endpoints"][0][key], configured)

    def test_non_finite_rejected_at_config_load(self):
        # The real path: Python's json parses the Infinity/NaN
        # literals a hand-edited config might carry, so each
        # setting must be refused by load_config itself.
        cases = [
            {"endpoints": [_http(check_interval_s=math.inf)]},
            {"endpoints": [_http(check_interval_s=math.nan)]},
            {"endpoints": [_http(max_latency_ms=math.inf)]},
            {"endpoints": [_http(max_latency_ms=math.nan)]},
        ]
        for cfg in cases:
            with self.subTest(cfg=repr(cfg)):
                with tempfile.TemporaryDirectory() as d:
                    path = os.path.join(d, "config.json")
                    with open(path, "w", encoding="utf-8") as fh:
                        json.dump(cfg, fh)
                    with self.assertRaises(ValueError):
                        load_config(path)


if __name__ == "__main__":
    unittest.main()
