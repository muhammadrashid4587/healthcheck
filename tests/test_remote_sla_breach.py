"""Tests for reading the SLA breach fields back in a remote
snapshot (`ApiStatusHistory`).

0.169.0 read `cert_expiry_alerted_at` back, but a remote
status-page source scraping `GET /api/status` still showed "-"
in its SLA breach column: its endpoints carry no config and its
history no per-check records to judge a month from, though the
payload carried `sla_target`, `sla_breach`, `sla_shortfall_pct`
and `sla_breach_alerted_at` all along. 0.170.0 reads those
back, so the column renders like a local endpoint's, alerted
time included. An older snapshot without the fields, or a
malformed or self-contradictory one, stays "-" — nothing is
invented.
"""

import copy
import time
import unittest

from healthcheck.checker import CheckResult
from healthcheck.remote import ApiStatusHistory
from healthcheck.server import (endpoint_sla_breach_text,
                                status_snapshot)
from healthcheck.statuspage import render_status_page
from healthcheck.store import History

NOW = 1_700_000_000.0
MONTH = time.strftime("%Y-%m", time.localtime(NOW))


def _endpoint(**overrides):
    # Below a 99.9 target by 9.9pp this month, alerted an hour
    # ago — a payload this code could generate.
    ep = {
        "name": "web", "status": "UP",
        "sla_target": 99.9,
        "sla_breach": True,
        "sla_shortfall_pct": 9.9,
        "sla_breach_alerted_at": NOW - 3600,
        "last_checked_at": NOW,
    }
    ep.update(overrides)
    return ep


def _remote(*endpoints, generated_at=NOW):
    return ApiStatusHistory({"generated_at": generated_at,
                             "endpoints": list(endpoints)})


def _text(remote, ep=None, now=NOW, sla_alerts=None):
    ep = ep or {"name": "web"}
    return endpoint_sla_breach_text(
        remote, [ep], "web", now=now, sla_alerts=sla_alerts)


