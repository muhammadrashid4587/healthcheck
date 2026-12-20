"""Tests for per-state numeric-setting validation on remote
read-back (`ApiStatusHistory`).

0.182.0 validated the per-state stamps and named the next
step: the numeric settings beside them — the latency p95/p99
thresholds, the cert-expiry warning window and the re-page
cooldown — were only checked positive. Infinity passes a
positive check and NaN passes every comparison, so both read
back verbatim and rendered / re-served as a threshold, window
or cooldown no generating instance could have configured.
0.183.0 requires each to be finite and positive, like the
stamps before them; a malformed one reports no state for
that column, exactly as a zero/negative one already did.
"""

import math
import unittest

from healthcheck.remote import ApiStatusHistory

NOW = 1_700_000_000.0
NON_FINITE = (math.inf, -math.inf, math.nan)


def _remote(ep):
    return ApiStatusHistory({"generated_at": NOW,
                             "endpoints": [ep]})


def _latency_ep(percentile, threshold):
    return {
        "name": "api", "status": "UP",
        "latency_percentiles": {"p50": 10.0, "p95": 500.0,
                                "p99": 900.0},
        f"latency_{percentile}_threshold_ms": threshold,
        f"latency_{percentile}_alert": False,
        f"latency_{percentile}_checks": 3,
    }


def _cert_ep(warn_days):
    return {"name": "api", "status": "UP",
            "cert_expires_at": NOW + 86400,
            "cert_expiry_warn_days": warn_days}


def _down_ep(cooldown):
    return {"name": "api", "status": "DOWN",
            "down_since": NOW - 600,
            "consecutive_failures": 3, "alert_threshold": 3,
            "alert_cooldown_s": cooldown}


class RemoteStateSettingTests(unittest.TestCase):
    def test_valid_settings_are_read_back(self):
        for percentile in ("p95", "p99"):
            remote = _remote(_latency_ep(percentile, 1000.0))
            state = getattr(
                remote,
                f"latency_{percentile}_alert_state")("api")
            self.assertEqual(state["threshold_ms"], 1000.0)
        cert = _remote(_cert_ep(30))
        self.assertEqual(
            cert.cert_expiry_alert_state("api")["warn_days"], 30)
        down = _remote(_down_ep(300.0))
        self.assertEqual(
            down.down_alert_state("api")["alert_cooldown_s"],
            300.0)

    def test_null_settings_still_read_back(self):
        # An explicit null is a reported state (no threshold /
        # no warning window reported / never re-pages), not a
        # malformed figure.
        for percentile in ("p95", "p99"):
            remote = _remote(_latency_ep(percentile, None))
            state = getattr(
                remote,
                f"latency_{percentile}_alert_state")("api")
            self.assertIsNone(state["threshold_ms"])
        cert = _remote(_cert_ep(None))
        self.assertIsNone(
            cert.cert_expiry_alert_state("api")["warn_days"])
        down = _remote(_down_ep(None))
        self.assertIsNone(
            down.down_alert_state("api")["alert_cooldown_s"])

    def test_non_finite_latency_threshold_reports_no_state(self):
        for percentile in ("p95", "p99"):
            for value in NON_FINITE:
                with self.subTest(percentile=percentile,
                                  value=value):
                    remote = _remote(
                        _latency_ep(percentile, value))
                    state = getattr(
                        remote,
                        f"latency_{percentile}_alert_state")("api")
                    self.assertIsNone(state)

    def test_non_finite_warn_days_reports_no_state(self):
        for value in NON_FINITE:
            with self.subTest(value=value):
                remote = _remote(_cert_ep(value))
                self.assertIsNone(
                    remote.cert_expiry_alert_state("api"))
                self.assertIsNone(remote.cert_expiry("api"))

    def test_non_finite_cooldown_reports_no_state(self):
        for value in NON_FINITE:
            with self.subTest(value=value):
                remote = _remote(_down_ep(value))
                self.assertIsNone(remote.down_alert_state("api"))
                self.assertIsNone(remote.down_since("api"))
                self.assertEqual(
                    remote.consecutive_failures("api"), 0)


if __name__ == "__main__":
    unittest.main()
