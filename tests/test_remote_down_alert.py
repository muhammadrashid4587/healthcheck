"""Tests for reading the down-alert fields back in a remote
snapshot (`ApiStatusHistory`).

0.170.0 read `sla_breach_alerted_at` back, but a remote
status-page source scraping `GET /api/status` still showed "-"
in its Down since column, 0 in Fail streak, the default in
Alert at and "-" in Cooldown: its endpoints carry no config
and its history no per-check records, though the payload
carried `down_since`, `consecutive_failures`,
`alert_threshold`, `alert_cooldown_s` and `last_alerted_at`
all along. 0.171.0 reads those back, so the columns render
like a local endpoint's, re-alert countdown included. An older
snapshot without the fields, or a malformed or
self-contradictory one, stays as it was — nothing is invented.
"""

import copy
import time
import unittest

from healthcheck.checker import CheckResult
from healthcheck.remote import ApiStatusHistory
from healthcheck.server import (endpoint_alert_at_text,
                                endpoint_cooldown_text,
                                render_dashboard, status_snapshot)
from healthcheck.statuspage import render_status_page
from healthcheck.store import History

NOW = 1_700_000_000.0


def _endpoint(**overrides):
    # Down for ten minutes, five failures in a row against a
    # threshold of five, last paged two minutes ago on a
    # five-minute cooldown — a payload this code could generate.
    ep = {
        "name": "web", "status": "DOWN",
        "down_since": NOW - 600,
        "consecutive_failures": 5,
        "alert_threshold": 5,
        "alert_cooldown_s": 300,
        "last_alerted_at": NOW - 120,
        "alert_cooldown_remaining_s": 180.0,
        "last_checked_at": NOW,
    }
    ep.update(overrides)
    return ep


def _remote(*endpoints, generated_at=NOW):
    return ApiStatusHistory({"generated_at": generated_at,
                             "endpoints": list(endpoints)})


def _cooldown(remote, ep=None, status="DOWN", alert_records=None):
    return endpoint_cooldown_text(
        remote, ep or {"name": "web"}, status, now=NOW,
        alert_records=alert_records)


