"""Tests for validating `latency_percentiles` on remote read-back
(`ApiStatusHistory`).

0.178.0 completed the read-back set and named the next step:
harden the figures that were always read back without
validation — a malformed `latency_percentiles` dict was
returned as-is, so a missing key or a string value crashed
the percentiles column's formatting and a re-served row
carried the malformed dict verbatim. 0.179.0 validates the
dict's shape on read-back, like every field read back since:
exactly {"p50", "p95", "p99"}, finite non-negative numbers,
in order — anything else reports no figures at all.
"""

import math
import unittest

from healthcheck.remote import ApiStatusHistory
from healthcheck.server import latency_percentiles_text, status_snapshot

NOW = 1_700_000_000.0
VALID = {"p50": 11.0, "p95": 20.0, "p99": 30.0}


def _endpoint(name="api", **overrides):
    ep = {
        "name": name, "status": "UP",
        "latency_ms": 12.0, "last_checked_at": NOW,
        "latency_percentiles": dict(VALID),
        "latency_percentiles_checks": 3,
    }
    ep.update(overrides)
    return ep


def _remote(*endpoints):
    if not endpoints:
        endpoints = (_endpoint(),)
    return ApiStatusHistory({"generated_at": NOW,
                             "endpoints": list(endpoints)})


class RemoteLatencyPercentilesTests(unittest.TestCase):
    def test_valid_percentiles_are_read_back(self):
        remote = _remote()
        self.assertEqual(remote.latency_percentiles("api"), VALID)
        self.assertIsNone(remote.latency_percentiles("ghost"))

    def test_integer_zero_and_equal_figures_are_valid(self):
        # A single reading (or several identical ones) yields
        # three equal figures; whole numbers stay as reported.
        remote = _remote(_endpoint(
            latency_percentiles={"p50": 0, "p95": 0, "p99": 0}))
        self.assertEqual(remote.latency_percentiles("api"),
                         {"p50": 0, "p95": 0, "p99": 0})

    def test_returned_dict_is_a_copy(self):
        remote = _remote()
        remote.latency_percentiles("api")["p50"] = 999.0
        self.assertEqual(remote.latency_percentiles("api"), VALID)

    def test_null_and_missing_report_no_figures(self):
        # Explicit null: no readings in the window. Missing:
        # an older snapshot. Both read as no figures.
        self.assertIsNone(_remote(_endpoint(
            latency_percentiles=None)).latency_percentiles("api"))
        older = _endpoint()
        del older["latency_percentiles"]
        self.assertIsNone(_remote(older).latency_percentiles("api"))

    def test_malformed_dicts_report_no_figures(self):
        malformed = (
            "11/20/30", [11.0, 20.0, 30.0], 20.0, True,
            {}, {"p95": 20.0},
            {"p50": 11.0, "p95": 20.0},
            {"p50": 11.0, "p95": 20.0, "p99": 30.0, "p100": 40.0},
            {"p50": 11.0, "p95": 20.0, "max": 30.0},
            {"p50": None, "p95": 20.0, "p99": 30.0},
            {"p50": True, "p95": 20.0, "p99": 30.0},
            {"p50": "11.0", "p95": 20.0, "p99": 30.0},
            {"p50": -1.0, "p95": 20.0, "p99": 30.0},
            {"p50": 11.0, "p95": math.inf, "p99": math.inf},
            {"p50": 11.0, "p95": 20.0, "p99": math.nan},
            # Nearest-rank percentiles of one sample cannot be
            # out of order.
            {"p50": 25.0, "p95": 20.0, "p99": 30.0},
            {"p50": 11.0, "p95": 35.0, "p99": 30.0},
        )
        for value in malformed:
            with self.subTest(value=value):
                remote = _remote(
                    _endpoint(latency_percentiles=value))
                self.assertIsNone(
                    remote.latency_percentiles("api"))

    def test_column_and_reserved_row_show_no_malformed_figures(self):
        remote = _remote(_endpoint(
            latency_percentiles={"p50": "11.0", "p95": 20.0}))
        self.assertEqual(
            latency_percentiles_text(remote, "api", now=NOW), "-")
        row = status_snapshot(
            remote, [{"name": "api"}], now=NOW)["endpoints"][0]
        self.assertIsNone(row["latency_percentiles"])

    def test_column_and_reserved_row_keep_valid_figures(self):
        remote = _remote()
        self.assertEqual(
            latency_percentiles_text(remote, "api", now=NOW),
            "11.0 / 20.0 / 30.0 ms (3 checks)")
        row = status_snapshot(
            remote, [{"name": "api"}], now=NOW)["endpoints"][0]
        self.assertEqual(row["latency_percentiles"], VALID)

    def test_alert_state_is_not_judged_from_a_malformed_dict(self):
        # The p95 figure beside the alert fields comes through
        # the same validated read-back: a dict the generating
        # instance could not have emitted judges no alert,
        # even when its p95 alone looks readable.
        alert = {
            "latency_p95_threshold_ms": 15.0,
            "latency_p95_alert": True,
            "latency_p95_checks": 3,
        }
        valid = _remote(_endpoint(**alert))
        self.assertEqual(
            valid.latency_p95_alert_state("api")["p95_ms"], 20.0)
        for value in ({"p50": 25.0, "p95": 20.0, "p99": 30.0},
                      {"p50": 11.0, "p95": 20.0, "p99": 30.0,
                       "p100": 40.0},
                      {"p95": 20.0}):
            with self.subTest(value=value):
                remote = _remote(_endpoint(
                    latency_percentiles=value, **alert))
                self.assertIsNone(
                    remote.latency_p95_alert_state("api"))


if __name__ == "__main__":
    unittest.main()
