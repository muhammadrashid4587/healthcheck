"""Tests for finite/range validation of the uptime percentages
and `latency_ms` on remote read-back (`ApiStatusHistory`).

0.179.0 validated the `latency_percentiles` dict shape and
named the next step: the uptime percentages and `latency_ms`
were only checked numeric at load, so a snapshot carrying
101% uptime, a negative latency, a bool, or a non-finite
figure (Python's json parses Infinity/NaN) was rendered and
re-served as-is. 0.180.0 validates them at load like their
types always were: uptime a finite percentage in [0, 100],
latency a finite, non-negative number — anything else is
not a snapshot the generating instance emitted, and the
source is rejected whole (fetch renders it empty).
"""

import math
import unittest

from healthcheck.remote import ApiStatusHistory
from healthcheck.server import status_snapshot

NOW = 1_700_000_000.0
UPTIME_KEYS = ("uptime_pct", "uptime_24h_pct", "uptime_7d_pct",
               "uptime_30d_pct")


def _endpoint(name="api", **overrides):
    ep = {
        "name": name, "status": "UP",
        "uptime_pct": 99.5, "uptime_24h_pct": 100.0,
        "uptime_7d_pct": 99.0, "uptime_30d_pct": 98.5,
        "latency_ms": 12.5, "last_checked_at": NOW,
    }
    ep.update(overrides)
    return ep


def _remote(*endpoints):
    if not endpoints:
        endpoints = (_endpoint(),)
    return ApiStatusHistory({"generated_at": NOW,
                             "endpoints": list(endpoints)})


class RemoteUptimeLatencyTests(unittest.TestCase):
    def test_valid_figures_are_read_back(self):
        remote = _remote()
        self.assertEqual(remote.uptime_pct("api"), 99.5)
        self.assertEqual(
            remote.uptime_pct_window("api", 24 * 3600), 100.0)
        self.assertEqual(
            remote.uptime_pct_window("api", 7 * 24 * 3600), 99.0)
        self.assertEqual(
            remote.uptime_pct_window("api", 30 * 24 * 3600), 98.5)
        self.assertEqual(remote.current("api")["latency_ms"], 12.5)
        row = status_snapshot(
            remote, [{"name": "api"}], now=NOW)["endpoints"][0]
        self.assertEqual(row["uptime_pct"], 99.5)
        self.assertEqual(row["latency_ms"], 12.5)

    def test_boundary_and_integer_figures_are_valid(self):
        remote = _remote(_endpoint(
            uptime_pct=0, uptime_24h_pct=100, uptime_7d_pct=0.0,
            uptime_30d_pct=100.0, latency_ms=0))
        self.assertEqual(remote.uptime_pct("api"), 0)
        self.assertEqual(
            remote.uptime_pct_window("api", 24 * 3600), 100)
        self.assertEqual(remote.current("api")["latency_ms"], 0.0)

    def test_null_and_missing_figures_still_pass(self):
        # Explicit null: no data yet. Missing: an older snapshot.
        nulls = _remote(_endpoint(
            **{key: None for key in UPTIME_KEYS}, latency_ms=None))
        self.assertIsNone(nulls.uptime_pct("api"))
        older = _endpoint()
        for key in (*UPTIME_KEYS, "latency_ms"):
            del older[key]
        self.assertIsNone(_remote(older).uptime_pct("api"))

    def test_malformed_uptime_is_rejected(self):
        malformed = (-0.1, 100.1, math.inf, -math.inf, math.nan,
                     True, False, "99.5")
        for key in UPTIME_KEYS:
            for value in malformed:
                with self.subTest(key=key, value=value):
                    with self.assertRaises(ValueError):
                        _remote(_endpoint(**{key: value}))

    def test_malformed_latency_is_rejected(self):
        malformed = (-1.0, math.inf, -math.inf, math.nan,
                     True, False, "12.5")
        for value in malformed:
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    _remote(_endpoint(latency_ms=value))

    def test_one_bad_endpoint_rejects_the_snapshot(self):
        # Core figures are load-validated like their types
        # always were: one endpoint's impossible figure means
        # the payload is not a snapshot this code emitted, so
        # fetch renders the whole source empty.
        with self.assertRaises(ValueError):
            _remote(_endpoint(), _endpoint(
                name="db", uptime_pct=101.0))


if __name__ == "__main__":
    unittest.main()
