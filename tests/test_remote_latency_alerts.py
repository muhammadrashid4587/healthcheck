"""Tests for reading the latency alert fields back in a remote
snapshot (`ApiStatusHistory`).

0.166.0 carried `latency_p95_checks` / `latency_p99_checks` in
`GET /api/status` beside the threshold and alert fields, but a
remote status-page source scraping that payload still showed "-"
in its Latency p95/p99 alert columns: its endpoints carry no
config, so no threshold, and its history has no per-check records
to judge a summary from. 0.167.0 read the reported threshold /
alert / checks back (with the figure from
`latency_percentiles`), so the columns render like a local
endpoint's. 0.168.0 reads `latency_p95_alerted_at` /
`latency_p99_alerted_at` back too, so a remote alert cell
appends the time the breach alert fired, like the live
dashboard's. An older snapshot without the fields, or a
malformed or self-contradictory one, stays "-" — nothing is
invented.
"""

import copy
import time
import unittest

from healthcheck.checker import CheckResult
from healthcheck.remote import ApiStatusHistory
from healthcheck.server import (endpoint_latency_p95_alert,
                                endpoint_latency_p95_alert_text,
                                endpoint_latency_p99_alert,
                                endpoint_latency_p99_alert_text,
                                status_snapshot)
from healthcheck.statuspage import render_status_page
from healthcheck.store import History

NOW = 1_700_000_000.0


def _endpoint(**overrides):
    # p95 alerting (812.3 > 400), p99 inside (2012.3 / 2500),
    # both over 3 checks — a payload this code could generate.
    ep = {
        "name": "web", "status": "UP",
        "latency_percentiles": {"p50": 210.0, "p95": 812.3,
                                "p99": 2012.3},
        "latency_percentiles_checks": 3,
        "latency_p95_threshold_ms": 400,
        "latency_p95_alert": True,
        "latency_p95_checks": 3,
        "latency_p95_alerted_at": NOW - 3600,
        "latency_p99_threshold_ms": 2500,
        "latency_p99_alert": False,
        "latency_p99_checks": 3,
        "latency_p99_alerted_at": None,
        "last_checked_at": NOW,
    }
    ep.update(overrides)
    return ep


def _remote(*endpoints):
    return ApiStatusHistory({"generated_at": NOW,
                             "endpoints": list(endpoints)})


