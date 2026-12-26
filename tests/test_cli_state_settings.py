"""Tests for finite/positive CLI flag parsers for per-state settings.

0.184.0 validated the latency p95/p99 thresholds and the re-page
cooldown at config load and named the next step: the CLI flag
parsers for the same settings (`--latency-p95-threshold`,
`--latency-p99-threshold`, `--alert-cooldown`) were only checked
positive. `float()` parses `inf`, `Infinity` and `nan` (and an
overflowing literal like `1e999` becomes inf), Infinity passes a
positive check and NaN passes every comparison, so either loaded
verbatim as a threshold or cooldown the monitor could never judge
or wait out. 0.185.0 requires each flag value to be finite and
positive, like the config-load validators before it; the flag is
refused with a clear error, exactly as a zero/negative one
already was.
"""

import argparse
import unittest

from healthcheck.cli import (apply_alert_cooldown_overrides,
                             apply_latency_p95_threshold_overrides,
                             apply_latency_p99_threshold_overrides,
                             parse_alert_cooldown,
                             parse_latency_p95_threshold,
                             parse_latency_p99_threshold)

PARSERS = (
    ("--alert-cooldown", parse_alert_cooldown),
    ("--latency-p95-threshold", parse_latency_p95_threshold),
    ("--latency-p99-threshold", parse_latency_p99_threshold),
)

NON_FINITE = ("inf", "-inf", "Infinity", "-Infinity", "nan",
              "NaN", "1e999")


class CliStateSettingParserTests(unittest.TestCase):
    def test_valid_values_are_accepted(self):
        for flag, parse in PARSERS:
            with self.subTest(flag=flag):
                self.assertEqual(parse("api=500"), ("api", 500.0))
                self.assertEqual(parse("api=12.5"), ("api", 12.5))

    def test_non_finite_values_rejected(self):
        for flag, parse in PARSERS:
            for value in NON_FINITE:
                with self.subTest(flag=flag, value=value):
                    with self.assertRaises(ValueError) as ctx:
                        parse(f"api={value}")
                    self.assertIn(flag, str(ctx.exception))
                    self.assertIn("finite", str(ctx.exception))

    def test_zero_and_negative_still_rejected(self):
        for flag, parse in PARSERS:
            for value in ("0", "-1", "-0.5"):
                with self.subTest(flag=flag, value=value):
                    with self.assertRaises(ValueError):
                        parse(f"api={value}")

    def test_non_finite_flag_does_not_override_config(self):
        # The real path: applying the flag must refuse rather than
        # write a non-finite setting over the configured one.
        cases = (
            (apply_alert_cooldown_overrides, "alert_cooldown",
             "alert_cooldown_s", 60),
            (apply_latency_p95_threshold_overrides,
             "latency_p95_threshold", "latency_p95_threshold_ms",
             500),
            (apply_latency_p99_threshold_overrides,
             "latency_p99_threshold", "latency_p99_threshold_ms",
             1500),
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


if __name__ == "__main__":
    unittest.main()
