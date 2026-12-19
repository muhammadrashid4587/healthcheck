"""Tests for reading the cert-expiry fields back in a remote
snapshot (`ApiStatusHistory`).

0.168.0 read `latency_p95_alerted_at` / `latency_p99_alerted_at`
back, but a remote status-page source scraping `GET /api/status`
still showed "-" in its Cert expires column: its history has no
per-check records to read an expiry from, though the payload
carried `cert_expires_at`, `cert_expiry_warn_days` and
`cert_expiry_alerted_at` all along. 0.169.0 reads those back, so
the column renders like a local endpoint's, alerted time
included. An older snapshot without the fields, or a malformed
or self-contradictory one, stays "-" — nothing is invented.
"""

import copy
import time
import unittest

from healthcheck.checker import CheckResult
from healthcheck.remote import ApiStatusHistory
from healthcheck.server import (endpoint_cert_expiry_text,
                                status_snapshot)
from healthcheck.statuspage import render_status_page
from healthcheck.store import History

NOW = 1_700_000_000.0
DAY = 86400


def _endpoint(**overrides):
    # A certificate 5 days out, inside its 7-day warning window,
    # alerted an hour ago — a payload this code could generate.
    ep = {
        "name": "web", "status": "UP",
        "cert_expires_at": NOW + 5 * DAY,
        "cert_expiry_days": 5,
        "cert_expiry_warn_days": 7,
        "cert_expiry_warning": True,
        "cert_expiry_alerted_at": NOW - 3600,
        "last_checked_at": NOW,
    }
    ep.update(overrides)
    return ep


def _remote(*endpoints):
    return ApiStatusHistory({"generated_at": NOW,
                             "endpoints": list(endpoints)})


