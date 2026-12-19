"""Tests for reading the check interval / latency budget /
retries / actual status code back in a remote snapshot
(`ApiStatusHistory`).

0.172.0 read the HTTP request fields back, but a remote
status-page source scraping `GET /api/status` still showed "-"
in its Latency budget, Check every and Retries columns, and
"expected 204, got -" for HTTP status: its endpoints carry no
config and its history no per-check records, though the payload
carried `check_interval_s`, `max_latency_ms`, `retries` and
`status_code` all along. 0.173.0 reads those back, so the
columns render like a local endpoint's. An older snapshot
without the fields, or a malformed or self-contradictory one,
stays "-" — nothing is invented, retries included.
"""

import copy
import math
import unittest

from healthcheck.checker import CheckResult
from healthcheck.remote import ApiStatusHistory
from healthcheck.server import (endpoint_check_interval_text,
                                endpoint_http_status_text,
                                endpoint_latency_budget_text,
                                endpoint_retries_text,
                                render_dashboard, render_metrics,
                                status_snapshot)
from healthcheck.statuspage import render_status_page
from healthcheck.store import History

NOW = 1_700_000_000.0


def _endpoint(**overrides):
    # A HEAD-checked endpoint asserting on 204, on its own 60 s
    # cadence with a 500 ms budget, whose last check only passed
    # on the retry — a payload this code could generate.
    ep = {
        "name": "web", "status": "UP", "type": "http",
        "method": "HEAD", "headers": ["Authorization"],
        "expect_status": 204, "status_code": 204,
        "check_interval_s": 60, "max_latency_ms": 500,
        "retries": 1, "latency_ms": 12.3,
        "last_checked_at": NOW,
    }
    ep.update(overrides)
    return ep


def _remote(*endpoints, generated_at=NOW):
    return ApiStatusHistory({"generated_at": generated_at,
                             "endpoints": list(endpoints)})


