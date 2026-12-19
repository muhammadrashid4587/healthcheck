"""Tests for reading the endpoint `type` back in a remote
snapshot (`ApiStatusHistory`).

0.174.0 read the check-policy fields back, but a remote
source's endpoints carry no config, so a re-served row (and
the `healthcheck_type` gauge) still reported every remote
endpoint as the bare-endpoint default `http` — a TCP connect
check included — though the payload carried `type` all
along. 0.175.0 reads it back, so the row and gauge keep the
kind they were scraped with. An older snapshot without the
field, or a malformed one, falls back to that same `http`
default, like the retry setting falls back to on; an
explicit null is a reported state and stays null.
"""

import copy
import unittest

from healthcheck.remote import ApiStatusHistory
from healthcheck.server import (endpoint_type, render_metrics,
                                status_snapshot)
from healthcheck.store import History

NOW = 1_700_000_000.0


def _endpoint(name="api", **overrides):
    ep = {
        "name": name, "status": "UP", "type": "http",
        "latency_ms": 12.0, "last_checked_at": NOW,
    }
    ep.update(overrides)
    return ep


def _remote(*endpoints, generated_at=NOW):
    if not endpoints:
        endpoints = (_endpoint(),
                     _endpoint("db", type="tcp"),
                     _endpoint("odd", type=None))
    return ApiStatusHistory({"generated_at": generated_at,
                             "endpoints": list(endpoints)})


def _rows(remote, endpoints):
    return {row["name"]: row for row in
            status_snapshot(remote, endpoints,
                            now=NOW)["endpoints"]}