class RemoteLatencyAlertStateTests(unittest.TestCase):
    def test_reported_states_are_read_back(self):
        remote = _remote(_endpoint())
        self.assertEqual(remote.latency_p95_alert_state("web"), {
            "alert": True, "p95_ms": 812.3, "checks": 3,
            "threshold_ms": 400, "alerted_at": NOW - 3600})
        self.assertEqual(remote.latency_p99_alert_state("web"), {
            "alert": False, "p99_ms": 2012.3, "checks": 3,
            "threshold_ms": 2500, "alerted_at": None})
        self.assertIsNone(remote.latency_p95_alert_state("ghost"))
        self.assertIsNone(remote.latency_p99_alert_state("ghost"))

    def test_alert_columns_render_like_a_local_endpoint(self):
        # The status page hands a remote source bare endpoints
        # ({"name": ...} — no config), and the columns still
        # render, sample size included.
        remote = _remote(_endpoint())
        ep = {"name": "web"}
        self.assertEqual(
            endpoint_latency_p95_alert(remote, ep, now=NOW),
            remote.latency_p95_alert_state("web"))
        self.assertEqual(
            endpoint_latency_p99_alert(remote, ep, now=NOW),
            remote.latency_p99_alert_state("web"))
        fired = time.strftime("%H:%M", time.localtime(NOW - 3600))
        self.assertEqual(
            endpoint_latency_p95_alert_text(
                remote, ep, now=NOW, sample_size=True),
            f"ALERT 812.3 > 400 ms alerted {fired} (3 checks)")
        self.assertEqual(
            endpoint_latency_p99_alert_text(
                remote, ep, now=NOW, sample_size=True),
            "p99 2012.3 / 2500 ms (3 checks)")
        page = render_status_page(
            History(), [], now=NOW,
            extra_sources=[("eu-west", remote, [ep])])
        self.assertIn(
            f"<td>ALERT 812.3 &gt; 400 ms alerted {fired} "
            f"(3 checks)</td>", page)
        self.assertIn("<td>p99 2012.3 / 2500 ms (3 checks)</td>",
                      page)

    def test_inside_and_alerting_the_other_way_round(self):
        remote = _remote(_endpoint(
            latency_percentiles={"p50": 100.0, "p95": 210.0,
                                 "p99": 2012.3},
            latency_p95_alert=False, latency_p95_alerted_at=None,
            latency_p99_threshold_ms=1500,
            latency_p99_alert=True,
            latency_p99_alerted_at=NOW - 60))
        ep = {"name": "web"}
        self.assertEqual(
            endpoint_latency_p95_alert_text(
                remote, ep, now=NOW, sample_size=True),
            "p95 210.0 / 400 ms (3 checks)")
        fired = time.strftime("%H:%M", time.localtime(NOW - 60))
        self.assertEqual(
            endpoint_latency_p99_alert_text(
                remote, ep, now=NOW, sample_size=True),
            f"ALERT 2012.3 > 1500 ms alerted {fired} (3 checks)")

    def test_no_threshold_is_a_reported_state(self):
        # Explicit nulls: the remote endpoint has no thresholds,
        # so the columns show "-" for that reason — the state is
        # still read back, figure and sample size included.
        remote = _remote(_endpoint(
            latency_p95_threshold_ms=None, latency_p95_alert=False,
            latency_p95_alerted_at=None,
            latency_p99_threshold_ms=None, latency_p99_alert=False))
        self.assertEqual(remote.latency_p95_alert_state("web"), {
            "alert": False, "p95_ms": 812.3, "checks": 3,
            "threshold_ms": None, "alerted_at": None})
        ep = {"name": "web"}
        self.assertEqual(
            endpoint_latency_p95_alert_text(
                remote, ep, now=NOW, sample_size=True), "-")
        self.assertEqual(
            endpoint_latency_p99_alert_text(
                remote, ep, now=NOW, sample_size=True), "-")

    def test_no_data_is_a_reported_state(self):
        remote = _remote(_endpoint(
            latency_percentiles=None, latency_percentiles_checks=0,
            latency_p95_alert=False, latency_p95_checks=0,
            latency_p95_alerted_at=None,
            latency_p99_alert=False, latency_p99_checks=0))
        self.assertEqual(remote.latency_p95_alert_state("web"), {
            "alert": False, "p95_ms": None, "checks": 0,
            "threshold_ms": 400, "alerted_at": None})
        ep = {"name": "web"}
        self.assertEqual(
            endpoint_latency_p95_alert_text(
                remote, ep, now=NOW, sample_size=True),
            "400 ms (no data) (0 checks)")
        self.assertEqual(
            endpoint_latency_p99_alert_text(
                remote, ep, now=NOW, sample_size=True),
            "2500 ms (no data) (0 checks)")

    def test_older_snapshot_without_alert_fields_stays_bare(self):
        ep = _endpoint()
        for key in list(ep):
            if key.startswith(("latency_p95_", "latency_p99_")):
                del ep[key]
        remote = _remote(ep)
        self.assertIsNone(remote.latency_p95_alert_state("web"))
        self.assertIsNone(remote.latency_p99_alert_state("web"))
        bare = {"name": "web"}
        self.assertEqual(
            endpoint_latency_p95_alert_text(
                remote, bare, now=NOW, sample_size=True), "-")
        self.assertEqual(
            endpoint_latency_p99_alert_text(
                remote, bare, now=NOW, sample_size=True), "-")
        # A caller naming its own threshold still gets the
        # no-data state, exactly as before the read-back.
        self.assertEqual(
            endpoint_latency_p95_alert_text(
                remote, {"name": "web",
                         "latency_p95_threshold_ms": 400},
                now=NOW, sample_size=True),
            "400 ms (no data) (0 checks)")

    def test_malformed_or_contradictory_fields_stay_bare(self):
        cases = [
            # Bad threshold / alert / checks / figure.
            {"latency_p95_threshold_ms": "400"},
            {"latency_p95_threshold_ms": 0},
            {"latency_p95_threshold_ms": -400},
            {"latency_p95_threshold_ms": True},
            {"latency_p95_alert": "yes"},
            {"latency_p95_alert": 1},
            {"latency_p95_checks": "3"},
            {"latency_p95_checks": -1},
            {"latency_p95_checks": True},
            {"latency_p95_checks": 2.5},
            {"latency_p95_alerted_at": "an hour ago"},
            {"latency_p95_alerted_at": 0},
            {"latency_p95_alerted_at": -3600},
            {"latency_p95_alerted_at": True},
            {"latency_percentiles": {"p50": 210.0, "p95": "812.3",
                                     "p99": 2012.3}},
            {"latency_percentiles": {"p50": 210.0, "p95": -1.0,
                                     "p99": 2012.3}},
            {"latency_percentiles": {"p50": 210.0, "p95": True,
                                     "p99": 2012.3}},
            # Fields that contradict each other.
            {"latency_p95_alert": False},   # 812.3 > 400, no alert
            {"latency_p95_threshold_ms": None},  # alert, no threshold
            {"latency_p95_checks": 0},      # figure from no checks
            {"latency_percentiles": None},  # checks but no figure
        ]
        for overrides in cases:
            with self.subTest(overrides=overrides):
                remote = _remote(_endpoint(**overrides))
                self.assertIsNone(
                    remote.latency_p95_alert_state("web"))
                self.assertEqual(
                    endpoint_latency_p95_alert_text(
                        remote, {"name": "web"}, now=NOW,
                        sample_size=True), "-")
        # A fired time beside a non-firing alert contradicts
        # the re-arm rule, for either percentile.
        remote = _remote(_endpoint(
            latency_p99_alerted_at=NOW - 60))
        self.assertIsNone(remote.latency_p99_alert_state("web"))
        # The p99 twin rejects the same way.
        remote = _remote(_endpoint(latency_p99_alert=True,
                                   latency_p99_alerted_at=None))
        self.assertIsNone(remote.latency_p99_alert_state("web"))
        self.assertEqual(
            endpoint_latency_p99_alert_text(
                remote, {"name": "web"}, now=NOW, sample_size=True),
            "-")

    def test_caller_threshold_wins_over_the_reported_one(self):
        # Explicit config beats a scraped snapshot: the reported
        # figure and sample size are re-judged against the
        # caller's threshold, not the remote instance's.
        remote = _remote(_endpoint())
        ep = {"name": "web", "latency_p95_threshold_ms": 1000,
              "latency_p99_threshold_ms": 1500}
        self.assertEqual(endpoint_latency_p95_alert(remote, ep,
                                                    now=NOW), {
            "alert": False, "p95_ms": 812.3, "checks": 3,
            "threshold_ms": 1000, "alerted_at": None})
        self.assertEqual(endpoint_latency_p99_alert(remote, ep,
                                                    now=NOW), {
            "alert": True, "p99_ms": 2012.3, "checks": 3,
            "threshold_ms": 1500, "alerted_at": None})
        # The same threshold as reported: the state as-is.
        same = {"name": "web", "latency_p95_threshold_ms": 400}
        self.assertEqual(
            endpoint_latency_p95_alert(remote, same, now=NOW),
            remote.latency_p95_alert_state("web"))

    def test_missing_or_null_alerted_at_still_reads_back(self):
        # An older snapshot carries no alerted-at field at all:
        # the state reads back with no fired time, and the cell
        # shows the alert bare rather than inventing one. A
        # null (alert firing, no webhook record behind it) is
        # the same.
        ep = _endpoint()
        del ep["latency_p95_alerted_at"]
        del ep["latency_p99_alerted_at"]
        for remote in (_remote(ep),
                       _remote(_endpoint(
                           latency_p95_alerted_at=None))):
            self.assertEqual(
                remote.latency_p95_alert_state("web")["alerted_at"],
                None)
            self.assertEqual(
                endpoint_latency_p95_alert_text(
                    remote, {"name": "web"}, now=NOW,
                    sample_size=True),
                "ALERT 812.3 > 400 ms (3 checks)")

    def test_local_history_has_no_reported_state(self):
        # A recorded history judges live from its summary and the
        # configured threshold, unchanged by the read-back.
        hist = History()
        self.assertIsNone(hist.latency_p95_alert_state("web"))
        self.assertIsNone(hist.latency_p99_alert_state("web"))
        ep = {"name": "web", "latency_p95_threshold_ms": 400,
              "latency_p99_threshold_ms": 1500}
        self.assertEqual(
            endpoint_latency_p95_alert_text(hist, ep, now=NOW,
                                            sample_size=True),
            "400 ms (no data) (0 checks)")
        for i, latency in enumerate((10.0, 20.0, 812.3)):
            hist.record(CheckResult(name="web", ok=True,
                                    latency_ms=latency,
                                    checked_at=NOW - 60 + i))
        self.assertEqual(
            endpoint_latency_p95_alert_text(hist, ep, now=NOW,
                                            sample_size=True),
            "ALERT 812.3 > 400 ms (3 checks)")

    def test_round_trip_through_a_real_snapshot(self):
        # A payload this code generated, scraped back: the alert
        # fields survive the round trip exactly, in the states,
        # the columns, and a re-served /api/status row.
        hist = History()
        for i, latency in enumerate((10.0, 20.0, 812.3)):
            hist.record(CheckResult(name="web", ok=True,
                                    latency_ms=latency,
                                    checked_at=NOW - 60 + i))
        endpoints = [{"name": "web", "latency_p95_threshold_ms": 400,
                      "latency_p99_threshold_ms": 1500},
                     {"name": "ghost",
                      "latency_p95_threshold_ms": 400}]
        payload = status_snapshot(
            hist, endpoints, now=NOW,
            latency_p95_alerts={"web": {"alerted_at": NOW - 3600}},
            latency_p99_alerts={"web": {"alerted_at": NOW - 60}})
        remote = ApiStatusHistory(copy.deepcopy(payload))
        for row in payload["endpoints"]:
            name = row["name"]
            p95 = remote.latency_p95_alert_state(name)
            self.assertEqual(p95["threshold_ms"],
                             row["latency_p95_threshold_ms"], name)
            self.assertEqual(p95["alert"],
                             row["latency_p95_alert"], name)
            self.assertEqual(p95["checks"],
                             row["latency_p95_checks"], name)
            self.assertEqual(p95["alerted_at"],
                             row["latency_p95_alerted_at"], name)
            p99 = remote.latency_p99_alert_state(name)
            self.assertEqual(p99["threshold_ms"],
                             row["latency_p99_threshold_ms"], name)
            self.assertEqual(p99["alert"],
                             row["latency_p99_alert"], name)
            self.assertEqual(p99["checks"],
                             row["latency_p99_checks"], name)
            self.assertEqual(p99["alerted_at"],
                             row["latency_p99_alerted_at"], name)
        self.assertEqual(
            endpoint_latency_p95_alert_text(
                remote, {"name": "web"}, now=NOW, sample_size=True),
            endpoint_latency_p95_alert_text(
                hist, endpoints[0], now=NOW, sample_size=True,
                latency_p95_alerts={
                    "web": {"alerted_at": NOW - 3600}}))
        self.assertEqual(
            endpoint_latency_p95_alert_text(
                remote, {"name": "ghost"}, now=NOW, sample_size=True),
            "400 ms (no data) (0 checks)")
        # Re-serving the scraped snapshot reports the same alert
        # fields it was scraped with.
        again = status_snapshot(
            remote, [{"name": "web"}, {"name": "ghost"}], now=NOW)
        for before, after in zip(payload["endpoints"],
                                 again["endpoints"]):
            for key in ("latency_p95_threshold_ms",
                        "latency_p95_alert", "latency_p95_checks",
                        "latency_p99_threshold_ms",
                        "latency_p99_alert", "latency_p99_checks",
                        "latency_p95_alerted_at",
                        "latency_p99_alerted_at"):
                self.assertEqual(after[key], before[key],
                                 f"{before['name']} {key}")


if __name__ == "__main__":
    unittest.main()
