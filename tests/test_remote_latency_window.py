"""Tests for reading `latency_p95_window_hours` back in a remote
snapshot (`ApiStatusHistory`).

0.177.0 read `last_error` back and named the latency window as
the remaining reported field a remote snapshot did not read
back: its percentiles and p95/p99 alerts were judged over that
window, but a re-served row, the latency snapshot rows and the
window gauge all showed the local default a bare endpoint reads
as. 0.178.0 reads it back, so those surfaces keep the window
they were scraped with. An older snapshot without the field, or
a malformed one, falls back to the local default. This
completes the read-back set: every field `GET /api/status`
reports is now read back or derived from fields that are.
"""

import copy
import math
import unittest

from healthcheck.checker import CheckResult
from healthcheck.remote import ApiStatusHistory
from healthcheck.server import (endpoint_p95_window_hours,
                                latency_p95_snapshot,
                                latency_p99_snapshot,
                                render_metrics, status_snapshot)
from healthcheck.store import History

NOW = 1_700_000_000.0


def _endpoint(name="api", **overrides):
    ep = {
        "name": name, "status": "UP",
        "latency_ms": 12.0, "last_checked_at": NOW,
        "latency_p95_window_hours": 1,
    }
    ep.update(overrides)
    return ep


def _remote(*endpoints, generated_at=NOW):
    if not endpoints:
        endpoints = (
            _endpoint(),
            _endpoint("db", latency_p95_window_hours=0.5),
            _endpoint("steady", latency_p95_window_hours=24),
        )
    return ApiStatusHistory({"generated_at": generated_at,
                             "endpoints": list(endpoints)})


class RemoteLatencyWindowTests(unittest.TestCase):
    def test_reported_window_is_read_back(self):
        remote = _remote()
        self.assertEqual(
            remote.latency_window_state("api"),
            {"latency_p95_window_hours": 1})
        # Fractions read back as-is, like a configured window.
        self.assertEqual(
            remote.latency_window_state("db"),
            {"latency_p95_window_hours": 0.5})
        self.assertIsNone(remote.latency_window_state("ghost"))

    def test_reported_window_beats_the_local_default(self):
        # The figures were judged over the reported window, so
        # it wins over whatever default the re-serving instance
        # is configured with — but a caller naming its own
        # per-endpoint window wins over the reported one.
        remote = _remote()
        self.assertEqual(
            endpoint_p95_window_hours({"name": "api"}, 48,
                                      history=remote), 1)
        self.assertEqual(
            endpoint_p95_window_hours(
                {"name": "api", "latency_p95_window_hours": 6},
                48, history=remote), 6)
        # No history, no reported window: the default, as before.
        self.assertEqual(
            endpoint_p95_window_hours({"name": "api"}, 48), 48)

    def test_older_snapshot_reports_no_state(self):
        older = _endpoint()
        del older["latency_p95_window_hours"]
        remote = _remote(older)
        self.assertIsNone(remote.latency_window_state("api"))
        self.assertEqual(
            endpoint_p95_window_hours({"name": "api"}, 48,
                                      history=remote), 48)

    def test_malformed_snapshots_report_no_state(self):
        # The generating instance always emits the effective
        # window as a positive number, so null is malformed
        # here, not a reported state.
        for value in (None, True, "1", 0, -1, math.inf, math.nan,
                      [1]):
            with self.subTest(value=value):
                remote = _remote(
                    _endpoint(latency_p95_window_hours=value))
                self.assertIsNone(
                    remote.latency_window_state("api"))
                self.assertEqual(
                    endpoint_p95_window_hours(
                        {"name": "api"}, 24, history=remote), 24)

    def test_reserved_row_keeps_the_window(self):
        remote = _remote()
        rows = {row["name"]: row for row in status_snapshot(
            remote, [{"name": "api"}, {"name": "db"},
                     {"name": "steady"}], now=NOW,
            latency_p95_window_hours=48)["endpoints"]}
        self.assertEqual(rows["api"]["latency_p95_window_hours"], 1)
        self.assertEqual(rows["db"]["latency_p95_window_hours"], 0.5)
        self.assertEqual(
            rows["steady"]["latency_p95_window_hours"], 24)

    def test_latency_snapshot_rows_and_gauge_keep_it(self):
        remote = _remote()
        for snapshot in (latency_p95_snapshot, latency_p99_snapshot):
            rows = {row["name"]: row for row in snapshot(
                remote, [{"name": "api"}, {"name": "db"}],
                now=NOW, window_hours=48)["endpoints"]}
            self.assertEqual(rows["api"]["window_hours"], 1)
            self.assertEqual(rows["db"]["window_hours"], 0.5)
            # An explicit per-call window still wins over the
            # reported one, as it wins over a per-endpoint
            # override.
            rows = {row["name"]: row for row in snapshot(
                remote, [{"name": "api"}], now=NOW,
                window_hours=48,
                uniform_window_hours=6)["endpoints"]}
            self.assertEqual(rows["api"]["window_hours"], 6)
        metrics = render_metrics(
            remote, [{"name": "api"}, {"name": "db"}], now=NOW,
            latency_p95_window_hours=48)
        self.assertIn(
            'healthcheck_latency_p95_window_hours{name="api"} 1',
            metrics)
        self.assertIn(
            'healthcheck_latency_p95_window_hours{name="db"} 0.5',
            metrics)

    def test_local_history_has_no_reported_state(self):
        hist = History()
        hist.record(CheckResult(name="api", ok=True,
                                latency_ms=10.0, checked_at=NOW))
        self.assertIsNone(hist.latency_window_state("api"))
        self.assertEqual(
            endpoint_p95_window_hours({"name": "api"}, 48,
                                      history=hist), 48)

    def test_round_trip_through_a_generated_snapshot(self):
        # A payload this code generated reads back whole — a
        # per-endpoint override, an endpoint on the configured
        # default, a fractional override — and a re-served row
        # keeps the window it was scraped with even under a
        # different local default.
        hist = History()
        for name in ("api", "db", "steady"):
            hist.record(CheckResult(name=name, ok=True,
                                    latency_ms=10.0,
                                    checked_at=NOW - 60))
        endpoints = [
            {"name": "api", "latency_p95_window_hours": 1},
            {"name": "db"},
            {"name": "steady", "latency_p95_window_hours": 0.5},
        ]
        payload = status_snapshot(
            hist, endpoints, now=NOW, latency_p95_window_hours=48)
        remote = ApiStatusHistory(copy.deepcopy(payload))
        for row in payload["endpoints"]:
            state = remote.latency_window_state(row["name"])
            self.assertIsNotNone(state, row["name"])
            self.assertEqual(
                state["latency_p95_window_hours"],
                row["latency_p95_window_hours"], row["name"])
        bare = [{"name": ep["name"]} for ep in endpoints]
        after = status_snapshot(remote, bare, now=NOW,
                                latency_p95_window_hours=24)
        for before, row in zip(payload["endpoints"],
                               after["endpoints"]):
            self.assertEqual(
                row["latency_p95_window_hours"],
                before["latency_p95_window_hours"],
                before["name"])


if __name__ == "__main__":
    unittest.main()