class RemoteCheckStateTests(unittest.TestCase):
    def test_reported_state_is_read_back(self):
        remote = _remote(_endpoint())
        self.assertEqual(remote.check_state("web"), {
            "check_interval_s": 60, "max_latency_ms": 500,
            "retries": 1, "status_code": 204})
        self.assertIsNone(remote.check_state("ghost"))
        # The synthesised current entry carries the reported
        # last-check facts like a recorded one.
        cur = remote.current("web")
        self.assertEqual(cur["status_code"], 204)
        self.assertEqual(cur["retries"], 1)

    def test_columns_render_like_a_local_endpoint(self):
        # The status page hands a remote source bare endpoints
        # ({"name": ...} — no config), and the columns still
        # render, HTTP status with the actual code included.
        remote = _remote(_endpoint())
        cells = ("<td>500 ms</td><td>60 s</td><td>1</td>")
        page = render_status_page(
            History(), [], now=NOW,
            extra_sources=[("eu-west", remote, [{"name": "web"}])])
        self.assertIn(cells, page)
        self.assertIn("<td>expected 204, got 204</td>", page)
        dashboard = render_dashboard(remote, [{"name": "web"}],
                                     now=NOW)
        self.assertIn(cells, dashboard)
        self.assertIn("<td>expected 204, got 204</td>", dashboard)

    def test_explicit_nulls_are_a_reported_state(self):
        # Global interval, no budget, no code returned: a
        # reported state, and the columns show "-" for that
        # reason instead of for want of the fields. Retries is
        # still a figure once a check ran.
        remote = _remote(_endpoint(
            check_interval_s=None, max_latency_ms=None,
            retries=0, status_code=None))
        self.assertEqual(remote.check_state("web"), {
            "check_interval_s": None, "max_latency_ms": None,
            "retries": 0, "status_code": None})
        ep = {"name": "web"}
        self.assertEqual(
            endpoint_latency_budget_text(ep, history=remote), "-")
        self.assertEqual(
            endpoint_check_interval_text(ep, history=remote), "-")
        self.assertEqual(
            endpoint_retries_text(
                remote.current("web"), ep=ep, history=remote), "0")

    def test_never_checked_and_tcp_read_back(self):
        remote = _remote(
            _endpoint(name="ghost", status="UNKNOWN", retries=None,
                      status_code=None, last_checked_at=None),
            _endpoint(name="db", type="tcp", method=None,
                      headers=None, expect_status=None,
                      status_code=None, retries=0))
        self.assertEqual(remote.check_state("ghost"), {
            "check_interval_s": 60, "max_latency_ms": 500,
            "retries": None, "status_code": None})
        self.assertEqual(remote.check_state("db"), {
            "check_interval_s": 60, "max_latency_ms": 500,
            "retries": 0, "status_code": None})
        # A re-served never-checked row keeps its config and
        # its null retries — never an invented 0.
        row = status_snapshot(
            remote, [{"name": "ghost"}], now=NOW)["endpoints"][0]
        self.assertEqual(row["check_interval_s"], 60)
        self.assertEqual(row["max_latency_ms"], 500)
        self.assertIsNone(row["retries"])
        self.assertIsNone(row["status_code"])

    def test_malformed_or_contradictory_stays_unjudged(self):
        for overrides in (
            {"check_interval_s": 0},
            {"check_interval_s": -60},
            {"check_interval_s": "60"},
            {"check_interval_s": True},
            {"check_interval_s": math.inf},
            {"max_latency_ms": 0},
            {"max_latency_ms": -500},
            {"max_latency_ms": "500"},
            {"max_latency_ms": False},
            {"max_latency_ms": math.nan},
            {"retries": 2},
            {"retries": -1},
            {"retries": "1"},
            {"retries": 1.0},
            {"retries": True},
            {"status_code": 99},
            {"status_code": 600},
            {"status_code": "204"},
            {"status_code": 204.0},
            {"status_code": True},
            # No check ran, yet retries / a code are reported;
            # or a check ran, yet retries is null.
            {"status": "UNKNOWN"},
            {"status": "UNKNOWN", "retries": None},
            {"retries": None},
            {"status": "SKIPPED", "status_code": None},
            {"status": "SKIPPED", "retries": 0},
            {"status": "MAINTENANCE", "retries": 0},
            {"status": "MAINTENANCE", "status_code": None},
            # A code beside a type that returns none, or an
            # unknown type outright.
            {"type": "tcp"},
            {"type": "udp"},
            {"type": None},
        ):
            with self.subTest(overrides=overrides):
                remote = _remote(_endpoint(**overrides))
                self.assertIsNone(remote.check_state("web"))
                ep = {"name": "web"}
                self.assertEqual(
                    endpoint_latency_budget_text(
                        ep, history=remote), "-")
                self.assertEqual(
                    endpoint_check_interval_text(
                        ep, history=remote), "-")
                self.assertEqual(
                    endpoint_retries_text(
                        remote.current("web"), ep=ep,
                        history=remote), "-")
                row = status_snapshot(
                    remote, [ep], now=NOW)["endpoints"][0]
                self.assertIsNone(row["check_interval_s"])
                self.assertIsNone(row["max_latency_ms"])
                self.assertIsNone(row["retries"])
                self.assertIsNone(row["status_code"])

    def test_missing_check_fields_are_unknown(self):
        # An older snapshot carries no check fields at all:
        # unknown, not "global interval, no budget, 0 retries".
        ep = _endpoint()
        for key in ("check_interval_s", "max_latency_ms",
                    "retries", "status_code"):
            del ep[key]
        remote = _remote(ep)
        self.assertIsNone(remote.check_state("web"))
        self.assertIsNone(remote.current("web")["retries"])
        # A partial set is not judged either.
        for key in ("check_interval_s", "max_latency_ms",
                    "retries", "status_code"):
            partial = _endpoint()
            del partial[key]
            self.assertIsNone(
                _remote(partial).check_state("web"), key)

    def test_caller_config_and_recorded_check_win(self):
        # Explicit config beats a scraped snapshot, field by
        # field; a field the caller leaves unset still falls
        # back to the reported one. A recorded check's retries
        # and code likewise win over the reported ones.
        remote = _remote(_endpoint())
        ep = {"name": "web", "check_interval_s": 30,
              "max_latency_ms": 250}
        self.assertEqual(
            endpoint_check_interval_text(ep, history=remote),
            "30 s")
        self.assertEqual(
            endpoint_latency_budget_text(ep, history=remote),
            "250 ms")
        row = status_snapshot(remote, [ep],
                              now=NOW)["endpoints"][0]
        self.assertEqual(row["check_interval_s"], 30)
        self.assertEqual(row["max_latency_ms"], 250)
        self.assertEqual(row["retries"], 1)
        self.assertEqual(row["status_code"], 204)
        partial = {"name": "web", "check_interval_s": 30}
        row = status_snapshot(remote, [partial],
                              now=NOW)["endpoints"][0]
        self.assertEqual(row["check_interval_s"], 30)
        self.assertEqual(row["max_latency_ms"], 500)
        self.assertEqual(
            endpoint_retries_text(
                {"retries": 0}, ep=partial, history=remote), "0")
        self.assertEqual(
            endpoint_http_status_text(
                {"name": "web", "expect_status": 200},
                {"status_code": 200}, history=remote),
            "expected 200, got 200")

    def test_metrics_carry_the_reported_state(self):
        remote = _remote(_endpoint())
        metrics = render_metrics(remote, [{"name": "web"}], now=NOW)
        self.assertIn(
            'healthcheck_max_latency_ms{name="web"} 500', metrics)
        self.assertIn(
            'healthcheck_check_interval_seconds{name="web"} 60',
            metrics)
        self.assertIn(
            'healthcheck_status_code{name="web"} 204', metrics)
        self.assertIn('healthcheck_retries{name="web"} 1', metrics)
        # An unreadable snapshot omits all four rather than
        # inventing figures.
        bad = _remote(_endpoint(retries=2))
        metrics = render_metrics(bad, [{"name": "web"}], now=NOW)
        for series in ("healthcheck_max_latency_ms",
                       "healthcheck_check_interval_seconds",
                       "healthcheck_status_code",
                       "healthcheck_retries{"):
            self.assertNotIn(series + '{name="web"}', metrics)

    def test_local_history_has_no_reported_state(self):
        # A recorded history judges from the endpoint's config
        # and its checks, unchanged by the read-back; the
        # helpers still work without a history at all.
        hist = History()
        self.assertIsNone(hist.check_state("web"))
        ep = {"name": "web"}
        self.assertEqual(endpoint_latency_budget_text(ep), "-")
        self.assertEqual(endpoint_check_interval_text(ep), "-")
        self.assertEqual(endpoint_retries_text(None), "-")
        self.assertEqual(
            endpoint_retries_text({"retries": None}), "-")
        configured = {"name": "web", "check_interval_s": 60,
                      "max_latency_ms": 500}
        self.assertEqual(
            endpoint_check_interval_text(
                configured, history=hist), "60 s")
        self.assertEqual(
            endpoint_latency_budget_text(
                configured, history=hist), "500 ms")
        self.assertEqual(
            endpoint_retries_text(
                {"retries": 1}, ep=configured, history=hist), "1")

    def test_round_trip_through_a_generated_snapshot(self):
        # A payload this code generated reads back whole, and a
        # re-served row keeps the interval, budget, retries and
        # status code it was scraped with — never-checked and
        # TCP endpoints included.
        hist = History()
        hist.record(CheckResult(
            name="api", ok=True, latency_ms=10.0, status_code=204,
            retries=1, checked_at=NOW))
        hist.record(CheckResult(
            name="web", ok=True, latency_ms=10.0, status_code=200,
            checked_at=NOW))
        hist.record(CheckResult(
            name="db", ok=True, latency_ms=5.0, checked_at=NOW))
        endpoints = [
            {"name": "api", "check_interval_s": 60,
             "max_latency_ms": 500},
            {"name": "web"},
            {"name": "db", "type": "tcp", "check_interval_s": 30},
            {"name": "ghost", "max_latency_ms": 100},
        ]
        payload = status_snapshot(hist, endpoints, now=NOW)
        remote = ApiStatusHistory(copy.deepcopy(payload))
        for row in payload["endpoints"]:
            name = row["name"]
            state = remote.check_state(name)
            self.assertIsNotNone(state, name)
            for key in ("check_interval_s", "max_latency_ms",
                        "retries", "status_code"):
                self.assertEqual(state[key], row[key],
                                 f"{name} {key}")
        after = status_snapshot(
            remote, [{"name": ep["name"]} for ep in endpoints],
            now=NOW)
        for before, row in zip(payload["endpoints"],
                               after["endpoints"]):
            for key in ("check_interval_s", "max_latency_ms",
                        "retries", "status_code"):
                self.assertEqual(row[key], before[key],
                                 f"{before['name']} {key}")


if __name__ == "__main__":
    unittest.main()