class RemoteTypeTests(unittest.TestCase):
    def test_reported_type_is_read_back(self):
        remote = _remote()
        self.assertEqual(remote.endpoint_type_state("api"),
                         {"type": "http"})
        self.assertEqual(remote.endpoint_type_state("db"),
                         {"type": "tcp"})
        # Explicit null is a reported state: the generating
        # instance reports it for an unknown kind.
        self.assertEqual(remote.endpoint_type_state("odd"),
                         {"type": None})
        self.assertIsNone(remote.endpoint_type_state("ghost"))

    def test_older_and_malformed_snapshots_report_no_state(self):
        older = _endpoint()
        del older["type"]
        self.assertIsNone(
            _remote(older).endpoint_type_state("api"))
        for bad in ("udp", "HTTP", "Tcp", "", 42, True,
                    ["tcp"], {"kind": "tcp"}):
            with self.subTest(type=bad):
                remote = _remote(_endpoint(type=bad))
                self.assertIsNone(
                    remote.endpoint_type_state("api"))

    def test_reserved_row_keeps_the_reported_kind(self):
        remote = _remote()
        rows = _rows(remote, [{"name": "api"}, {"name": "db"},
                              {"name": "odd"}])
        self.assertEqual(rows["api"]["type"], "http")
        self.assertEqual(rows["db"]["type"], "tcp")
        self.assertIsNone(rows["odd"]["type"])

    def test_caller_type_wins_over_the_reported_kind(self):
        remote = _remote()
        rows = _rows(remote, [
            {"name": "api", "type": "tcp"},
            {"name": "db", "type": "http"},
            # Even an unknown caller type wins: it reads as
            # null, never as the reported kind.
            {"name": "odd", "type": "udp"},
        ])
        self.assertEqual(rows["api"]["type"], "tcp")
        self.assertEqual(rows["db"]["type"], "http")
        self.assertIsNone(rows["odd"]["type"])
        self.assertEqual(
            endpoint_type({"name": "db"}, history=remote), "tcp")
        self.assertIsNone(
            endpoint_type({"name": "db", "type": None},
                          history=remote))

    def test_unknown_kind_falls_back_to_the_http_default(self):
        # No reported state — older or malformed snapshot —
        # and the row and gauge keep the bare-endpoint
        # default, like the retry setting defaults on.
        older = _endpoint("db")
        del older["type"]
        for ep in (older, _endpoint("db", type="udp")):
            with self.subTest(ep=ep):
                remote = _remote(ep)
                rows = _rows(remote, [{"name": "db"}])
                self.assertEqual(rows["db"]["type"], "http")
                metrics = render_metrics(
                    remote, [{"name": "db"}], now=NOW)
                self.assertIn(
                    'healthcheck_type{name="db",type="http"} 1',
                    metrics)

    def test_metrics_carry_the_reported_kind(self):
        remote = _remote()
        metrics = render_metrics(
            remote,
            [{"name": "api"}, {"name": "db"}, {"name": "odd"}],
            now=NOW)
        self.assertIn(
            'healthcheck_type{name="api",type="http"} 1', metrics)
        self.assertIn(
            'healthcheck_type{name="db",type="tcp"} 1', metrics)
        # A reported null has no kind to name: omitted,
        # exactly as the API reports null there.
        self.assertNotIn('healthcheck_type{name="odd"', metrics)
        # Caller config wins over the reported kind there too.
        metrics = render_metrics(
            remote, [{"name": "db", "type": "http"}], now=NOW)
        self.assertIn(
            'healthcheck_type{name="db",type="http"} 1', metrics)
        self.assertNotIn('type="tcp"', metrics)

    def test_tcp_beside_http_fields_drops_them_not_the_kind(self):
        # A method / status code beside tcp is refused by the
        # states that read those back; the kind itself still
        # reads back, so the re-served row is a clean tcp row.
        remote = _remote(_endpoint(
            "db", type="tcp", method="HEAD", headers=None,
            expect_status=204, check_interval_s=None,
            max_latency_ms=None, retries=0, status_code=204))
        self.assertEqual(remote.endpoint_type_state("db"),
                         {"type": "tcp"})
        row = _rows(remote, [{"name": "db"}])["db"]
        self.assertEqual(row["type"], "tcp")
        self.assertIsNone(row["method"])
        self.assertIsNone(row["expect_status"])
        self.assertIsNone(row["status_code"])

    def test_local_history_has_no_reported_state(self):
        hist = History()
        self.assertIsNone(hist.endpoint_type_state("api"))
        self.assertEqual(endpoint_type({"name": "api"}), "http")
        self.assertEqual(
            endpoint_type({"name": "api"}, history=hist), "http")
        self.assertEqual(
            endpoint_type({"name": "db", "type": "tcp"},
                          history=hist), "tcp")
        self.assertIsNone(
            endpoint_type({"name": "x", "type": "udp"},
                          history=hist))
        rows = _rows(hist, [{"name": "api"},
                            {"name": "db", "type": "tcp"},
                            {"name": "x", "type": "udp"}])
        self.assertEqual(rows["api"]["type"], "http")
        self.assertEqual(rows["db"]["type"], "tcp")
        self.assertIsNone(rows["x"]["type"])

    def test_round_trip_through_a_generated_snapshot(self):
        # A payload this code generated reads back whole —
        # defaulted http, tcp, and unknown-as-null included —
        # and a re-served row keeps the kind it was scraped
        # with.
        endpoints = [{"name": "api"},
                     {"name": "db", "type": "tcp"},
                     {"name": "odd", "type": "udp"}]
        payload = status_snapshot(History(), endpoints, now=NOW)
        self.assertEqual(
            [row["type"] for row in payload["endpoints"]],
            ["http", "tcp", None])
        remote = ApiStatusHistory(copy.deepcopy(payload))
        for row in payload["endpoints"]:
            self.assertEqual(
                remote.endpoint_type_state(row["name"]),
                {"type": row["type"]}, row["name"])
        after = status_snapshot(
            remote, [{"name": ep["name"]} for ep in endpoints],
            now=NOW)
        for before, row in zip(payload["endpoints"],
                               after["endpoints"]):
            self.assertEqual(row["type"], before["type"],
                             before["name"])


if __name__ == "__main__":
    unittest.main()
