"""Tests for reading the retries total / retry setting /
dependency / maintenance windows back in a remote snapshot
(`ApiStatusHistory`).

0.173.0 read the check fields back, but a remote status-page
source scraping `GET /api/status` still showed "-" in its
Depends on and Maintenance columns, and a re-served row (and
the gauges) reported an invented retries total of 0 and
retries on: its endpoints carry no config and its history no
per-check records, though the payload carried
`retries_total`, `retry_on_failure`, `depends_on` and
`maintenance_windows` all along. 0.174.0 reads those back, so
the columns render like a local endpoint's. An older snapshot
without the fields, or a malformed or self-contradictory one,
stays "-" — nothing is invented, the total included.
"""

import copy
import unittest

from healthcheck.checker import CheckResult
from healthcheck.remote import ApiStatusHistory
from healthcheck.server import (endpoint_depends_on_text,
                                endpoint_maintenance_text,
                                endpoint_maintenance_window_count,
                                render_dashboard, render_metrics,
                                status_snapshot)
from healthcheck.statuspage import render_status_page
from healthcheck.store import History

NOW = 1_700_000_000.0
WINDOWS = [{"start": "02:00", "end": "04:00", "days": "sat"},
           {"start": "03:00", "end": "05:00", "days": ["sun", "mon"]}]


def _endpoint(**overrides):
    # An endpoint depending on db, with two maintenance
    # windows, retries turned off after spending three of
    # them — a payload this code could generate.
    ep = {
        "name": "api", "status": "SKIPPED", "type": "http",
        "retries": 0, "retries_total": 3,
        "retry_on_failure": False, "depends_on": "db",
        "maintenance_windows": copy.deepcopy(WINDOWS),
        "latency_ms": None, "last_checked_at": NOW,
    }
    ep.update(overrides)
    return ep


def _db(**overrides):
    ep = {
        "name": "db", "status": "DOWN", "type": "tcp",
        "retries": 1, "retries_total": 2,
        "retry_on_failure": True, "depends_on": None,
        "maintenance_windows": [],
        "latency_ms": 3.0, "last_checked_at": NOW,
    }
    ep.update(overrides)
    return ep


def _remote(*endpoints, generated_at=NOW):
    if not endpoints:
        endpoints = (_endpoint(), _db())
    return ApiStatusHistory({"generated_at": generated_at,
                             "endpoints": list(endpoints)})


