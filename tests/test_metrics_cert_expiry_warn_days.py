"""Tests for the healthcheck_cert_expiry_warn_days Prometheus gauge.

GET /metrics had the cert countdown (healthcheck_cert_expiry_days)
and, since 0.119.0, the boolean warning state judged against each
endpoint's own cert_expiry_warn_days window — but not the window
itself, so a scrape could not tell whether a warning (or its
absence) used the 30-day default or a custom threshold, and a
Prometheus rule comparing days against a threshold had to hardcode
a copy of the config that could drift from the monitor's.
"""

import time
import unittest

from healthcheck.checker import CheckResult
from healthcheck.server import render_metrics
from healthcheck.store import History

DAY = 86400


def _history(certs):
    hist = History()
    for name, expires_at in certs.items():
        hist.record(CheckResult(name=name, ok=True, latency_ms=10.0,
                                checked_at=time.time(),
                                cert_expires_at=expires_at))
    return hist


class CertExpiryWarnDaysGaugeTests(unittest.TestCase):
    def test_default_and_custom_windows(self):
        now = time.time()
        hist = _history({"api": now + 90 * DAY, "web": now + 90 * DAY,
                         "edge": now + 90 * DAY})
        endpoints = [{"name": "api"},
                     {"name": "web", "cert_expiry_warn_days": 7},
                     {"name": "edge", "cert_expiry_warn_days": 7.5}]
        metrics = render_metrics(hist, endpoints, now=now)
        self.assertIn("# HELP healthcheck_cert_expiry_warn_days",
                      metrics)
        self.assertIn("# TYPE healthcheck_cert_expiry_warn_days gauge",
                      metrics)
        # No configured window: the 30-day default in force.
        self.assertIn(
            'healthcheck_cert_expiry_warn_days{name="api"} 30', metrics)
        self.assertIn(
            'healthcheck_cert_expiry_warn_days{name="web"} 7', metrics)
        # Fractional windows are valid config and render as-is.
        self.assertIn(
            'healthcheck_cert_expiry_warn_days{name="edge"} 7.5',
            metrics)

    def test_agrees_with_warning_gauge(self):
        # Five days out: inside the default window, outside a
        # 3-day one — the warn-days series names the threshold
        # each warning value was judged against.
        now = time.time()
        hist = _history({"api": now + 5 * DAY, "web": now + 5 * DAY})
        endpoints = [{"name": "api"},
                     {"name": "web", "cert_expiry_warn_days": 3}]
        metrics = render_metrics(hist, endpoints, now=now)
        self.assertIn('healthcheck_cert_expiry_warning{name="api"} 1',
                      metrics)
        self.assertIn(
            'healthcheck_cert_expiry_warn_days{name="api"} 30', metrics)
        self.assertIn('healthcheck_cert_expiry_warning{name="web"} 0',
                      metrics)
        self.assertIn(
            'healthcheck_cert_expiry_warn_days{name="web"} 3', metrics)

    def test_omitted_without_recorded_expiry(self):
        # Same omission rule as the days/warning gauges: no
        # recorded expiry (plain http/tcp, never checked, cert
        # unreadable) means no threshold series either, even
        # when the endpoint configures a window.
        now = time.time()
        hist = _history({"api": now + 90 * DAY})
        hist.record(CheckResult(name="db", ok=True, latency_ms=1.0,
                                checked_at=now))
        endpoints = [{"name": "api"},
                     {"name": "db", "cert_expiry_warn_days": 7},
                     {"name": "never", "cert_expiry_warn_days": 7}]
        metrics = render_metrics(hist, endpoints, now=now)
        self.assertIn(
            'healthcheck_cert_expiry_warn_days{name="api"} 30', metrics)
        self.assertNotIn(
            'healthcheck_cert_expiry_warn_days{name="db"}', metrics)
        self.assertNotIn(
            'healthcheck_cert_expiry_warn_days{name="never"}', metrics)


if __name__ == "__main__":
    unittest.main()
