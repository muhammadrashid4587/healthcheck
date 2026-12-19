"""Tests for reading `last_error` back in a remote snapshot
(`ApiStatusHistory`).

0.176.0 read the downtime / incident aggregates back, but a
remote source's Last error column still showed "-" — its
history has no per-check records — though the payload carried
`last_error` all along. 0.177.0 reads it back, so the column
and a re-served row keep the error they were scraped with,
staying after a later success like a local endpoint's. An
older snapshot without the field, or a malformed or
self-contradictory one, falls back to "-".
"""

import copy
import unittest

from healthcheck.checker import CheckResult
from healthcheck.remote import ApiStatusHistory
from healthcheck.server import status_snapshot
from healthcheck.statuspage import render_status_page
from healthcheck.store import History

NOW = 1_700_000_000.0


def _endpoint(name="api", **overrides):
    ep = {
        "name": name, "status": "UP",
        "latency_ms": 12.0, "last_checked_at": NOW,
        "last_error": "connection refused",
    }
    ep.update(overrides)
    return ep


def _remote(*endpoints, generated_at=NOW):
    if not endpoints:
        endpoints = (
            _endpoint(),
            _endpoint("db", status="DOWN",
                      last_error="HTTP 503"),
            _endpoint("quiet", last_error=None),
        )
    return ApiStatusHistory({"generated_at": generated_at,
                             "endpoints": list(endpoints)})