class RemoteCheckPolicyTests(unittest.TestCase):
    def test_reported_state_is_read_back(self):
        remote = _remote()
        self.assertEqual(remote.check_policy_state("api"), {
            "retries_total": 3, "retry_on_failure": False,
            "depends_on": "db", "maintenance_windows": WINDOWS})
        self.assertEqual(remote.check_policy_state("db"), {
            "retries_total": 2, "retry_on_failure": True,
            "depends_on": None, "maintenance_windows": []})
        self.assertIsNone(remote.check_policy_state("ghost"))
        self.assertEqual(remote.retries_total("api"), 3)
        self.assertIsNone(remote.retries_total("ghost"))
        # The synthesised current entry carries the reported
        # dependency like a recorded skip, and names it.
        cur = remote.current("api")
        self.assertEqual(cur["depends_on"], "db")
        self.assertEqual(cur["error"],
                         "dependency 'db' is not up")
        # The windows are copies: mutating the state cannot
        # reach back into the snapshot.
        state = remote.check_policy_state("api")
        state["maintenance_windows"][0]["days"] = "sun"
        state["maintenance_windows"][1]["days"].append("tue")
        self.assertEqual(
            remote.check_policy_state("api")
            ["maintenance_windows"], WINDOWS)

    def test_columns_render_like_a_local_endpoint(self):
        # The status page hands a remote source bare endpoints
        # ({"name": ...} — no config), and the columns still
        # render.
        remote = _remote()
        cells = ("<td>db</td><td>Sat 02:00–04:00; "
                 "Mon, Sun 03:00–05:00</td>")
        page = render_status_page(
            History(), [], now=NOW,
            extra_sources=[("eu-west", remote,
                            [{"name": "api"}, {"name": "db"}])])
        self.assertIn(cells, page)
        dashboard = render_dashboard(
            remote, [{"name": "api"}, {"name": "db"}], now=NOW)
        self.assertIn(cells, dashboard)

    def test_explicit_nulls_and_empty_are_a_reported_state(self):
        # No dependency, no windows, retries on, none spent: a
        # reported state, and the columns show "-" for that
        # reason instead of for want of the fields.
        remote = _remote(_endpoint(
            status="UP", retries_total=0, retry_on_failure=True,
            depends_on=None, maintenance_windows=[]), _db())
        self.assertEqual(remote.check_policy_state("api"), {
            "retries_total": 0, "retry_on_failure": True,
            "depends_on": None, "maintenance_windows": []})
        ep = {"name": "api"}
        self.assertEqual(
            endpoint_depends_on_text(ep, history=remote), "-")
        self.assertEqual(
            endpoint_maintenance_text(ep, history=remote), "-")
        self.assertEqual(
            endpoint_maintenance_window_count(ep, history=remote),
            0)
        row = status_snapshot(remote, [ep], now=NOW)["endpoints"][0]
        self.assertIsNone(row["depends_on"])
        self.assertEqual(row["maintenance_windows"], [])
        self.assertEqual(row["retries_total"], 0)
        self.assertIs(row["retry_on_failure"], True)

    def test_never_checked_reads_back(self):
        remote = _remote(
            _endpoint(name="ghost", status="UNKNOWN", retries=None,
                      retries_total=0, depends_on="db",
                      last_checked_at=None),
            _db())
        state = remote.check_policy_state("ghost")
        self.assertEqual(state["retries_total"], 0)
        self.assertEqual(state["depends_on"], "db")
        row = status_snapshot(
            remote, [{"name": "ghost"}], now=NOW)["endpoints"][0]
        self.assertEqual(row["retries_total"], 0)
        self.assertIs(row["retry_on_failure"], False)
        self.assertEqual(row["depends_on"], "db")
        self.assertEqual(row["maintenance_windows"], WINDOWS)

    def test_reload_leftovers_are_not_contradictions(self):
        # A reload can drop the dependency / windows while the
        # recorded SKIPPED / MAINTENANCE round still stands,
        # and retries can be turned off after retries were
        # spent — exactly as a local row reports them.
        remote = _remote(
            _endpoint(depends_on=None, maintenance_windows=[]),
            _db(status="MAINTENANCE", retries=0))
        self.assertIsNotNone(remote.check_policy_state("api"))
        self.assertIsNotNone(remote.check_policy_state("db"))
        self.assertEqual(remote.retries_total("api"), 3)

    def test_malformed_or_contradictory_stays_unjudged(self):
        for overrides in (
            {"retries_total": -1},
            {"retries_total": "3"},
            {"retries_total": 3.0},
            {"retries_total": True},
            {"retries_total": None},
            {"retry_on_failure": "false"},
            {"retry_on_failure": 0},
            {"retry_on_failure": None},
            {"depends_on": 42},
            {"depends_on": ""},
            {"depends_on": "api"},      # depends on itself
            {"depends_on": "ghost"},    # not in the snapshot
            {"maintenance_windows": None},
            {"maintenance_windows": "sat"},
            {"maintenance_windows": [{"start": "02:00"}]},
            {"maintenance_windows": [
                {"start": "02:00", "end": "02:00", "days": "sat"}]},
            {"maintenance_windows": [
                {"start": "25:00", "end": "04:00", "days": "sat"}]},
            {"maintenance_windows": [
                {"start": "02:00", "end": "04:00", "days": "funday"}]},
            {"maintenance_windows": [
                {"start": "02:00", "end": "04:00", "days": "sat",
                 "tz": "UTC"}]},
            {"maintenance_windows": ["sat 02:00-04:00"]},
            # No check ever ran, yet retries were spent; or the
            # total is smaller than the last check alone spent.
            {"status": "UNKNOWN", "retries": None},
            {"retries": 1, "retries_total": 0},
        ):
            with self.subTest(overrides=overrides):
                remote = _remote(_endpoint(**overrides), _db())
                self.assertIsNone(remote.check_policy_state("api"))
                self.assertIsNone(remote.retries_total("api"))
                ep = {"name": "api"}
                self.assertEqual(
                    endpoint_depends_on_text(ep, history=remote),
                    "-")
                self.assertEqual(
                    endpoint_maintenance_text(ep, history=remote),
                    "-")
                row = status_snapshot(
                    remote, [ep], now=NOW)["endpoints"][0]
                self.assertIsNone(row["depends_on"])
                self.assertEqual(row["maintenance_windows"], [])
                self.assertIsNone(row["retries_total"])
                # The retry setting has a default, like the
                # alert threshold: unreadable reads as on.
                self.assertIs(row["retry_on_failure"], True)
                cur = remote.current("api")
                if cur is not None:
                    self.assertIsNone(cur["depends_on"])

    def test_dependency_cycle_stays_unjudged(self):
        # api -> db -> api: config load rejects a cycle, so
        # neither endpoint's policy can be judged.
        remote = _remote(_endpoint(), _db(depends_on="api"))
        self.assertIsNone(remote.check_policy_state("api"))
        self.assertIsNone(remote.check_policy_state("db"))
        # A chain into a cycle is rejected the same way.
        web = _endpoint(name="web", depends_on="api")
        remote = _remote(web, _endpoint(), _db(depends_on="api"))
        self.assertIsNone(remote.check_policy_state("web"))

    def test_missing_policy_fields_are_unknown(self):
        # An older snapshot carries no policy fields at all:
        # unknown, not "0 spent, retries on, no dependency".
        ep = _endpoint()
        for key in ("retries_total", "retry_on_failure",
                    "depends_on", "maintenance_windows"):
            del ep[key]
        remote = _remote(ep, _db())
        self.assertIsNone(remote.check_policy_state("api"))
        self.assertIsNone(remote.retries_total("api"))
        self.assertIsNone(remote.current("api")["depends_on"])
        # A partial set is not judged either.
        for key in ("retries_total", "retry_on_failure",
                    "depends_on", "maintenance_windows"):
            partial = _endpoint()
            del partial[key]
            self.assertIsNone(
                _remote(partial, _db()).check_policy_state("api"),
                key)

    def test_caller_config_wins_field_by_field(self):
        # Explicit config beats a scraped snapshot, field by
        # field; a field the caller leaves unset still falls
        # back to the reported one.
        remote = _remote()
        ep = {"name": "api", "depends_on": "cache",
              "maintenance_windows": [
                  {"start": "01:00", "end": "02:00", "days": None}],
              "retry_on_failure": True}
        self.assertEqual(
            endpoint_depends_on_text(ep, history=remote), "cache")
        self.assertEqual(
            endpoint_maintenance_text(ep, history=remote),
            "daily 01:00–02:00")
        self.assertEqual(
            endpoint_maintenance_window_count(ep, history=remote),
            1)
        row = status_snapshot(remote, [ep],
                              now=NOW)["endpoints"][0]
        self.assertEqual(row["depends_on"], "cache")
        self.assertEqual(row["maintenance_windows"], [
            {"start": "01:00", "end": "02:00", "days": None}])
        self.assertIs(row["retry_on_failure"], True)
        # The total is the history's, not config: still reported.
        self.assertEqual(row["retries_total"], 3)
        partial = {"name": "api", "depends_on": "cache"}
        row = status_snapshot(remote, [partial],
                              now=NOW)["endpoints"][0]
        self.assertEqual(row["depends_on"], "cache")
        self.assertEqual(row["maintenance_windows"], WINDOWS)
        self.assertIs(row["retry_on_failure"], False)

    def test_metrics_carry_the_reported_state(self):
        remote = _remote()
        metrics = render_metrics(
            remote, [{"name": "api"}, {"name": "db"}], now=NOW)
        self.assertIn(
            'healthcheck_retries_total{name="api"} 3', metrics)
        self.assertIn(
            'healthcheck_retry_on_failure{name="api"} 0', metrics)
        self.assertIn(
            'healthcheck_depends_on{name="api",depends_on="db"} 1',
            metrics)
        self.assertIn(
            'healthcheck_maintenance_windows{name="api"} 2',
            metrics)
        self.assertIn(
            'healthcheck_maintenance_windows{name="db"} 0',
            metrics)
        # Caller config wins over the reported state there too.
        metrics = render_metrics(
            remote,
            [{"name": "api", "depends_on": "cache",
              "retry_on_failure": True,
              "maintenance_windows": [
                  {"start": "01:00", "end": "02:00"}]}],
            now=NOW)
        self.assertIn(
            'healthcheck_depends_on{name="api",'
            'depends_on="cache"} 1', metrics)
        self.assertIn(
            'healthcheck_retry_on_failure{name="api"} 1', metrics)
        self.assertIn(
            'healthcheck_maintenance_windows{name="api"} 1',
            metrics)
        # An unreadable snapshot omits the total and the
        # dependency rather than inventing figures; the retry
        # gauge falls back to its default, like the API row.
        bad = _remote(_endpoint(retries_total=-1), _db())
        metrics = render_metrics(bad, [{"name": "api"}], now=NOW)
        self.assertNotIn(
            'healthcheck_retries_total{name="api"}', metrics)
        self.assertNotIn('healthcheck_depends_on{name="api"',
                         metrics)
        self.assertIn(
            'healthcheck_retry_on_failure{name="api"} 1', metrics)

    def test_local_history_has_no_reported_state(self):
        # A recorded history judges from the endpoint's config
        # and its checks, unchanged by the read-back; the
        # helpers still work without a history at all.
        hist = History()
        hist.record(CheckResult(
            name="api", ok=True, latency_ms=10.0, retries=1,
            checked_at=NOW))
        self.assertIsNone(hist.check_policy_state("api"))
        self.assertEqual(hist.retries_total("api"), 1)
        self.assertEqual(hist.retries_total("ghost"), 0)
        ep = {"name": "api"}
        self.assertEqual(endpoint_depends_on_text(ep), "-")
        self.assertEqual(endpoint_maintenance_text(ep), "-")
        self.assertEqual(endpoint_maintenance_window_count(ep), 0)
        configured = {"name": "api", "depends_on": "db",
                      "maintenance_windows": WINDOWS}
        self.assertEqual(
            endpoint_depends_on_text(configured, history=hist),
            "db")
        self.assertEqual(
            endpoint_maintenance_window_count(
                configured, history=hist), 2)
        row = status_snapshot(hist, [configured],
                              now=NOW)["endpoints"][0]
        self.assertEqual(row["retries_total"], 1)
        self.assertIs(row["retry_on_failure"], True)

    def test_round_trip_through_a_generated_snapshot(self):
        # A payload this code generated reads back whole, and a
        # re-served row keeps the total, retry setting,
        # dependency and windows it was scraped with —
        # never-checked and skipped endpoints included.
        hist = History()
        hist.record(CheckResult(
            name="db", ok=False, latency_ms=5.0, retries=1,
            checked_at=NOW))
        hist.record(CheckResult(
            name="db", ok=True, latency_ms=5.0, retries=1,
            checked_at=NOW + 60))
        hist.record(CheckResult(
            name="api", ok=False, latency_ms=0.0, skipped=True,
            depends_on="db", checked_at=NOW))
        endpoints = [
            {"name": "db", "type": "tcp"},
            {"name": "api", "depends_on": "db",
             "retry_on_failure": False,
             "maintenance_windows": copy.deepcopy(WINDOWS)},
            {"name": "ghost", "depends_on": "db"},
        ]
        payload = status_snapshot(hist, endpoints, now=NOW)
        remote = ApiStatusHistory(copy.deepcopy(payload))
        for row in payload["endpoints"]:
            name = row["name"]
            state = remote.check_policy_state(name)
            self.assertIsNotNone(state, name)
            for key in ("retries_total", "retry_on_failure",
                        "depends_on", "maintenance_windows"):
                self.assertEqual(state[key], row[key],
                                 f"{name} {key}")
        after = status_snapshot(
            remote, [{"name": ep["name"]} for ep in endpoints],
            now=NOW)
        for before, row in zip(payload["endpoints"],
                               after["endpoints"]):
            for key in ("retries_total", "retry_on_failure",
                        "depends_on", "maintenance_windows"):
                self.assertEqual(row[key], before[key],
                                 f"{before['name']} {key}")


if __name__ == "__main__":
    unittest.main()
