"""Tests for per-state numeric-setting validation at config load.

0.183.0 validated these settings on remote read-back and named
the next step: the config-load validators for the same settings
— the latency p95/p99 thresholds, the cert-expiry warning window
and the re-page cooldown (per-endpoint and global) — were only
checked positive. Infinity passes a positive check and NaN
passes every comparison, and Python's json parses both literals,
so a config carrying either loaded verbatim as a threshold,
window or cooldown the monitor could never judge or wait out.
0.184.0 requires each to be finite and positive at load, like
the remote read-back before it; the monitor refuses to start,
exactly as it already did for a zero/negative one.
"""

import json
import math
import os
import tempfile
import unittest

from healthcheck.cli import (load_config, validate_alert_cooldowns,
                             validate_cert_expiry_warnings,
                             validate_latency_p95_thresholds,
                             validate_latency_p99_thresholds)

NON_FINITE = (math.inf, -math.inf, math.nan)


def _http(**extra):
    ep = {"name": "api", "type": "http",
          "url": "https://example.com"}
    ep.update(extra)
    return ep


class ConfigStateSettingTests(unittest.TestCase):
    def test_valid_settings_are_accepted(self):
        validate_latency_p95_thresholds(
            [_http(latency_p95_threshold_ms=500)])
        validate_latency_p99_thresholds(
            [_http(latency_p99_threshold_ms=12.5)])
        validate_cert_expiry_warnings(
            [_http(cert_expiry_warn_days=30)])
        validate_alert_cooldowns(
            {"alert_cooldown_s": 600,
             "endpoints": [_http(alert_cooldown_s=300)]})

    def test_absent_and_null_settings_still_pass(self):
        # No setting (or an explicit null) is the documented
        # "not configured" state, not a malformed figure.
        validate_latency_p95_thresholds(
            [_http(), _http(latency_p95_threshold_ms=None)])
        validate_latency_p99_thresholds(
            [_http(), _http(latency_p99_threshold_ms=None)])
        validate_cert_expiry_warnings(
            [_http(), _http(cert_expiry_warn_days=None)])
        validate_alert_cooldowns(
            {"alert_cooldown_s": None,
             "endpoints": [_http(), _http(alert_cooldown_s=None)]})

    def test_non_finite_latency_thresholds_rejected(self):
        for validate, key in (
                (validate_latency_p95_thresholds,
                 "latency_p95_threshold_ms"),
                (validate_latency_p99_thresholds,
                 "latency_p99_threshold_ms")):
            for value in NON_FINITE:
                with self.subTest(key=key, value=value):
                    with self.assertRaises(ValueError) as ctx:
                        validate([_http(**{key: value})])
                    self.assertIn(key, str(ctx.exception))

    def test_non_finite_warn_days_rejected(self):
        for value in NON_FINITE:
            with self.subTest(value=value):
                with self.assertRaises(ValueError) as ctx:
                    validate_cert_expiry_warnings(
                        [_http(cert_expiry_warn_days=value)])
                self.assertIn("cert_expiry_warn_days",
                              str(ctx.exception))

    def test_non_finite_cooldown_rejected(self):
        for value in NON_FINITE:
            with self.subTest(value=value):
                with self.assertRaises(ValueError) as ctx:
                    validate_alert_cooldowns(
                        {"endpoints": [
                            _http(alert_cooldown_s=value)]})
                self.assertIn("alert_cooldown_s",
                              str(ctx.exception))
                with self.assertRaises(ValueError) as ctx:
                    validate_alert_cooldowns(
                        {"alert_cooldown_s": value,
                         "endpoints": [_http()]})
                self.assertIn("alert_cooldown_s",
                              str(ctx.exception))

    def test_non_finite_rejected_at_config_load(self):
        # The real path: Python's json parses the Infinity/NaN
        # literals a hand-edited config might carry, so each
        # setting must be refused by load_config itself.
        cases = [
            {"endpoints": [_http(latency_p95_threshold_ms=math.inf)]},
            {"endpoints": [_http(latency_p99_threshold_ms=math.nan)]},
            {"endpoints": [_http(cert_expiry_warn_days=math.inf)]},
            {"endpoints": [_http(alert_cooldown_s=math.nan)]},
            {"alert_cooldown_s": math.inf, "endpoints": [_http()]},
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