class RemoteCertExpiryStateTests(unittest.TestCase):
    def test_reported_state_is_read_back(self):
        remote = _remote(_endpoint())
        self.assertEqual(remote.cert_expiry_alert_state("web"), {
            "cert_expires_at": NOW + 5 * DAY, "warn_days": 7,
            "alerted_at": NOW - 3600})
        self.assertEqual(remote.cert_expiry("web"), NOW + 5 * DAY)
        self.assertIsNone(remote.cert_expiry_alert_state("ghost"))
        self.assertIsNone(remote.cert_expiry("ghost"))

    def test_cert_column_renders_like_a_local_endpoint(self):
        # The status page hands a remote source bare endpoints
        # ({"name": ...} — no config), and the column still
        # renders, the reported 7-day window deciding "(soon)"
        # and the alerted time appended.
        remote = _remote(_endpoint())
        ep = {"name": "web"}
        fired = time.strftime("%H:%M", time.localtime(NOW - 3600))
        self.assertEqual(
            endpoint_cert_expiry_text(remote, "web", ep, now=NOW),
            f"5d (soon) alerted {fired}")
        page = render_status_page(
            History(), [], now=NOW,
            extra_sources=[("eu-west", remote, [ep])])
        self.assertIn(f"<td>5d (soon) alerted {fired}</td>", page)

    def test_outside_the_reported_window_is_not_soon(self):
        # 12 days out is inside the 30-day default but outside
        # the reported 7-day window: the reported window wins,
        # so no "(soon)" is invented from the default.
        remote = _remote(_endpoint(
            cert_expires_at=NOW + 12 * DAY, cert_expiry_days=12,
            cert_expiry_warning=False, cert_expiry_alerted_at=None))
        self.assertEqual(
            endpoint_cert_expiry_text(
                remote, "web", {"name": "web"}, now=NOW),
            "12d")

    def test_no_certificate_is_a_reported_state(self):
        # Explicit nulls: the remote endpoint saw no certificate.
        # That is a reported state, and the column shows "-" for
        # that reason instead of for want of the fields.
        remote = _remote(_endpoint(
            cert_expires_at=None, cert_expiry_days=None,
            cert_expiry_warning=False, cert_expiry_alerted_at=None))
        self.assertEqual(remote.cert_expiry_alert_state("web"), {
            "cert_expires_at": None, "warn_days": 7,
            "alerted_at": None})
        self.assertIsNone(remote.cert_expiry("web"))
        self.assertEqual(
            endpoint_cert_expiry_text(
                remote, "web", {"name": "web"}, now=NOW),
            "-")

    def test_expired_certificate_keeps_its_alerted_time(self):
        remote = _remote(_endpoint(
            cert_expires_at=NOW - DAY, cert_expiry_days=-1))
        fired = time.strftime("%H:%M", time.localtime(NOW - 3600))
        self.assertEqual(
            endpoint_cert_expiry_text(
                remote, "web", {"name": "web"}, now=NOW),
            f"expired alerted {fired}")

    def test_alerted_outside_the_window_still_counts(self):
        # The record is per certificate: a warning window
        # narrowed after the alert fired does not un-fire it,
        # exactly as a local record still counts then.
        remote = _remote(_endpoint(
            cert_expires_at=NOW + 12 * DAY, cert_expiry_days=12,
            cert_expiry_warning=False))
        fired = time.strftime("%H:%M", time.localtime(NOW - 3600))
        self.assertEqual(
            endpoint_cert_expiry_text(
                remote, "web", {"name": "web"}, now=NOW),
            f"12d alerted {fired}")

    def test_malformed_or_contradictory_stays_dash(self):
        for overrides in (
            {"cert_expires_at": "next week"},
            {"cert_expires_at": 0},
            {"cert_expires_at": -DAY},
            {"cert_expires_at": True},
            {"cert_expiry_warn_days": "a week"},
            {"cert_expiry_warn_days": 0},
            {"cert_expiry_warn_days": -7},
            {"cert_expiry_warn_days": True},
            {"cert_expiry_alerted_at": "an hour ago"},
            {"cert_expiry_alerted_at": 0},
            {"cert_expiry_alerted_at": -3600},
            {"cert_expiry_alerted_at": True},
            # An alerted time beside no certificate at all.
            {"cert_expires_at": None},
        ):
            with self.subTest(overrides=overrides):
                remote = _remote(_endpoint(**overrides))
                self.assertIsNone(
                    remote.cert_expiry_alert_state("web"))
                self.assertIsNone(remote.cert_expiry("web"))
                self.assertEqual(
                    endpoint_cert_expiry_text(
                        remote, "web", {"name": "web"}, now=NOW),
                    "-")

    def test_missing_expiry_field_is_unknown(self):
        # An older snapshot carries no cert fields at all:
        # unknown, not "no certificate".
        ep = _endpoint()
        for key in ("cert_expires_at", "cert_expiry_days",
                    "cert_expiry_warn_days", "cert_expiry_warning",
                    "cert_expiry_alerted_at"):
            del ep[key]
        remote = _remote(ep)
        self.assertIsNone(remote.cert_expiry_alert_state("web"))
        self.assertEqual(
            endpoint_cert_expiry_text(
                remote, "web", {"name": "web"}, now=NOW),
            "-")

    def test_missing_or_null_optional_fields_still_read_back(self):
        # An older snapshot carries no alerted-at (or no warning
        # window): the state reads back with no fired time (the
        # cell shows the days bare) and no reported window (the
        # caller defaults it). A null alerted-at — warning, no
        # webhook record behind it — is the same.
        ep = _endpoint()
        del ep["cert_expiry_alerted_at"]
        no_window = _endpoint()
        del no_window["cert_expiry_warn_days"]
        for remote, expected in (
                (_remote(ep), "5d (soon)"),
                (_remote(_endpoint(cert_expiry_alerted_at=None)),
                 "5d (soon)"),
                # No reported window: the 30-day default decides.
                (_remote(no_window), None)):
            state = remote.cert_expiry_alert_state("web")
            self.assertIsNotNone(state)
            if expected is not None:
                self.assertIsNone(state["alerted_at"])
                self.assertEqual(
                    endpoint_cert_expiry_text(
                        remote, "web", {"name": "web"}, now=NOW),
                    expected)
            else:
                self.assertIsNone(state["warn_days"])

    def test_caller_window_wins_but_alerted_time_counts(self):
        # Explicit config beats a scraped snapshot for the
        # "(soon)" judgement; the reported alerted time still
        # counts, since the record is per certificate.
        remote = _remote(_endpoint(
            cert_expires_at=NOW + 12 * DAY, cert_expiry_days=12,
            cert_expiry_warning=False))
        fired = time.strftime("%H:%M", time.localtime(NOW - 3600))
        self.assertEqual(
            endpoint_cert_expiry_text(
                remote, "web",
                {"name": "web", "cert_expiry_warn_days": 30},
                now=NOW),
            f"12d (soon) alerted {fired}")

    def test_alerter_record_wins_over_reported_time(self):
        remote = _remote(_endpoint())
        record = {"cert_expires_at": NOW + 5 * DAY, "warn_days": 7,
                  "alerted_at": NOW - 60}
        fired = time.strftime("%H:%M", time.localtime(NOW - 60))
        self.assertEqual(
            endpoint_cert_expiry_text(
                remote, "web", {"name": "web"}, now=NOW,
                cert_alert=record),
            f"5d (soon) alerted {fired}")
        # A record for a different (renewed) certificate does
        # not hide the reported time for the current one.
        stale = dict(record, cert_expires_at=NOW + 400 * DAY)
        reported = time.strftime("%H:%M",
                                 time.localtime(NOW - 3600))
        self.assertEqual(
            endpoint_cert_expiry_text(
                remote, "web", {"name": "web"}, now=NOW,
                cert_alert=stale),
            f"5d (soon) alerted {reported}")

    def test_local_history_has_no_reported_state(self):
        # A recorded history judges live from its checks and the
        # configured window, unchanged by the read-back.
        hist = History()
        hist.record(CheckResult(
            name="web", ok=True, latency_ms=10.0, status_code=200,
            checked_at=NOW, cert_expires_at=NOW + 5 * DAY))
        self.assertIsNone(hist.cert_expiry_alert_state("web"))
        self.assertEqual(
            endpoint_cert_expiry_text(
                hist, "web", {"name": "web"}, now=NOW),
            "5d (soon)")

    def test_round_trip_through_a_generated_snapshot(self):
        # A payload this code generated reads back whole, and a
        # re-served row keeps the expiry, window and alerted
        # time it was scraped with.
        hist = History()
        for name, expires in (("web", NOW + 5 * DAY),
                              ("api", NOW + 90 * DAY),
                              ("db", None)):
            hist.record(CheckResult(
                name=name, ok=True, latency_ms=10.0,
                status_code=200, checked_at=NOW,
                cert_expires_at=expires))
        endpoints = [
            {"name": "web", "cert_expiry_warn_days": 7},
            {"name": "api"},
            {"name": "db"},
            {"name": "ghost", "cert_expiry_warn_days": 7},
        ]
        payload = status_snapshot(
            hist, endpoints, now=NOW,
            cert_alerts={"web": {
                "cert_expires_at": NOW + 5 * DAY, "warn_days": 7,
                "alerted_at": NOW - 3600}})
        remote = ApiStatusHistory(copy.deepcopy(payload))
        for row in payload["endpoints"]:
            name = row["name"]
            state = remote.cert_expiry_alert_state(name)
            self.assertEqual(state["cert_expires_at"],
                             row["cert_expires_at"], name)
            self.assertEqual(state["warn_days"],
                             row["cert_expiry_warn_days"], name)
            self.assertEqual(state["alerted_at"],
                             row["cert_expiry_alerted_at"], name)
        self.assertEqual(
            endpoint_cert_expiry_text(
                remote, "web", {"name": "web"}, now=NOW),
            endpoint_cert_expiry_text(
                hist, "web", endpoints[0], now=NOW,
                cert_alert={"cert_expires_at": NOW + 5 * DAY,
                            "alerted_at": NOW - 3600}))
        # Re-served from the snapshot alone (bare endpoints, no
        # alerter records): the cert fields survive.
        after = status_snapshot(
            remote, [{"name": ep["name"]} for ep in endpoints],
            now=NOW)
        for before, row in zip(payload["endpoints"],
                               after["endpoints"]):
            for key in ("cert_expires_at", "cert_expiry_days",
                        "cert_expiry_warn_days",
                        "cert_expiry_warning",
                        "cert_expiry_alerted_at"):
                self.assertEqual(row[key], before[key],
                                 f"{before['name']} {key}")


if __name__ == "__main__":
    unittest.main()