class RemoteDownAlertStateTests(unittest.TestCase):
    def test_reported_state_is_read_back(self):
        remote = _remote(_endpoint())
        self.assertEqual(remote.down_alert_state("web"), {
            "down_since": NOW - 600, "consecutive_failures": 5,
            "alert_threshold": 5, "alert_cooldown_s": 300,
            "last_alerted_at": NOW - 120})
        self.assertEqual(remote.down_since("web"), NOW - 600)
        self.assertEqual(remote.consecutive_failures("web"), 5)
        self.assertIsNone(remote.down_alert_state("ghost"))
        self.assertIsNone(remote.down_since("ghost"))
        self.assertEqual(remote.consecutive_failures("ghost"), 0)

    def test_columns_render_like_a_local_endpoint(self):
        # The status page hands a remote source bare endpoints
        # ({"name": ...} — no config), and the columns still
        # render: the outage duration, the streak, the reported
        # threshold, and the cooldown with its countdown.
        remote = _remote(_endpoint())
        cells = ("<td>10m 0s</td><td>5</td><td>5</td>"
                 "<td>300 s (re-alert in 3m 0s)</td>")
        page = render_status_page(
            History(), [], now=NOW,
            extra_sources=[("eu-west", remote, [{"name": "web"}])])
        self.assertIn(cells, page)
        dashboard = render_dashboard(remote, [{"name": "web"}],
                                     now=NOW)
        self.assertIn(cells, dashboard)

    def test_no_outage_is_a_reported_state(self):
        # Explicit nulls: no outage, no cooldown. That is a
        # reported state, and the columns show "-"/0 for that
        # reason instead of for want of the fields.
        remote = _remote(_endpoint(
            status="UP", down_since=None, consecutive_failures=0,
            alert_threshold=3, alert_cooldown_s=None,
            last_alerted_at=None, alert_cooldown_remaining_s=None))
        self.assertEqual(remote.down_alert_state("web"), {
            "down_since": None, "consecutive_failures": 0,
            "alert_threshold": 3, "alert_cooldown_s": None,
            "last_alerted_at": None})
        self.assertEqual(
            endpoint_alert_at_text(remote, {"name": "web"}), "3")
        self.assertEqual(_cooldown(remote, status="UP"), "-")

    def test_unconfirmed_failures_read_back(self):
        # A still-UP endpoint with failures below the flap
        # threshold carries the run; only the Down since cell
        # hides it, as a local one does.
        remote = _remote(_endpoint(
            status="UP", consecutive_failures=2,
            last_alerted_at=None, alert_cooldown_remaining_s=None))
        self.assertEqual(remote.consecutive_failures("web"), 2)
        self.assertEqual(remote.down_since("web"), NOW - 600)
        page = render_status_page(
            History(), [], now=NOW,
            extra_sources=[("eu-west", remote, [{"name": "web"}])])
        self.assertIn("<td>-</td><td>2</td><td>5</td>"
                      "<td>300 s</td>", page)

    def test_realert_due_when_cooldown_elapsed(self):
        remote = _remote(_endpoint(last_alerted_at=NOW - 400))
        self.assertEqual(_cooldown(remote), "300 s (re-alert due)")
        row = status_snapshot(remote, [{"name": "web"}],
                              now=NOW)["endpoints"][0]
        self.assertEqual(row["alert_cooldown_remaining_s"], 0.0)

    def test_missing_or_null_last_alerted_still_reads_back(self):
        # An older snapshot carries no paged time: the state
        # reads back with none and the cooldown shows bare. A
        # null — down, no webhook record behind it — is the same.
        ep = _endpoint()
        del ep["last_alerted_at"]
        for remote in (_remote(ep),
                       _remote(_endpoint(last_alerted_at=None))):
            state = remote.down_alert_state("web")
            self.assertIsNotNone(state)
            self.assertIsNone(state["last_alerted_at"])
            self.assertEqual(_cooldown(remote), "300 s")

    def test_malformed_or_contradictory_stays_unjudged(self):
        for overrides in (
            {"down_since": "ten minutes ago"},
            {"down_since": 0},
            {"down_since": -600},
            {"down_since": True},
            # An outage start beside no streak, and the reverse.
            {"consecutive_failures": 0},
            {"down_since": None},
            {"consecutive_failures": "5"},
            {"consecutive_failures": -1},
            {"consecutive_failures": 2.5},
            {"consecutive_failures": True},
            {"alert_threshold": 0},
            {"alert_threshold": -5},
            {"alert_threshold": "5"},
            {"alert_threshold": 2.5},
            {"alert_threshold": True},
            {"alert_threshold": None},
            {"alert_cooldown_s": 0},
            {"alert_cooldown_s": -300},
            {"alert_cooldown_s": "300"},
            {"alert_cooldown_s": True},
            {"last_alerted_at": "two minutes ago"},
            {"last_alerted_at": 0},
            {"last_alerted_at": True},
            # A paged time before the outage started.
            {"last_alerted_at": NOW - 601},
            # A paged time beside no outage at all — a recovery
            # clears the record.
            {"status": "UP", "down_since": None,
             "consecutive_failures": 0},
            # A failure run beside a status that ran no check.
            {"status": "SKIPPED"},
            {"status": "MAINTENANCE"},
            {"status": "UNKNOWN"},
        ):
            with self.subTest(overrides=overrides):
                remote = _remote(_endpoint(**overrides))
                self.assertIsNone(remote.down_alert_state("web"))
                self.assertIsNone(remote.down_since("web"))
                self.assertEqual(remote.consecutive_failures("web"), 0)
                self.assertEqual(
                    endpoint_alert_at_text(remote, {"name": "web"}),
                    "3")
                self.assertEqual(_cooldown(remote), "-")

    def test_missing_down_alert_fields_are_unknown(self):
        # An older snapshot carries no down-alert fields at all:
        # unknown, not "no outage".
        ep = _endpoint()
        for key in ("down_since", "consecutive_failures",
                    "alert_threshold", "alert_cooldown_s",
                    "last_alerted_at"):
            del ep[key]
        remote = _remote(ep)
        self.assertIsNone(remote.down_alert_state("web"))
        self.assertEqual(_cooldown(remote), "-")
        # A partial set is not judged either.
        for key in ("down_since", "consecutive_failures",
                    "alert_threshold", "alert_cooldown_s"):
            partial = _endpoint()
            del partial[key]
            self.assertIsNone(
                _remote(partial).down_alert_state("web"), key)

    def test_caller_config_wins_over_reported(self):
        # Explicit config beats a scraped snapshot for the
        # threshold and cooldown; the paged time still counts,
        # since the record is per outage, not per cooldown.
        remote = _remote(_endpoint())
        ep = {"name": "web", "alert_threshold": 2,
              "alert_cooldown_s": 600}
        self.assertEqual(endpoint_alert_at_text(remote, ep), "2")
        self.assertEqual(_cooldown(remote, ep),
                         "600 s (re-alert in 8m 0s)")
        row = status_snapshot(remote, [ep],
                              now=NOW)["endpoints"][0]
        self.assertEqual(row["alert_threshold"], 2)
        self.assertEqual(row["alert_cooldown_s"], 600)
        self.assertEqual(row["last_alerted_at"], NOW - 120)
        self.assertEqual(row["alert_cooldown_remaining_s"], 480.0)
        # The reported outage facts survive either way.
        self.assertEqual(row["down_since"], NOW - 600)
        self.assertEqual(row["consecutive_failures"], 5)

    def test_alerter_record_wins_over_reported_time(self):
        remote = _remote(_endpoint())
        record = {"web": {"alerted_at": NOW - 30}}
        self.assertEqual(_cooldown(remote, alert_records=record),
                         "300 s (re-alert in 4m 30s)")
        row = status_snapshot(remote, [{"name": "web"}], now=NOW,
                              alert_records=record)["endpoints"][0]
        self.assertEqual(row["last_alerted_at"], NOW - 30)
        self.assertEqual(row["alert_cooldown_remaining_s"], 270.0)

    def test_local_history_has_no_reported_state(self):
        # A recorded history judges live from its checks and the
        # configured threshold/cooldown, unchanged by the
        # read-back.
        hist = History()
        self.assertIsNone(hist.down_alert_state("web"))
        self.assertEqual(
            endpoint_alert_at_text(hist, {"name": "web"}), "3")
        self.assertEqual(
            endpoint_cooldown_text(hist, {"name": "web"}, "DOWN",
                                   now=NOW), "-")
        self.assertEqual(
            endpoint_cooldown_text(
                hist, {"name": "web", "alert_cooldown_s": 300},
                "DOWN", now=NOW,
                alert_records={"web": {"alerted_at": NOW - 120}}),
            "300 s (re-alert in 3m 0s)")

    def test_round_trip_through_a_generated_snapshot(self):
        # A payload this code generated reads back whole, and a
        # re-served row keeps the outage start, streak,
        # threshold, cooldown and paged time it was scraped
        # with, the remaining cooldown re-derived.
        base = time.time() - 600
        hist = History()
        for minute in range(5):
            hist.record(CheckResult(
                name="api", ok=False, latency_ms=10.0,
                status_code=500, checked_at=base + minute * 60))
        hist.record(CheckResult(
            name="web", ok=True, latency_ms=10.0,
            status_code=200, checked_at=base))
        endpoints = [
            {"name": "api", "alert_threshold": 5,
             "alert_cooldown_s": 300},
            {"name": "web"},
            {"name": "quiet"},
        ]
        now = base + 600
        payload = status_snapshot(
            hist, endpoints, now=now,
            alert_records={"api": {"alerted_at": base + 480}})
        remote = ApiStatusHistory(copy.deepcopy(payload))
        for row in payload["endpoints"]:
            name = row["name"]
            state = remote.down_alert_state(name)
            self.assertIsNotNone(state, name)
            for key in ("down_since", "consecutive_failures",
                        "alert_threshold", "alert_cooldown_s",
                        "last_alerted_at"):
                self.assertEqual(state[key], row[key],
                                 f"{name} {key}")
        # Re-served from the snapshot alone (bare endpoints, no
        # alerter records): the down-alert fields survive.
        after = status_snapshot(
            remote, [{"name": ep["name"]} for ep in endpoints],
            now=now)
        for before, row in zip(payload["endpoints"],
                               after["endpoints"]):
            for key in ("down_since", "consecutive_failures",
                        "alert_threshold", "alert_cooldown_s",
                        "last_alerted_at",
                        "alert_cooldown_remaining_s"):
                self.assertEqual(row[key], before[key],
                                 f"{before['name']} {key}")


if __name__ == "__main__":
    unittest.main()
