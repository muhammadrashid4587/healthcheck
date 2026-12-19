"""Tests for reading the HTTP request fields back in a remote
snapshot (`ApiStatusHistory`).

0.171.0 read the down-alert fields back, but a remote
status-page source scraping `GET /api/status` still showed "-"
in its Method, Headers and HTTP status columns: its endpoints
carry no config, though the payload carried `method`, `headers`
(the names only) and `expect_status` all along. 0.172.0 reads
those back, so the columns render like a local endpoint's. An
older snapshot without the fields, or a malformed or
self-contradictory one, stays "-" — nothing is invented. The
actual status code is a per-check fact and is not read back
yet, so the HTTP status cell shows "expected 204, got -".
"""

import copy
import unittest

from healthcheck.checker import CheckResult
from healthcheck.remote import ApiStatusHistory
from healthcheck.server import (endpoint_headers_text,
                                endpoint_http_status_text,
                                endpoint_method_text,
                                render_dashboard, status_snapshot)
from healthcheck.statuspage import render_status_page
from healthcheck.store import History

NOW = 1_700_000_000.0


def _endpoint(**overrides):
    # A HEAD-checked endpoint behind auth, asserting on 204 — a
    # payload this code could generate.
    ep = {
        "name": "web", "status": "UP", "type": "http",
        "method": "HEAD",
        "headers": ["Authorization", "X-Api-Key"],
        "expect_status": 204,
        "status_code": 204,
        "last_checked_at": NOW,
    }
    ep.update(overrides)
    return ep


def _remote(*endpoints, generated_at=NOW):
    return ApiStatusHistory({"generated_at": generated_at,
                             "endpoints": list(endpoints)})


