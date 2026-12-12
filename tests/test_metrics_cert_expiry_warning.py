"""Tests for the healthcheck_cert_expiry_warning Prometheus gauge.

The latency p95/p99 alerts and the SLA breach all had boolean
gauges in GET /metrics, and cert expiry had the raw
healthcheck_cert_expiry_days countdown — but the warning state
itself (inside the endpoint's own cert_expiry_warn_days window,
the boolean GET /api/status reports as cert_expiry_warning and
the webhook pages on) had no series, so a Prometheus rule had to
re-derive each endpoint's window from the days gauge and could
drift from the window the monitor actually alerts on.
"""

import time
import unittest

from healthcheck.checker import CheckResult
from healthcheck.server import render_metrics, status_snapshot
from healthcheck.store import History

DAY = 86400


def _history(certs):
    hist = History()
    for name, expires_at in certs.items():
        hist.record(CheckResult(name=name, ok=True, latency_ms=10.0,
                                checked_at=time.time(),
                                cert_expires_at=expires_at))
    return hist


class CertExpiryWarningGaugeTests(unittest.TestCase):
    def test_gauge_one_inside_window_zero_outside(self):
        now = time.time()
        hist = _history({
            "soon": now + 5 * DAY,       # inside default 30d window
            "fine": now + 90 * DAY,      # outside it
            "lapsed": now - DAY,         # expired counts as warning
            "edge": now + 30 * DAY,      # exactly at the window edge
        })
        endpoints = [{"name": name}
                     for name in ("soon", "fine", "lapsed", "edge")]
        metrics = render_metrics(hist, endpoints, now=now)
        self.assertIn("# HELP healthcheck_cert_expiry_warning", metrics)
        self.assertIn("# TYPE healthcheck_cert_expiry_warning gauge",
                      metrics)
        self.assertIn('healthcheck_cert_expiry_warning{name="soon"} 1',
                      metrics)
        self.assertIn('healthcheck_cert_expiry_warning{name="fine"} 0',
                      metrics)
        self.assertIn('healthcheck_cert_expiry_warning{name="lapsed"} 1',
                      metrics)
        self.assertIn('healthcheck_cert_expiry_warning{name="edge"} 1',
                      metrics)

    def test_custom_warn_window(self):
        # Five days out warns under the default window but not
        # under a 3-day window, and warns again under a 7-day one:
        # the gauge follows the endpoint's own window, not 30.
        now = time.time()
        hist = _history({"api": now + 5 * DAY})
        metrics = render_metrics(
            hist, [{"name": "api", "cert_expiry_warn_days": 3}], now=now)
        self.assertIn('healthcheck_cert_expiry_warning{name="api"} 0',
                      metrics)
        metrics = render_metrics(
            hist, [{"name": "api", "cert_expiry_warn_days": 7}], now=now)
        self.assertIn('healthcheck_cert_expiry_warning{name="api"} 1',
                      metrics)

    def test_omitted_without_recorded_expiry(self):
        # No recorded expiry (plain http/tcp, never checked, cert
        # unreadable) is no data — omitted, not a 0 all-clear,
        # same as the days gauge beside it.
        now = time.time()
        hist = _history({"api": now + 5 * DAY})
        hist.record(CheckResult(name="db", ok=True, latency_ms=1.0,
                                checked_at=now))
        endpoints = [{"name": "api"}, {"name": "db"},
                     {"name": "never"}]
        metrics = render_metrics(hist, endpoints, now=now)
        self.assertIn('healthcheck_cert_expiry_warning{name="api"} 1',
                      metrics)
        self.assertNotIn('healthcheck_cert_expiry_warning{name="db"}',
                         metrics)
        self.assertNotIn('healthcheck_cert_expiry_warning{name="never"}',
                         metrics)

    def test_agrees_with_api_status(self):
        now = time.time()
        hist = _history({"soon": now + 5 * DAY, "fine": now + 90 * DAY})
        endpoints = [{"name": "soon"},
                     {"name": "fine", "cert_expiry_warn_days": 120}]
        snap = status_snapshot(hist, endpoints, now=now)
        by_name = {ep["name"]: ep for ep in snap["endpoints"]}
        self.assertTrue(by_name["soon"]["cert_expiry_warning"])
        # 90 days out is inside this endpoint's 120-day window.
        self.assertTrue(by_name["fine"]["cert_expiry_warning"])
        metrics = render_metrics(hist, endpoints, now=now)
        for name in ("soon", "fine"):
            expected = 1 if by_name[name]["cert_expiry_warning"] else 0
            self.assertIn(
                f'healthcheck_cert_expiry_warning{{name="{name}"}} '
                f"{expected}", metrics)


if __name__ == "__main__":
    unittest.main()
