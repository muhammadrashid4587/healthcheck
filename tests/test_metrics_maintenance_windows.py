"""Tests for the healthcheck_maintenance_windows Prometheus gauge.

How many maintenance windows an endpoint declares was config no
series carried (healthcheck_maintenance only says whether the
latest round fell in one), so a scrape could not tell an
endpoint with a weekly window from one with none without
hardcoding a copy of the config. The gauge is the count alone:
never the days or times, which say when an endpoint is left
unchecked.
"""

import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer

from healthcheck.server import (endpoint_maintenance_window_count,
                                make_handler, render_metrics,
                                status_snapshot)
from healthcheck.store import History

NOW = 1_700_000_000.0
SAT = {"days": "sat", "start": "02:00", "end": "04:00"}
SUN = {"days": "sun", "start": "03:00", "end": "05:00"}


class MaintenanceWindowsGaugeTests(unittest.TestCase):
    def test_counts_present_never_checked(self):
        endpoints = [
            {"name": "web", "url": "http://example.com",
             "maintenance_windows": [SAT, SUN]},
            {"name": "db", "type": "tcp", "host": "127.0.0.1",
             "port": 5432, "maintenance_windows": [SAT]},
            # None declared reads as the true count 0, exactly
            # as the API reports [] there.
            {"name": "plain", "url": "http://example.com"},
            {"name": "empty", "maintenance_windows": []},
            {"name": "none", "maintenance_windows": None},
            # A non-list value (rejected at config load) is
            # omitted, never counted or echoed.
            {"name": "odd", "maintenance_windows": "sat"},
            {"name": "obj", "maintenance_windows": SAT},
            {"name": "num", "maintenance_windows": 2}]
        metrics = render_metrics(History(), endpoints, now=NOW)
        self.assertIn("# HELP healthcheck_maintenance_windows ",
                      metrics)
        self.assertIn(
            "# TYPE healthcheck_maintenance_windows gauge",
            metrics)
        # Config, not a reading: present even never checked.
        self.assertIn(
            'healthcheck_maintenance_windows{name="web"} 2',
            metrics)
        self.assertIn(
            'healthcheck_maintenance_windows{name="db"} 1',
            metrics)
        for name in ("plain", "empty", "none"):
            self.assertIn(
                f'healthcheck_maintenance_windows'
                f'{{name="{name}"}} 0', metrics)
        for name in ("odd", "obj", "num"):
            self.assertNotIn(
                f'healthcheck_maintenance_windows'
                f'{{name="{name}"', metrics)
        # Only the count is emitted — never the schedule.
        for leaked in ("02:00", "04:00", "03:00", "05:00",
                       "sat", "sun"):
            self.assertNotIn(leaked, metrics)

    def test_count_helper(self):
        self.assertEqual(
            endpoint_maintenance_window_count(
                {"maintenance_windows": [SAT, SUN]}), 2)
        self.assertEqual(
            endpoint_maintenance_window_count(
                {"maintenance_windows": []}), 0)
        self.assertEqual(
            endpoint_maintenance_window_count({}), 0)
        self.assertEqual(
            endpoint_maintenance_window_count(
                {"maintenance_windows": None}), 0)
        self.assertIsNone(
            endpoint_maintenance_window_count(
                {"maintenance_windows": "sat"}))
        self.assertIsNone(
            endpoint_maintenance_window_count(
                {"maintenance_windows": SAT}))

    def test_agrees_with_api_status(self):
        endpoints = [
            {"name": "web", "url": "http://example.com",
             "maintenance_windows": [SAT, SUN]},
            {"name": "plain", "url": "http://example.com"}]
        snap = status_snapshot(History(), endpoints, now=NOW)
        by_name = {ep["name"]: ep for ep in snap["endpoints"]}
        metrics = render_metrics(History(), endpoints, now=NOW)
        for name in ("web", "plain"):
            count = len(by_name[name]["maintenance_windows"])
            self.assertIn(
                f'healthcheck_maintenance_windows'
                f'{{name="{name}"}} {count}', metrics)

    def test_label_values_escaped(self):
        endpoints = [{"name": 'w"eb',
                      "maintenance_windows": [SAT]}]
        metrics = render_metrics(History(), endpoints, now=NOW)
        self.assertIn(
            'healthcheck_maintenance_windows'
            '{name="w\\"eb"} 1', metrics)

    def test_scoped_metrics_serve_only_named_endpoint(self):
        endpoints = [
            {"name": "web", "url": "http://example.com",
             "maintenance_windows": [SAT, SUN]},
            {"name": "db", "type": "tcp", "host": "127.0.0.1",
             "port": 5432, "maintenance_windows": [SAT]}]
        server = ThreadingHTTPServer(
            ("127.0.0.1", 0), make_handler(History(), endpoints))
        port = server.server_address[1]
        threading.Thread(target=server.serve_forever,
                         daemon=True).start()
        try:
            with urllib.request.urlopen(
                    f"http://127.0.0.1:{port}"
                    "/metrics?endpoint=db") as resp:
                body = resp.read().decode("utf-8")
        finally:
            server.shutdown()
            server.server_close()
        self.assertIn(
            'healthcheck_maintenance_windows{name="db"} 1',
            body)
        self.assertNotIn('name="web"', body)


if __name__ == "__main__":
    unittest.main()
