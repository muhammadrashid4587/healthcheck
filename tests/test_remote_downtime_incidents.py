"""Tests for reading the downtime / incident aggregates back in
a remote snapshot (`ApiStatusHistory`).

0.175.0 read the endpoint `type` back, but a remote source's
Downtime column still showed "-" and its incident list "No
incidents recorded." — its history has no per-check records —
though the payload carried `downtime_24h_seconds` /
`downtime_7d_seconds` / `downtime_30d_seconds`,
`recent_incidents` and `duration_histogram` all along.
0.176.0 reads those aggregates back, so the column, the list,
a re-served row and the downtime gauges keep the figures they
were scraped with. An older snapshot without the fields, or a
malformed or self-contradictory one, falls back to "-" / no
incidents; the incident total is exact below the payload's
cap of 5 and unknown (gauge omitted) at it.
"""

import copy
import math
import unittest

from healthcheck.checker import CheckResult
from healthcheck.remote import ApiStatusHistory
from healthcheck.server import (downtime_snapshot,
                                incidents_snapshot, render_metrics,
                                status_snapshot)
from healthcheck.statuspage import render_status_page
from healthcheck.store import History

NOW = 1_700_000_000.0
BUCKETS = History.DURATION_HISTOGRAM_BUCKETS


def _histogram(counts):
    return [{"label": label, "min_s": low, "max_s": high,
             "count": count}
            for (label, low, high), count in zip(BUCKETS, counts)]


def _incident(start, end, checks=2):
    ongoing = end is None
    return {"start": start, "end": end, "checks": checks,
            "ongoing": ongoing,
            "duration_s": (NOW - start) if ongoing
            else float(end - start)}


def _endpoint(name="api", **overrides):
    ep = {
        "name": name, "status": "UP",
        "latency_ms": 12.0, "last_checked_at": NOW,
        "downtime_24h_seconds": 600.0,
        "downtime_7d_seconds": 2400.0,
        "downtime_30d_seconds": 2400.0,
        "recent_incidents": [
            _incident(NOW - 3600, NOW - 3000, checks=3),
            _incident(NOW - 90000, NOW - 88200),
        ],
        "duration_histogram": _histogram([0, 0, 1, 1, 0, 0, 0]),
    }
    ep.update(overrides)
    return ep


def _down_endpoint():
    return _endpoint(
        "db", status="DOWN",
        downtime_24h_seconds=1800.0,
        downtime_7d_seconds=1800.0,
        downtime_30d_seconds=1800.0,
        recent_incidents=[
            _incident(NOW - 1200, None, checks=4),
            _incident(NOW - 7200, NOW - 6600),
        ])


def _quiet_endpoint():
    return _endpoint(
        "quiet", downtime_24h_seconds=0.0,
        downtime_7d_seconds=0.0, downtime_30d_seconds=0.0,
        recent_incidents=[],
        duration_histogram=_histogram([0] * 7))


def _remote(*endpoints, generated_at=NOW):
    if not endpoints:
        endpoints = (_endpoint(), _down_endpoint(),
                     _quiet_endpoint())
    return ApiStatusHistory({"generated_at": generated_at,
                             "endpoints": list(endpoints)})


