"""Tests for the sample-size count in the dashboard / static
Latency p50 / p95 / p99 percentiles column.

The Latency p95/p99 alert columns gained "(N checks)" in
0.163.0, but the percentiles column itself still showed just
the figures, so a no-threshold endpoint's percentiles could
not be weighted from the page. The column now ends in the
count of latency readings behind the figures — the summary's
own `count`, through the same note the alert columns use.
"-" stays bare when no check ran in the window, and a remote
snapshot's figures stay bare: it carries the percentiles but
no count, and none is invented.
"""

import unittest

from healthcheck.checker import CheckResult
from healthcheck.remote import ApiStatusHistory
from healthcheck.server import latency_percentiles_text, render_dashboard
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
    # Skips and maintenance never ran: no latency, no count.
    hist.record(_result("api", 888.0, NOW, ok=False, skipped=True,
                        depends_on="db"))
    hist.record(_result("api", 777.0, NOW, ok=False, maintenance=True))
    hist.record(_result("one", 100.0, NOW))
    return hist


ENDPOINTS = [{"name": "api"}, {"name": "one"}, {"name": "ghost"}]


class PercentilesColumnChecksTests(unittest.TestCase):
    def test_helper_appends_the_sample_size(self):
        hist = _history()
        self.assertEqual(
            latency_percentiles_text(hist, "api", now=NOW),
            "20.0 / 30.0 / 30.0 ms (3 checks)")
        # Singular.
        self.assertEqual(
            latency_percentiles_text(hist, "one", now=NOW),
            "100.0 / 100.0 / 100.0 ms (1 check)")
        # No figure is shown, so no count either.
        self.assertEqual(
            latency_percentiles_text(hist, "ghost", now=NOW), "-")

    def test_count_agrees_with_the_summary(self):
        # The note is the summary's own `count`, the same figure
        # behind the percentiles and the alert columns' checks.
        hist = _history()
        summary = hist.latency_summary("api", now=NOW)
        self.assertEqual(summary["count"], 3)
        self.assertTrue(
            latency_percentiles_text(hist, "api", now=NOW).endswith(
                f"({summary['count']} checks)"))

    def test_count_follows_the_window(self):
        # A narrower window drops the older readings from both
        # the figures and the count.
        hist = History()
        hist.record(_result("api", 812.3, NOW - 2 * 3600))
        hist.record(_result("api", 210.0, NOW))
        self.assertEqual(
            latency_percentiles_text(hist, "api", now=NOW,
                                     window_hours=1),
            "210.0 / 210.0 / 210.0 ms (1 check)")
        self.assertEqual(
            latency_percentiles_text(hist, "api", now=NOW),
            "210.0 / 812.3 / 812.3 ms (2 checks)")

    def test_dashboard_column_carries_the_sample_size(self):
        html = render_dashboard(_history(), ENDPOINTS, now=NOW)
        self.assertIn("<td>20.0 / 30.0 / 30.0 ms (3 checks)</td>",
                      html)
        self.assertIn("<td>100.0 / 100.0 / 100.0 ms (1 check)</td>",
                      html)

    def test_static_page_column_carries_the_sample_size(self):
        page = render_status_page(_history(), ENDPOINTS, now=NOW)
        self.assertIn("<td>20.0 / 30.0 / 30.0 ms (3 checks)</td>",
                      page)
        self.assertIn("<td>100.0 / 100.0 / 100.0 ms (1 check)</td>",
                      page)

    def test_remote_snapshot_figures_stay_bare(self):
        # A remote snapshot carries percentiles but no count of
        # the readings behind them, so no count is invented —
        # and it is not reported as "(0 checks)" either.
        remote = ApiStatusHistory({
            "generated_at": NOW,
            "endpoints": [{
                "name": "web", "status": "UP",
                "latency_percentiles": {"p50": 11.0, "p95": 20.0,
                                        "p99": 30.0},
                "last_checked_at": NOW,
            }],
        })
        self.assertEqual(
            latency_percentiles_text(remote, "web", now=NOW),
            "11.0 / 20.0 / 30.0 ms")
        page = render_status_page(
            History(), [], now=NOW,
            extra_sources=[("eu-west", remote, [{"name": "web"}])])
        self.assertIn("<td>11.0 / 20.0 / 30.0 ms</td>", page)


if __name__ == "__main__":
    unittest.main()