class RemoteHttpRequestStateTests(unittest.TestCase):
    def test_reported_state_is_read_back(self):
        remote = _remote(_endpoint())
        self.assertEqual(remote.http_request_state("web"), {
            "method": "HEAD",
            "headers": ["Authorization", "X-Api-Key"],
            "expect_status": 204})
        self.assertIsNone(remote.http_request_state("ghost"))

    def test_columns_render_like_a_local_endpoint(self):
        # The status page hands a remote source bare endpoints
        # ({"name": ...} — no config), and the columns still
        # render; the actual code is not read back, so the HTTP
        # status cell shows the expected code against "-".
        remote = _remote(_endpoint())
        cells = ("<td>HEAD</td><td>Authorization, X-Api-Key</td>"
                 "<td>expected 204, got -</td>")
        page = render_status_page(
            History(), [], now=NOW,
            extra_sources=[("eu-west", remote, [{"name": "web"}])])
        self.assertIn(cells, page)
        dashboard = render_dashboard(remote, [{"name": "web"}],
                                     now=NOW)
        self.assertIn(cells, dashboard)

    def test_explicit_nulls_are_a_reported_state(self):
        # Default GET, no extra headers, any 2xx/3xx: a reported
        # state, and the columns show "-" for that reason instead
        # of for want of the fields.
        remote = _remote(_endpoint(
            method=None, headers=None, expect_status=None))
        self.assertEqual(remote.http_request_state("web"), {
            "method": None, "headers": None, "expect_status": None})
        ep = {"name": "web"}
        self.assertEqual(
            endpoint_method_text(ep, history=remote), "-")
        self.assertEqual(
            endpoint_headers_text(ep, history=remote), "-")
        self.assertEqual(
            endpoint_http_status_text(ep, None, history=remote),
            "-")

    def test_tcp_nulls_read_back(self):
        remote = _remote(_endpoint(
            type="tcp", method=None, headers=None,
            expect_status=None))
        self.assertEqual(remote.http_request_state("web"), {
            "method": None, "headers": None, "expect_status": None})

    def test_method_is_normalized_and_headers_sorted(self):
        remote = _remote(_endpoint(
            method="head", headers=["X-Api-Key", "Authorization"]))
        self.assertEqual(remote.http_request_state("web"), {
            "method": "HEAD",
            "headers": ["Authorization", "X-Api-Key"],
            "expect_status": 204})

    def test_malformed_or_contradictory_stays_unjudged(self):
        for overrides in (
            {"method": "FETCH"},
            {"method": ""},
            {"method": 204},
            {"method": True},
            {"headers": "Authorization"},
            {"headers": {"Authorization": "secret"}},
            {"headers": []},
            {"headers": [""]},
            {"headers": ["  "]},
            {"headers": [42]},
            {"headers": ["Authorization", "Authorization"]},
            {"expect_status": 99},
            {"expect_status": 600},
            {"expect_status": "204"},
            {"expect_status": 204.0},
            {"expect_status": True},
            # Request config beside a type config load rejects
            # it on, or an unknown type outright.
            {"type": "tcp"},
            {"type": "udp"},
            {"type": None},
        ):
            with self.subTest(overrides=overrides):
                remote = _remote(_endpoint(**overrides))
                self.assertIsNone(remote.http_request_state("web"))
                ep = {"name": "web"}
                self.assertEqual(
                    endpoint_method_text(ep, history=remote), "-")
                self.assertEqual(
                    endpoint_headers_text(ep, history=remote), "-")
                self.assertEqual(
                    endpoint_http_status_text(
                        ep, None, history=remote), "-")

    def test_missing_request_fields_are_unknown(self):
        # An older snapshot carries no request fields at all:
        # unknown, not "default GET, no headers, any status".
        ep = _endpoint()
        for key in ("method", "headers", "expect_status"):
            del ep[key]
        self.assertIsNone(_remote(ep).http_request_state("web"))
        # A partial set is not judged either.
        for key in ("method", "headers", "expect_status"):
            partial = _endpoint()
            del partial[key]
            self.assertIsNone(
                _remote(partial).http_request_state("web"), key)

    def test_caller_config_wins_over_reported(self):
        # Explicit config beats a scraped snapshot, field by
        # field; a field the caller leaves unset still falls
        # back to the reported one.
        remote = _remote(_endpoint())
        ep = {"name": "web", "method": "POST",
              "headers": {"X-Trace": "1"}, "expect_status": 200}
        self.assertEqual(
            endpoint_method_text(ep, history=remote), "POST")
        self.assertEqual(
            endpoint_headers_text(ep, history=remote), "X-Trace")
        self.assertEqual(
            endpoint_http_status_text(
                ep, {"status_code": 200}, history=remote),
            "expected 200, got 200")
        row = status_snapshot(remote, [ep],
                              now=NOW)["endpoints"][0]
        self.assertEqual(row["method"], "POST")
        self.assertEqual(row["headers"], ["X-Trace"])
        self.assertEqual(row["expect_status"], 200)
        partial = {"name": "web", "method": "POST"}
        self.assertEqual(
            endpoint_headers_text(partial, history=remote),
            "Authorization, X-Api-Key")
        row = status_snapshot(remote, [partial],
                              now=NOW)["endpoints"][0]
        self.assertEqual(row["method"], "POST")
        self.assertEqual(row["headers"],
                         ["Authorization", "X-Api-Key"])
        self.assertEqual(row["expect_status"], 204)

    def test_local_history_has_no_reported_state(self):
        # A recorded history judges from the endpoint's config,
        # unchanged by the read-back; the helpers still work
        # without a history at all.
        hist = History()
        self.assertIsNone(hist.http_request_state("web"))
        ep = {"name": "web"}
        self.assertEqual(endpoint_method_text(ep), "-")
        self.assertEqual(endpoint_headers_text(ep), "-")
        self.assertEqual(endpoint_http_status_text(ep, None), "-")
        configured = {"name": "web", "method": "HEAD",
                      "headers": {"Authorization": "secret"},
                      "expect_status": 204}
        self.assertEqual(
            endpoint_method_text(configured, history=hist), "HEAD")
        self.assertEqual(
            endpoint_headers_text(configured, history=hist),
            "Authorization")
        self.assertEqual(
            endpoint_http_status_text(
                configured, {"status_code": 204}, history=hist),
            "expected 204, got 204")

    def test_round_trip_through_a_generated_snapshot(self):
        # A payload this code generated reads back whole, and a
        # re-served row keeps the method, header names and
        # expected status it was scraped with. Header values
        # never enter the payload in the first place.
        hist = History()
        hist.record(CheckResult(
            name="api", ok=True, latency_ms=10.0, status_code=204,
            checked_at=NOW))
        hist.record(CheckResult(
            name="web", ok=True, latency_ms=10.0, status_code=200,
            checked_at=NOW))
        endpoints = [
            {"name": "api", "method": "HEAD",
             "headers": {"X-Api-Key": "secret",
                         "Authorization": "secret"},
             "expect_status": 204},
            {"name": "web"},
            {"name": "db", "type": "tcp"},
        ]
        payload = status_snapshot(hist, endpoints, now=NOW)
        self.assertNotIn("secret", repr(payload))
        remote = ApiStatusHistory(copy.deepcopy(payload))
        for row in payload["endpoints"]:
            name = row["name"]
            state = remote.http_request_state(name)
            self.assertIsNotNone(state, name)
            for key in ("method", "headers", "expect_status"):
                self.assertEqual(state[key], row[key],
                                 f"{name} {key}")
        after = status_snapshot(
            remote, [{"name": ep["name"]} for ep in endpoints],
            now=NOW)
        for before, row in zip(payload["endpoints"],
                               after["endpoints"]):
            for key in ("method", "headers", "expect_status"):
                self.assertEqual(row[key], before[key],
                                 f"{before['name']} {key}")


if __name__ == "__main__":
    unittest.main()