class RemoteDowntimeIncidentTests(unittest.TestCase):
    def test_reported_aggregates_are_read_back(self):
        remote = _remote()
        state = remote.downtime_incident_state("api")
        self.assertEqual(state["downtime_24h_seconds"], 600.0)
        self.assertEqual(state["downtime_7d_seconds"], 2400.0)
        self.assertEqual(state["downtime_30d_seconds"], 2400.0)
        self.assertEqual(len(state["recent_incidents"]), 2)
        self.assertEqual(
            [b["count"] for b in state["duration_histogram"]],
            [0, 0, 1, 1, 0, 0, 0])
        self.assertIsNone(remote.downtime_incident_state("ghost"))

    def test_downtime_windows_answer_as_reported(self):
        remote = _remote()
        self.assertEqual(
            remote.downtime_seconds_window("api", 24 * 3600), 600.0)
        self.assertEqual(
            remote.downtime_seconds_window("api", 7 * 24 * 3600),
            2400.0)
        self.assertEqual(
            remote.downtime_seconds_window(
                "db", 30 * 24 * 3600, now=NOW + 99999), 1800.0)
        self.assertEqual(
            remote.downtime_seconds_window("quiet", 30 * 24 * 3600),
            0.0)
        # A window the snapshot does not carry cannot be judged.
        self.assertEqual(
            remote.downtime_seconds_window("api", 3600), 0.0)
        self.assertEqual(
            remote.downtime_seconds_window("ghost", 24 * 3600), 0.0)

    def test_recent_incidents_and_histogram_agree_at_any_limit(self):
        remote = _remote()
        incidents = remote.recent_incidents("db", now=NOW + 99999)
        self.assertEqual(len(incidents), 2)
        self.assertTrue(incidents[0]["ongoing"])
        # Duration as reported at scrape time, not accrued to now.
        self.assertEqual(incidents[0]["duration_s"], 1200.0)
        self.assertEqual(
            len(remote.recent_incidents("api", limit=1)), 1)
        self.assertEqual(
            len(remote.recent_incidents("api", limit=None)), 2)
        self.assertEqual(
            [b["count"] for b in
             remote.incident_duration_histogram("api", limit=5)],
            [0, 0, 1, 1, 0, 0, 0])
        self.assertEqual(
            [b["count"] for b in
             remote.incident_duration_histogram("api", limit=None)],
            [0, 0, 1, 1, 0, 0, 0])
        # Sliced to one incident, the histogram buckets that one.
        self.assertEqual(
            [b["count"] for b in
             remote.incident_duration_histogram("api", limit=1)],
            [0, 0, 1, 0, 0, 0, 0])
        # Copies: mutating a returned incident changes nothing.
        incidents[0]["checks"] = 99
        self.assertEqual(
            remote.recent_incidents("db")[0]["checks"], 4)

    def test_incidents_total_exact_below_cap_unknown_at_it(self):
        remote = _remote()
        self.assertEqual(remote.incidents_total("api"), 2)
        self.assertEqual(remote.incidents_total("quiet"), 0)
        capped = _endpoint(
            "busy",
            recent_incidents=[
                _incident(NOW - (i + 1) * 7200,
                          NOW - (i + 1) * 7200 + 600)
                for i in range(5)],
            duration_histogram=_histogram([0, 0, 5, 0, 0, 0, 0]),
            downtime_24h_seconds=3000.0,
            downtime_7d_seconds=3000.0,
            downtime_30d_seconds=3000.0)
        self.assertIsNone(_remote(capped).incidents_total("busy"))

    def test_older_snapshot_reports_no_state(self):
        older = _endpoint()
        for key in ("downtime_24h_seconds", "downtime_7d_seconds",
                    "downtime_30d_seconds", "recent_incidents",
                    "duration_histogram"):
            del older[key]
        remote = _remote(older)
        self.assertIsNone(remote.downtime_incident_state("api"))
        self.assertEqual(
            remote.downtime_seconds_window("api", 30 * 24 * 3600),
            0.0)
        self.assertEqual(remote.recent_incidents("api"), [])
        self.assertEqual(
            [b["count"] for b in
             remote.incident_duration_histogram("api")], [0] * 7)
        self.assertEqual(remote.incidents_total("api"), 0)

    def test_malformed_snapshots_report_no_state(self):
        def mutated(**changes):
            ep = _endpoint()
            ep.update(changes)
            return ep

        bad_incidents = [
            "not-a-list",
            [_incident(NOW - (i + 1) * 7200,
                       NOW - (i + 1) * 7200 + 600)
             for i in range(6)],  # past the payload's cap
            [{"start": NOW - 600}],  # missing fields
            [dict(_incident(NOW - 3600, NOW - 3000), checks=0)],
            [dict(_incident(NOW - 3600, NOW - 3000), checks=True)],
            [dict(_incident(NOW - 3600, NOW - 3000),
                  ongoing=True)],  # end beside ongoing
            [dict(_incident(NOW - 3600, None),
                  ongoing=False)],  # no end, not ongoing
            [dict(_incident(NOW - 3600, NOW - 3000),
                  duration_s=1.0)],  # duration disagrees
            [_incident(NOW - 3000, NOW - 3600)],  # end before start
            # Older incident still running / overlapping / out
            # of order.
            [_incident(NOW - 3600, NOW - 3000),
             _incident(NOW - 90000, None)],
            [_incident(NOW - 3600, NOW - 3000),
             _incident(NOW - 3300, NOW - 3200)],
        ]
        cases = [
            mutated(downtime_24h_seconds=-1.0),
            mutated(downtime_24h_seconds=90000.0),  # past window
            mutated(downtime_7d_seconds=100.0),  # shrinks
            mutated(downtime_30d_seconds=True),
            mutated(downtime_24h_seconds=math.inf),
            mutated(downtime_24h_seconds=math.nan),
            mutated(duration_histogram="not-a-list"),
            mutated(duration_histogram=_histogram([0] * 6)),
            mutated(duration_histogram=_histogram(
                [0, 0, 2, 0, 0, 0, 0])),  # wrong buckets
            mutated(duration_histogram=[
                dict(b, label="bogus")
                for b in _histogram([0, 0, 1, 1, 0, 0, 0])]),
            # Downtime beside no incidents.
            _endpoint("api", recent_incidents=[],
                      duration_histogram=_histogram([0] * 7)),
            # Ongoing incident beside UP / UNKNOWN.
            mutated(recent_incidents=[_incident(NOW - 600, None)],
                    duration_histogram=_histogram(
                        [0, 0, 1, 0, 0, 0, 0])),
            _endpoint("api", status="UNKNOWN",
                      downtime_24h_seconds=0.0,
                      downtime_7d_seconds=0.0,
                      downtime_30d_seconds=0.0,
                      recent_incidents=[
                          _incident(NOW - 3600, NOW - 3000)],
                      duration_histogram=_histogram(
                          [0, 0, 1, 0, 0, 0, 0])),
            # DOWN with no ongoing incident.
            mutated(status="DOWN"),
        ]
        cases += [mutated(recent_incidents=incidents)
                  for incidents in bad_incidents]
        for ep in cases:
            with self.subTest(ep=ep):
                remote = _remote(ep)
                self.assertIsNone(
                    remote.downtime_incident_state("api"))
                self.assertEqual(
                    remote.downtime_seconds_window(
                        "api", 30 * 24 * 3600), 0.0)
                self.assertEqual(remote.recent_incidents("api"), [])

    def test_reserved_row_and_gauges_keep_the_aggregates(self):
        remote = _remote()
        rows = {row["name"]: row for row in status_snapshot(
            remote, [{"name": "api"}, {"name": "db"},
                     {"name": "quiet"}], now=NOW)["endpoints"]}
        self.assertEqual(rows["api"]["downtime_24h_seconds"], 600.0)
        self.assertEqual(rows["api"]["downtime_30d_seconds"], 2400.0)
        self.assertEqual(len(rows["db"]["recent_incidents"]), 2)
        self.assertTrue(rows["db"]["recent_incidents"][0]["ongoing"])
        self.assertEqual(
            [b["count"] for b in rows["api"]["duration_histogram"]],
            [0, 0, 1, 1, 0, 0, 0])
        metrics = render_metrics(
            remote, [{"name": "api"}, {"name": "db"}], now=NOW)
        self.assertIn(
            'healthcheck_downtime_seconds_30d{name="api"} 2400.0',
            metrics)
        self.assertIn(
            'healthcheck_downtime_seconds_24h{name="db"} 1800.0',
            metrics)
        self.assertIn(
            'healthcheck_incidents_total{name="api"} 2', metrics)

    def test_incidents_total_gauge_omitted_at_the_cap(self):
        capped = _endpoint(
            "busy",
            recent_incidents=[
                _incident(NOW - (i + 1) * 7200,
                          NOW - (i + 1) * 7200 + 600)
                for i in range(5)],
            duration_histogram=_histogram([0, 0, 5, 0, 0, 0, 0]),
            downtime_24h_seconds=3000.0,
            downtime_7d_seconds=3000.0,
            downtime_30d_seconds=3000.0)
        metrics = render_metrics(
            _remote(capped), [{"name": "busy"}], now=NOW)
        self.assertNotIn(
            'healthcheck_incidents_total{name="busy"}', metrics)
        self.assertIn(
            'healthcheck_downtime_seconds_30d{name="busy"} 3000.0',
            metrics)

    def test_status_page_remote_section_shows_them(self):
        page = render_status_page(
            History(), [], now=NOW,
            extra_sources=[("eu-west", _remote(),
                            [{"name": "api"}, {"name": "db"},
                             {"name": "quiet"}])])
        self.assertIn("<td>40m 0s</td>", page)  # api downtime 30d
        self.assertIn("ongoing", page)  # db's current incident
        self.assertIn("failed checks", page)
        self.assertIn("Duration histogram:", page)
        # Only the empty local section says it; the remote
        # section lists its reported incidents.
        self.assertEqual(page.count("No incidents recorded."), 1)

    def test_incident_and_downtime_snapshots_over_remote(self):
        remote = _remote()
        incidents = incidents_snapshot(
            remote, [{"name": "api"}, {"name": "db"}], now=NOW)
        rows = {row["name"]: row
                for row in incidents["endpoints"]}
        self.assertEqual(len(rows["api"]["incidents"]), 2)
        self.assertEqual(
            [b["count"] for b in rows["db"]["duration_histogram"]],
            [0, 0, 1, 1, 0, 0, 0])
        downtime = downtime_snapshot(
            remote, [{"name": "api"}, {"name": "db"}], now=NOW)
        totals = downtime["total"]
        self.assertEqual(totals["24h"], 2400.0)
        self.assertEqual(totals["30d"], 4200.0)

    def test_local_history_has_no_reported_state(self):
        hist = History()
        self.assertIsNone(hist.downtime_incident_state("api"))
        self.assertEqual(hist.incidents_total("api"), 0)

    def test_round_trip_through_a_generated_snapshot(self):
        # A payload this code generated reads back whole —
        # closed and ongoing incidents, a quiet endpoint, and
        # an endpoint past the incident cap (whose downtime
        # windows sum incidents the list no longer shows) —
        # and a re-served row keeps the aggregates it was
        # scraped with.
        hist = History()

        def record(name, ok, at):
            hist.record(CheckResult(name=name, ok=ok,
                                    latency_ms=10.0,
                                    checked_at=at))

        record("api", True, NOW - 10000)
        record("api", False, NOW - 3600)
        record("api", False, NOW - 3300)
        record("api", True, NOW - 3000)
        record("db", True, NOW - 10000)
        record("db", False, NOW - 1200)
        record("db", False, NOW - 600)
        record("quiet", True, NOW - 60)
        for i in range(6):
            record("busy", False, NOW - (6 - i) * 7200)
            record("busy", True, NOW - (6 - i) * 7200 + 600)
        endpoints = [{"name": name}
                     for name in ("api", "db", "quiet", "busy")]
        payload = status_snapshot(hist, endpoints, now=NOW)
        remote = ApiStatusHistory(copy.deepcopy(payload))
        for row in payload["endpoints"]:
            state = remote.downtime_incident_state(row["name"])
            self.assertIsNotNone(state, row["name"])
            for key in ("downtime_24h_seconds",
                        "downtime_7d_seconds",
                        "downtime_30d_seconds",
                        "recent_incidents", "duration_histogram"):
                self.assertEqual(state[key], row[key],
                                 (row["name"], key))
        self.assertEqual(remote.incidents_total("api"), 1)
        self.assertIsNone(remote.incidents_total("busy"))
        after = status_snapshot(remote, endpoints, now=NOW)
        for before, row in zip(payload["endpoints"],
                               after["endpoints"]):
            for key in ("downtime_24h_seconds",
                        "downtime_7d_seconds",
                        "downtime_30d_seconds",
                        "recent_incidents", "duration_histogram"):
                self.assertEqual(row[key], before[key],
                                 (before["name"], key))


if __name__ == "__main__":
    unittest.main()