class RemoteSlaBreachStateTests(unittest.TestCase):
    def test_reported_state_is_read_back(self):
        remote = _remote(_endpoint())
        self.assertEqual(remote.sla_breach_alert_state("web"), {
            "target": 99.9, "breach": True, "shortfall_pct": 9.9,
            "alerted_at": NOW - 3600, "month": MONTH})
        self.assertIsNone(remote.sla_breach_alert_state("ghost"))

    def test_breach_column_renders_like_a_local_endpoint(self):
        # The status page hands a remote source bare endpoints
        # ({"name": ...} — no config), and the column still
        # renders, the reported shortfall and alerted time
        # appended.
        remote = _remote(_endpoint())
        fired = time.strftime("%H:%M", time.localtime(NOW - 3600))
        self.assertEqual(_text(remote),
                         f"BREACH -9.9pp alerted {fired}")
        page = render_status_page(
            History(), [], now=NOW,
            extra_sources=[("eu-west", remote, [{"name": "web"}])])
        self.assertIn(f"<td>BREACH -9.9pp alerted {fired}</td>",
                      page)

    def test_meeting_the_target_is_a_reported_state(self):
        remote = _remote(_endpoint(
            sla_breach=False, sla_shortfall_pct=None,
            sla_breach_alerted_at=None))
        self.assertEqual(remote.sla_breach_alert_state("web"), {
            "target": 99.9, "breach": False, "shortfall_pct": None,
            "alerted_at": None, "month": MONTH})
        self.assertEqual(_text(remote), "-")

    def test_no_target_is_a_reported_state(self):
        # Explicit null target: the remote endpoint has none.
        # That is a reported state, and the column shows "-"
        # for that reason instead of for want of the fields.
        remote = _remote(_endpoint(
            sla_target=None, sla_breach=False,
            sla_shortfall_pct=None, sla_breach_alerted_at=None))
        self.assertEqual(remote.sla_breach_alert_state("web"), {
            "target": None, "breach": False, "shortfall_pct": None,
            "alerted_at": None, "month": MONTH})
        self.assertEqual(_text(remote), "-")

    def test_alerted_beside_a_recovered_breach_still_counts(self):
        # The alert fired earlier in the month and uptime has
        # since recovered past the target: the state keeps the
        # time (a re-served row keeps it too), and only the
        # breach cell hides it, as a local one does.
        remote = _remote(_endpoint(
            sla_breach=False, sla_shortfall_pct=None))
        state = remote.sla_breach_alert_state("web")
        self.assertEqual(state["alerted_at"], NOW - 3600)
        self.assertEqual(_text(remote), "-")

    def test_malformed_or_contradictory_stays_dash(self):
        for overrides in (
            {"sla_target": "99.9"},
            {"sla_target": 0},
            {"sla_target": -99.9},
            {"sla_target": 100.1},
            {"sla_target": True},
            {"sla_breach": "yes"},
            {"sla_breach": 1},
            {"sla_shortfall_pct": "9.9"},
            {"sla_shortfall_pct": 0},
            {"sla_shortfall_pct": -9.9},
            # A shortfall past the target would need negative
            # uptime.
            {"sla_shortfall_pct": 100.0},
            {"sla_shortfall_pct": True},
            {"sla_shortfall_pct": None},
            # A shortfall beside no breach.
            {"sla_breach": False},
            # A breach beside no target.
            {"sla_target": None},
            {"sla_breach_alerted_at": "an hour ago"},
            {"sla_breach_alerted_at": 0},
            {"sla_breach_alerted_at": -3600},
            {"sla_breach_alerted_at": True},
            # An alerted time beside no target at all.
            {"sla_target": None, "sla_breach": False,
             "sla_shortfall_pct": None},
            # An alerted time outside the snapshot's month,
            # which the generating instance never emits.
            {"sla_breach_alerted_at": NOW - 40 * 86400},
        ):
            with self.subTest(overrides=overrides):
                remote = _remote(_endpoint(**overrides))
                self.assertIsNone(
                    remote.sla_breach_alert_state("web"))
                self.assertEqual(_text(remote), "-")

    def test_missing_sla_fields_are_unknown(self):
        # An older snapshot carries no SLA fields at all:
        # unknown, not "no target".
        ep = _endpoint()
        for key in ("sla_target", "sla_breach",
                    "sla_shortfall_pct", "sla_breach_alerted_at"):
            del ep[key]
        remote = _remote(ep)
        self.assertIsNone(remote.sla_breach_alert_state("web"))
        self.assertEqual(_text(remote), "-")
        # A partial set is not judged either.
        for key in ("sla_target", "sla_breach",
                    "sla_shortfall_pct"):
            partial = _endpoint()
            del partial[key]
            self.assertIsNone(
                _remote(partial).sla_breach_alert_state("web"), key)

    def test_missing_or_null_alerted_at_still_reads_back(self):
        # An older snapshot carries no alerted-at: the state
        # reads back with no fired time and the cell shows the
        # breach bare. A null alerted-at — breaching, no
        # webhook record behind it — is the same.
        ep = _endpoint()
        del ep["sla_breach_alerted_at"]
        for remote in (_remote(ep),
                       _remote(_endpoint(
                           sla_breach_alerted_at=None))):
            state = remote.sla_breach_alert_state("web")
            self.assertIsNotNone(state)
            self.assertIsNone(state["alerted_at"])
            self.assertEqual(_text(remote), "BREACH -9.9pp")

    def test_snapshot_from_another_month_is_not_judged(self):
        # The breach figures describe the snapshot's own month;
        # judged against a later month they say nothing.
        remote = _remote(_endpoint())
        later = NOW + 40 * 86400
        self.assertEqual(_text(remote, now=later), "-")
        # A snapshot with no usable generated_at carries no
        # month, and reads back as before.
        remote = _remote(_endpoint(), generated_at=None)
        self.assertIsNone(
            remote.sla_breach_alert_state("web")["month"])
        fired = time.strftime("%H:%M", time.localtime(NOW - 3600))
        self.assertEqual(_text(remote),
                         f"BREACH -9.9pp alerted {fired}")

    def test_caller_target_wins_over_reported(self):
        remote = _remote(_endpoint())
        # The same target: the reported breach renders.
        fired = time.strftime("%H:%M", time.localtime(NOW - 3600))
        self.assertEqual(
            _text(remote, {"name": "web", "sla_target": 99.9}),
            f"BREACH -9.9pp alerted {fired}")
        # A different target wins — explicit config beats a
        # scraped snapshot, and with no monthly records to
        # re-judge against it the cell stays "-".
        self.assertEqual(
            _text(remote, {"name": "web", "sla_target": 90.0}),
            "-")

    def test_alerter_record_wins_over_reported_time(self):
        remote = _remote(_endpoint())
        record = {"web": {"month": MONTH, "shortfall_pct": 9.9,
                          "alerted_at": NOW - 60}}
        fired = time.strftime("%H:%M", time.localtime(NOW - 60))
        self.assertEqual(_text(remote, sla_alerts=record),
                         f"BREACH -9.9pp alerted {fired}")
        # A record from another month does not hide the
        # reported time for this one.
        stale = {"web": {"month": "2020-01",
                         "alerted_at": NOW - 60}}
        reported = time.strftime("%H:%M",
                                 time.localtime(NOW - 3600))
        self.assertEqual(_text(remote, sla_alerts=stale),
                         f"BREACH -9.9pp alerted {reported}")

    def test_local_history_has_no_reported_state(self):
        # A recorded history judges live from its checks and the
        # configured target, unchanged by the read-back.
        hist = History()
        self.assertIsNone(hist.sla_breach_alert_state("web"))
        self.assertEqual(
            endpoint_sla_breach_text(
                hist, [{"name": "web", "sla_target": 99.9}],
                "web", now=NOW),
            "-")

    def test_round_trip_through_a_generated_snapshot(self):
        # A payload this code generated reads back whole, and a
        # re-served row keeps the target, breach, shortfall and
        # alerted time it was scraped with. The breach fields
        # describe the current month, so build the history in
        # this month rather than a fixed past one.
        now = time.localtime()
        year, month = now.tm_year, now.tm_mon

        def at(day, hour, minute):
            return time.mktime((year, month, day, hour, minute,
                                0, 0, 0, -1))

        hist = History()
        for minute in range(8):
            hist.record(CheckResult(
                name="api", ok=True, latency_ms=10.0,
                status_code=200, checked_at=at(5, 12, minute)))
        hist.record(CheckResult(
            name="api", ok=False, latency_ms=10.0,
            status_code=500, checked_at=at(5, 12, 8)))
        hist.record(CheckResult(
            name="api", ok=True, latency_ms=10.0,
            status_code=200, checked_at=at(5, 12, 9)))
        for minute in range(10):
            hist.record(CheckResult(
                name="web", ok=True, latency_ms=10.0,
                status_code=200, checked_at=at(5, 12, minute)))
        endpoints = [
            {"name": "api", "sla_target": 99.9},
            {"name": "web", "sla_target": 99.9},
            {"name": "quiet"},
        ]
        payload = status_snapshot(
            hist, endpoints,
            sla_alerts={"api": {
                "month": f"{year:04d}-{month:02d}",
                "shortfall_pct": 9.9,
                "alerted_at": at(5, 12, 30)}})
        remote = ApiStatusHistory(copy.deepcopy(payload))
        for row in payload["endpoints"]:
            name = row["name"]
            state = remote.sla_breach_alert_state(name)
            self.assertEqual(state["target"], row["sla_target"],
                             name)
            self.assertEqual(state["breach"], row["sla_breach"],
                             name)
            self.assertEqual(state["shortfall_pct"],
                             row["sla_shortfall_pct"], name)
            self.assertEqual(state["alerted_at"],
                             row["sla_breach_alerted_at"], name)
        self.assertEqual(
            endpoint_sla_breach_text(
                remote, [{"name": "api"}], "api"),
            "BREACH -9.9pp alerted 12:30")
        # Re-served from the snapshot alone (bare endpoints, no
        # alerter records): the SLA fields survive.
        after = status_snapshot(
            remote, [{"name": ep["name"]} for ep in endpoints])
        for before, row in zip(payload["endpoints"],
                               after["endpoints"]):
            for key in ("sla_target", "sla_breach",
                        "sla_shortfall_pct",
                        "sla_breach_alerted_at"):
                self.assertEqual(row[key], before[key],
                                 f"{before['name']} {key}")
        # A caller naming a different target does not inherit
        # the reported breach or its alerted time.
        after = status_snapshot(
            remote, [{"name": "api", "sla_target": 90.0}])
        row = after["endpoints"][0]
        self.assertEqual(row["sla_target"], 90.0)
        self.assertIs(row["sla_breach"], False)
        self.assertIsNone(row["sla_shortfall_pct"])
        self.assertIsNone(row["sla_breach_alerted_at"])


if __name__ == "__main__":
    unittest.main()
