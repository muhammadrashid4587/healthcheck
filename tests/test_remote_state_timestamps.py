"""Tests for per-state timestamp validation on remote
read-back (`ApiStatusHistory`).

0.181.0 validated `last_checked_at` / `generated_at` at load
and named the next step: the per-state stamps — the latency
p95/p99, cert-expiry and SLA-breach alerted-at times, the
cert expiry itself, the outage start (`down_since`) and the
last-paged time — were only checked positive. Infinity
passes a positive check and NaN passes every comparison, so
both read back verbatim (and an infinite SLA alerted-at
crashed the month check in `time.localtime`). 0.182.0
requires each to be a finite, positive epoch second, like
the stamps before them; a malformed one reports no state
for that column, exactly as a zero/negative one already
did.
"""

import math
import unittest

from healthcheck.remote import ApiStatusHistory

NOW = 1_700_000_000.0
NON_FINITE = (math.inf, -math.inf, math.nan)


def _remote(ep):
    return ApiStatusHistory({"generated_at": NOW,
                             "endpoints": [ep]})


def _latency_ep(percentile, alerted_at):
    return {
        "name": "api", "status": "UP",
        "latency_percentiles": {"p50": 10.0, "p95": 500.0,
                                "p99": 900.0},
        f"latency_{percentile}_threshold_ms": 400.0,
        f"latency_{percentile}_alert": True,
        f"latency_{percentile}_checks": 3,
        f"latency_{percentile}_alerted_at": alerted_at,
    }


def _cert_ep(expires_at, alerted_at=NOW):
    return {"name": "api", "status": "UP",
            "cert_expires_at": expires_at,
            "cert_expiry_alerted_at": alerted_at}


def _sla_ep(alerted_at):
    return {"name": "api", "status": "UP", "sla_target": 99.0,
            "sla_breach": False, "sla_shortfall_pct": None,
            "sla_breach_alerted_at": alerted_at}


def _down_ep(down_since, last_alerted_at=NOW):
    return {"name": "api", "status": "DOWN",
            "down_since": down_since,
            "consecutive_failures": 3, "alert_threshold": 3,
            "alert_cooldown_s": 300.0,
            "last_alerted_at": last_alerted_at}


class RemoteStateTimestampTests(unittest.TestCase):
    def test_valid_stamps_are_read_back(self):
        for percentile in ("p95", "p99"):
            state = _remote(_latency_ep(percentile, NOW))
            state = getattr(
                state, f"latency_{percentile}_alert_state")("api")
            self.assertEqual(state["alerted_at"], NOW)
        cert = _remote(_cert_ep(NOW + 86400))
        self.assertEqual(
            cert.cert_expiry_alert_state("api")["alerted_at"],
            NOW)
        sla = _remote(_sla_ep(NOW))
        self.assertEqual(
            sla.sla_breach_alert_state("api")["alerted_at"], NOW)
        down = _remote(_down_ep(NOW - 600))
        self.assertEqual(down.down_since("api"), NOW - 600)
        self.assertEqual(
            down.down_alert_state("api")["last_alerted_at"], NOW)

    def test_non_finite_latency_alerted_at_reports_no_state(self):
        for percentile in ("p95", "p99"):
            for value in NON_FINITE:
                with self.subTest(percentile=percentile,
                                  value=value):
                    remote = _remote(_latency_ep(percentile, value))
                    state = getattr(
                        remote,
                        f"latency_{percentile}_alert_state")("api")
                    self.assertIsNone(state)

    def test_non_finite_cert_stamps_report_no_state(self):
        for value in NON_FINITE:
            with self.subTest(field="cert_expires_at",
                              value=value):
                remote = _remote(_cert_ep(value))
                self.assertIsNone(
                    remote.cert_expiry_alert_state("api"))
                self.assertIsNone(remote.cert_expiry("api"))
            with self.subTest(field="cert_expiry_alerted_at",
                              value=value):
                remote = _remote(_cert_ep(NOW + 86400, value))
                self.assertIsNone(
                    remote.cert_expiry_alert_state("api"))

    def test_non_finite_sla_alerted_at_reports_no_state(self):
        # Before 0.182.0 an infinite stamp reached the month
        # check and raised OverflowError out of localtime.
        for value in NON_FINITE:
            with self.subTest(value=value):
                remote = _remote(_sla_ep(value))
                self.assertIsNone(
                    remote.sla_breach_alert_state("api"))

    def test_non_finite_down_stamps_report_no_state(self):
        for value in NON_FINITE:
            with self.subTest(field="down_since", value=value):
                remote = _remote(_down_ep(value))
                self.assertIsNone(remote.down_alert_state("api"))
                self.assertIsNone(remote.down_since("api"))
                self.assertEqual(
                    remote.consecutive_failures("api"), 0)
            with self.subTest(field="last_alerted_at",
                              value=value):
                remote = _remote(_down_ep(NOW - 600, value))
                self.assertIsNone(remote.down_alert_state("api"))


if __name__ == "__main__":
    unittest.main()
