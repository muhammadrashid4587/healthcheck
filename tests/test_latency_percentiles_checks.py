"""Tests for `latency_percentiles_checks` in GET /api/status.

The dashboard / static-page percentiles column gained "(N
checks)" in 0.164.0, but the JSON payload still carried just
the figures, so a script could not weight them — and a remote
status-page source, which scrapes exactly this payload, had to
leave its figures bare. Each endpoint now also carries
`latency_percentiles_checks` beside `latency_percentiles`: the
count of latency readings behind the figures, over the same
window, 0 when none ran. A remote snapshot carrying the count
shows it in its percentiles column; an older snapshot without
it stays bare, and no count is invented.
"""

import unittest

from healthcheck.checker import CheckResult
from healthcheck.remote import ApiStatusHistory
from healthcheck.server import latency_percentiles_text, status_snapshot
from healthcheck.statuspage import render_status_page
from healthcheck.store import History

NOW = 1_700_000_000.0


def _result(name, latency, at, ok=True, **kwargs):
    return CheckResult(name=name, ok=ok, latency_ms=latency,
                       checked_at=at, **kwargs)


def _history():
    hist = History()
    # Outside the 24-hour window: must not count.
    hist.record(_result("api", 999.0, NOW - 25 * 3600))
    for i, latency in enumerate((10.0, 20.0, 30.0)):
        hist.record(_result("api", latency, NOW - 60 + i))
    # A failed check still ran: its latency counts.
    hist.record(_result("api", 40.0, NOW, ok=False))
    # Skips and maintenance never ran: no latency, no count.
    hist.record(_result("api", 888.0, NOW, ok=False, skipped=True,
                        depends_on="db"))
    hist.record(_result("api", 777.0, NOW, ok=False, maintenance=True))
    hist.record(_result("one", 100.0, NOW))
    return hist


ENDPOINTS = [{"name": "api"}, {"name": "one"}, {"name": "ghost"}]


def _by_name(snap):
    return {ep["name"]: ep for ep in snap["endpoints"]}


class LatencyPercentilesChecksTests(unittest.TestCase):
    def test_snapshot_carries_the_sample_size(self):
        by_name = _by_name(status_snapshot(_history(), ENDPOINTS,
                                           now=NOW))
        self.assertEqual(by_name["api"]["latency_percentiles"],
                         {"p50": 20.0, "p95": 40.0, "p99": 40.0})
        self.assertEqual(by_name["api"]["latency_percentiles_checks"], 4)
        self.assertEqual(by_name["one"]["latency_percentiles_checks"], 1)
        # No data: percentiles null, count 0 — itself the reading.
        self.assertIsNone(by_name["ghost"]["latency_percentiles"])
        self.assertEqual(by_name["ghost"]["latency_percentiles_checks"], 0)

    def test_count_agrees_with_the_summary(self):
        # The field is the summary's own `count`, the same figure
        # behind the percentiles and the column's "(N checks)".
        hist = _history()
        summary = hist.latency_summary("api", now=NOW)
        by_name = _by_name(status_snapshot(hist, ENDPOINTS, now=NOW))
        self.assertEqual(by_name["api"]["latency_percentiles_checks"],
                         summary["count"])
        self.assertEqual(hist.latency_percentiles_checks("api", now=NOW),
                         summary["count"])
        self.assertEqual(hist.latency_percentiles_checks("ghost", now=NOW),
                         0)

    def test_count_follows_the_window(self):
        # A per-endpoint window drops the older readings from both
        # the figures and the count.
        hist = History()
        hist.record(_result("api", 812.3, NOW - 2 * 3600))
        hist.record(_result("api", 210.0, NOW))
        endpoints = [{"name": "api", "latency_p95_window_hours": 1},
                     {"name": "api"}]
        snap = status_snapshot(hist, endpoints, now=NOW)
        self.assertEqual(
            snap["endpoints"][0]["latency_percentiles_checks"], 1)
        self.assertEqual(
            snap["endpoints"][1]["latency_percentiles_checks"], 2)

    def test_remote_snapshot_count_is_shown(self):
        # A remote instance new enough to report the count: its
        # figures end in the same note a local endpoint's do.
        remote = ApiStatusHistory({
            "generated_at": NOW,
            "endpoints": [{
                "name": "web", "status": "UP",
                "latency_percentiles": {"p50": 11.0, "p95": 20.0,
                                        "p99": 30.0},
                "latency_percentiles_checks": 3,
                "last_checked_at": NOW,
            }],
        })
        self.assertEqual(remote.latency_percentiles_checks("web"), 3)
        self.assertEqual(
            latency_percentiles_text(remote, "web", now=NOW),
            "11.0 / 20.0 / 30.0 ms (3 checks)")
        page = render_status_page(
            History(), [], now=NOW,
            extra_sources=[("eu-west", remote, [{"name": "web"}])])
        self.assertIn("<td>11.0 / 20.0 / 30.0 ms (3 checks)</td>", page)

    def test_remote_snapshot_without_count_stays_bare(self):
        # An older snapshot carries no count (or a malformed one):
        # no count is invented — and it is not reported as
        # "(0 checks)" behind figures that are right there.
        for checks in (None, "3", -1, True, 2.5):
            ep = {
                "name": "web", "status": "UP",
                "latency_percentiles": {"p50": 11.0, "p95": 20.0,
                                        "p99": 30.0},
                "last_checked_at": NOW,
            }
            if checks is not None:
                ep["latency_percentiles_checks"] = checks
            remote = ApiStatusHistory(
                {"generated_at": NOW, "endpoints": [ep]})
            self.assertIsNone(remote.latency_percentiles_checks("web"))
            self.assertEqual(
                latency_percentiles_text(remote, "web", now=NOW),
                "11.0 / 20.0 / 30.0 ms")


if __name__ == "__main__":
    unittest.main()