class RemoteLastErrorTests(unittest.TestCase):
    def test_reported_error_is_read_back(self):
        remote = _remote()
        self.assertEqual(
            remote.last_error_state("api"),
            {"last_error": "connection refused"})
        self.assertEqual(remote.last_error("api"),
                         "connection refused")
        self.assertEqual(remote.last_error("db"), "HTTP 503")
        # Explicit null is a reported state: never failed.
        self.assertEqual(remote.last_error_state("quiet"),
                         {"last_error": None})
        self.assertIsNone(remote.last_error("quiet"))
        self.assertIsNone(remote.last_error_state("ghost"))
        self.assertIsNone(remote.last_error("ghost"))

    def test_down_entry_carries_the_error_recovered_does_not(self):
        remote = _remote()
        # A DOWN endpoint's most recent check is the failed
        # one, so the synthesised entry carries its error
        # like a recorded check; a recovered (UP) endpoint's
        # error belongs to an older check, so its entry does
        # not claim it.
        self.assertEqual(remote.current("db")["error"], "HTTP 503")
        self.assertIsNone(remote.current("api")["error"])

    def test_error_survives_skip_and_maintenance_statuses(self):
        # Skips and maintenance rounds never failed, so they
        # neither set nor clear the last error.
        for status in ("SKIPPED", "MAINTENANCE"):
            with self.subTest(status=status):
                remote = _remote(_endpoint(status=status))
                self.assertEqual(remote.last_error("api"),
                                 "connection refused")

    def test_empty_string_is_carried_verbatim(self):
        # A check whose exception stringified empty records
        # exactly that; the opaque string reads back as-is.
        remote = _remote(_endpoint(last_error=""))
        self.assertEqual(remote.last_error_state("api"),
                         {"last_error": ""})
        self.assertEqual(remote.last_error("api"), "")

    def test_older_snapshot_reports_no_state(self):
        older = _endpoint()
        del older["last_error"]
        remote = _remote(older)
        self.assertIsNone(remote.last_error_state("api"))
        self.assertIsNone(remote.last_error("api"))

    def test_malformed_snapshots_report_no_state(self):
        cases = [
            _endpoint(last_error=503),
            _endpoint(last_error=True),
            _endpoint(last_error=["connection refused"]),
            # An error beside a never-checked status.
            _endpoint(status="UNKNOWN"),
            # No error beside a failure the snapshot itself
            # reports: a confirmed outage, a fail streak, or
            # a reported incident.
            _endpoint(status="DOWN", last_error=None),
            _endpoint(last_error=None, consecutive_failures=2),
            _endpoint(last_error=None, recent_incidents=[
                {"start": NOW - 3600, "end": NOW - 3000,
                 "checks": 2, "ongoing": False,
                 "duration_s": 600.0}]),
        ]
        for ep in cases:
            with self.subTest(ep=ep):
                remote = _remote(ep)
                self.assertIsNone(remote.last_error_state("api"))
                self.assertIsNone(remote.last_error("api"))

    def test_unreadable_figures_do_not_fail_the_error(self):
        # Only readable figures are judged against the
        # error; a malformed streak fails its own state.
        remote = _remote(_endpoint(
            last_error=None, consecutive_failures="two",
            recent_incidents="not-a-list"))
        self.assertEqual(remote.last_error_state("api"),
                         {"last_error": None})

    def test_reserved_row_keeps_the_error(self):
        remote = _remote()
        rows = {row["name"]: row for row in status_snapshot(
            remote, [{"name": "api"}, {"name": "db"},
                     {"name": "quiet"}], now=NOW)["endpoints"]}
        self.assertEqual(rows["api"]["last_error"],
                         "connection refused")
        self.assertEqual(rows["db"]["last_error"], "HTTP 503")
        self.assertIsNone(rows["quiet"]["last_error"])

    def test_status_page_remote_section_shows_it(self):
        page = render_status_page(
            History(), [], now=NOW,
            extra_sources=[("eu-west", _remote(
                _endpoint(last_error='bad <script> & "quote"'),
                _endpoint("db", status="DOWN",
                          last_error="HTTP 503"),
                _endpoint("quiet", last_error=None)),
                [{"name": "api"}, {"name": "db"},
                 {"name": "quiet"}])])
        # Escaped, never raw HTML, like a local endpoint's.
        self.assertIn(
            "<td>bad &lt;script&gt; &amp; &quot;quote&quot;</td>",
            page)
        self.assertNotIn("<script>", page)
        self.assertIn("<td>HTTP 503</td>", page)

    def test_local_history_has_no_reported_state(self):
        hist = History()
        hist.record(CheckResult(name="api", ok=False,
                                latency_ms=10.0,
                                error="connection refused",
                                checked_at=NOW))
        self.assertIsNone(hist.last_error_state("api"))
        self.assertEqual(hist.last_error("api"),
                         "connection refused")

    def test_round_trip_through_a_generated_snapshot(self):
        # A payload this code generated reads back whole —
        # a recovered endpoint keeping its error, a DOWN one,
        # a never-failed one, a never-checked one, and one
        # whose only rounds are a skip / maintenance after a
        # failure — and a re-served row keeps the error it
        # was scraped with.
        hist = History()

        def record(name, ok, at, error=None, **flags):
            hist.record(CheckResult(
                name=name, ok=ok, latency_ms=10.0, error=error,
                checked_at=at, **flags))

        record("api", False, NOW - 3600,
               error="connection refused")
        record("api", True, NOW - 60)
        for i in range(3):
            record("db", False, NOW - 900 + i * 60,
                   error="HTTP 503")
        record("quiet", True, NOW - 60)
        record("app", False, NOW - 3600, error="HTTP 500")
        record("app", False, NOW - 60,
               error="skipped: dependency 'db' is not up",
               skipped=True, depends_on="db")
        endpoints = [{"name": name} for name in
                     ("api", "db", "quiet", "ghost", "app")]
        payload = status_snapshot(hist, endpoints, now=NOW)
        remote = ApiStatusHistory(copy.deepcopy(payload))
        for row in payload["endpoints"]:
            state = remote.last_error_state(row["name"])
            self.assertIsNotNone(state, row["name"])
            self.assertEqual(state["last_error"],
                             row["last_error"], row["name"])
            self.assertEqual(remote.last_error(row["name"]),
                             row["last_error"], row["name"])
        after = status_snapshot(remote, endpoints, now=NOW)
        for before, row in zip(payload["endpoints"],
                               after["endpoints"]):
            self.assertEqual(row["last_error"],
                             before["last_error"], before["name"])


if __name__ == "__main__":
    unittest.main()
