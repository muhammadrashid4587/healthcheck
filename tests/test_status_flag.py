"""Tests for the one-shot --status flag."""

import io
import json
import os
import tempfile
import threading
import time
import unittest
import urllib.request
from contextlib import redirect_stderr, redirect_stdout
from http.server import ThreadingHTTPServer

from healthcheck.checker import CheckResult
from healthcheck.cli import main
from healthcheck.server import (make_handler,
                                status_payload_from_history,
                                status_snapshot)
from healthcheck.store import History


def _result(name, ok, at, **kwargs):
    return CheckResult(name=name, ok=ok, latency_ms=12.5,
                       checked_at=at, **kwargs)


WEB = {"name": "web", "type": "http", "url": "http://example.com"}
DB = {"name": "db", "type": "tcp", "host": "127.0.0.1", "port": 5432}
STARTED = 1_700_000_000.0


class StatusPayloadFromHistoryTests(unittest.TestCase):
    def test_agrees_with_shared_status_snapshot(self):
        # The from-history helper is the shared status_snapshot
        # GET /api/status serves, so the flag and the endpoint can
        # never disagree about the same history. generated_at is
        # the build time and may tick between the two calls.
        history = History()
        history.record(_result("web", True, STARTED + 10))
        history.record(_result("db", False, STARTED + 20))
        payload = status_payload_from_history(
            history, [WEB, DB], now=STARTED + 60,
            status_page_sources=[])
        direct = status_snapshot(
            history, [WEB, DB], now=STARTED + 60,
            status_page_sources=[])
        self.assertEqual(set(payload), set(direct))
        self.assertEqual(payload["endpoints"], direct["endpoints"])
        self.assertEqual(payload["status_page_sources"], [])
        statuses = {ep["name"]: ep["status"]
                    for ep in payload["endpoints"]}
        self.assertEqual(statuses, {"web": "UP", "db": "DOWN"})

    def test_no_live_alert_records(self):
        # A snapshot carries no alert records: the alert-fired
        # fields are None, like the static status page.
        history = History()
        history.record(_result("web", False, STARTED + 10))
        payload = status_payload_from_history(
            history, [WEB], now=STARTED + 60)
        ep = payload["endpoints"][0]
        for field in ("sla_breach_alerted_at",
                      "cert_expiry_alerted_at",
                      "latency_p95_alerted_at",
                      "latency_p99_alerted_at",
                      "last_alerted_at",
                      "alert_cooldown_remaining_s"):
            self.assertIsNone(ep[field], field)

    def test_never_checked_endpoint_is_unknown(self):
        payload = status_payload_from_history(
            History(), [WEB, DB], now=STARTED + 60)
        self.assertEqual(
            [ep["status"] for ep in payload["endpoints"]],
            ["UNKNOWN", "UNKNOWN"])


def _run(argv):
    """Run main() with argv, capturing stdout; return (code, output)."""
    out, err = io.StringIO(), io.StringIO()
    try:
        with redirect_stdout(out), redirect_stderr(err):
            code = main(argv)
    except SystemExit as exc:
        return exc.code, out.getvalue()
    return code, out.getvalue()


class StatusFlagTests(unittest.TestCase):
    def _write_config(self, d, history_path=None, endpoints=None,
                      **extra):
        cfg = {"interval_seconds": 30,
               "endpoints": endpoints if endpoints is not None
               else [WEB, DB]}
        if history_path is not None:
            cfg["history_file"] = history_path
        cfg.update(extra)
        cfg_path = os.path.join(d, "config.json")
        with open(cfg_path, "w", encoding="utf-8") as fh:
            json.dump(cfg, fh)
        return cfg_path

    def _write_history(self, path, results):
        history = History()
        for result in results:
            history.record(result)
        history.save(path)
        return history

    def test_status_exits_0_and_prints_payload_when_all_up(self):
        with tempfile.TemporaryDirectory() as d:
            hist_path = os.path.join(d, "history.json")
            now = time.time()
            self._write_history(hist_path, [
                _result("web", True, now - 5),
                _result("db", True, now - 5)])
            cfg_path = self._write_config(d, hist_path)
            code, out = _run(["--config", cfg_path, "--status"])
            self.assertEqual(code, 0)
            payload = json.loads(out)
            self.assertAlmostEqual(payload["generated_at"], now,
                                   delta=5)
            statuses = {ep["name"]: ep["status"]
                        for ep in payload["endpoints"]}
            self.assertEqual(statuses, {"web": "UP", "db": "UP"})
            self.assertEqual(payload["status_page_sources"], [])

    def test_status_exits_1_when_an_endpoint_is_down(self):
        with tempfile.TemporaryDirectory() as d:
            hist_path = os.path.join(d, "history.json")
            now = time.time()
            self._write_history(hist_path, [
                _result("web", True, now - 5),
                _result("db", False, now - 5)])
            cfg_path = self._write_config(d, hist_path)
            code, out = _run(["--config", cfg_path, "--status"])
            self.assertEqual(code, 1)
            statuses = {ep["name"]: ep["status"]
                        for ep in json.loads(out)["endpoints"]}
            self.assertEqual(statuses, {"web": "UP", "db": "DOWN"})

    def test_status_exits_1_when_never_checked(self):
        # No history file configured: every endpoint is UNKNOWN,
        # which is not "all up", so the flag exits 1.
        with tempfile.TemporaryDirectory() as d:
            cfg_path = self._write_config(d)
            code, out = _run(["--config", cfg_path, "--status"])
            self.assertEqual(code, 1)
            self.assertEqual(
                [ep["status"]
                 for ep in json.loads(out)["endpoints"]],
                ["UNKNOWN", "UNKNOWN"])

    def test_status_exits_1_when_an_endpoint_is_skipped(self):
        with tempfile.TemporaryDirectory() as d:
            hist_path = os.path.join(d, "history.json")
            now = time.time()
            self._write_history(hist_path, [
                _result("web", True, now - 5),
                _result("db", False, now - 5, skipped=True,
                        depends_on="web")])
            cfg_path = self._write_config(d, hist_path)
            code, out = _run(["--config", cfg_path, "--status"])
            self.assertEqual(code, 1)
            statuses = {ep["name"]: ep["status"]
                        for ep in json.loads(out)["endpoints"]}
            self.assertEqual(statuses["db"], "SKIPPED")

    def test_status_exits_0_in_maintenance(self):
        # Maintenance is neither up nor down and exits 0, like
        # --check.
        with tempfile.TemporaryDirectory() as d:
            hist_path = os.path.join(d, "history.json")
            now = time.time()
            self._write_history(hist_path, [
                _result("web", False, now - 5, maintenance=True),
                _result("db", True, now - 5)])
            cfg_path = self._write_config(d, hist_path)
            code, out = _run(["--config", cfg_path, "--status"])
            self.assertEqual(code, 0)
            statuses = {ep["name"]: ep["status"]
                        for ep in json.loads(out)["endpoints"]}
            self.assertEqual(statuses["web"], "MAINTENANCE")

    def test_status_exits_0_on_unconfirmed_failure(self):
        # The exit code follows the snapshot status: a failure
        # below the flap threshold still shows UP, exactly as
        # GET /api/status reports it.
        with tempfile.TemporaryDirectory() as d:
            hist_path = os.path.join(d, "history.json")
            now = time.time()
            self._write_history(hist_path, [
                _result("web", False, now - 5, unconfirmed=True),
                _result("db", True, now - 5)])
            cfg_path = self._write_config(d, hist_path)
            code, out = _run(["--config", cfg_path, "--status"])
            self.assertEqual(code, 0)
            statuses = {ep["name"]: ep["status"]
                        for ep in json.loads(out)["endpoints"]}
            self.assertEqual(statuses["web"], "UP")

    def test_status_exits_0_with_no_endpoints(self):
        with tempfile.TemporaryDirectory() as d:
            cfg_path = self._write_config(d, endpoints=[])
            code, out = _run(["--config", cfg_path, "--status"])
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(out)["endpoints"], [])

    def test_status_honours_history_file_flag(self):
        with tempfile.TemporaryDirectory() as d:
            hist_path = os.path.join(d, "history.json")
            now = time.time()
            self._write_history(hist_path, [
                _result("web", True, now - 5),
                _result("db", True, now - 5)])
            cfg_path = self._write_config(d)
            code, out = _run(["--config", cfg_path, "--status",
                              "--history-file", hist_path])
            self.assertEqual(code, 0)
            self.assertEqual(
                [ep["status"]
                 for ep in json.loads(out)["endpoints"]],
                ["UP", "UP"])

    def test_status_lists_config_status_page_sources(self):
        # The flag lists the config's status page sources, like
        # the live endpoint does.
        with tempfile.TemporaryDirectory() as d:
            cfg_path = self._write_config(
                d, endpoints=[WEB],
                status_page_sources=[
                    {"label": "other", "path": "other-history.json"}])
            code, out = _run(["--config", cfg_path, "--status"])
            self.assertEqual(code, 1)  # web never checked
            self.assertEqual(
                json.loads(out)["status_page_sources"],
                [{"label": "other", "path": "other-history.json"}])

    def test_status_honours_p95_default_window_flag(self):
        with tempfile.TemporaryDirectory() as d:
            cfg_path = self._write_config(d, endpoints=[WEB])
            code, out = _run(
                ["--config", cfg_path, "--status",
                 "--latency-p95-default-window-hours", "1"])
            self.assertEqual(code, 1)  # web never checked
            ep = json.loads(out)["endpoints"][0]
            self.assertEqual(ep["latency_p95_window_hours"], 1)

    def test_status_does_not_start_the_monitor(self):
        # main() returns instead of serving forever: the flag is
        # one-shot, and the process exits right after printing.
        with tempfile.TemporaryDirectory() as d:
            cfg_path = self._write_config(d, endpoints=[])
            code, _ = _run(["--config", cfg_path, "--status"])
            self.assertEqual(code, 0)

    def test_status_endpoint_scopes_payload_and_exit_code(self):
        # --endpoint NAME scopes --status the way it scopes the
        # reports: only that endpoint's row is printed, and the
        # exit code judges only that row — a DOWN db does not
        # fail a scoped check of an UP web, and vice versa.
        with tempfile.TemporaryDirectory() as d:
            hist_path = os.path.join(d, "history.json")
            now = time.time()
            self._write_history(hist_path, [
                _result("web", True, now - 5),
                _result("db", False, now - 5)])
            cfg_path = self._write_config(d, hist_path)
            code, out = _run(["--config", cfg_path, "--status",
                              "--endpoint", "web"])
            self.assertEqual(code, 0)
            payload = json.loads(out)
            self.assertEqual(
                [(ep["name"], ep["status"])
                 for ep in payload["endpoints"]],
                [("web", "UP")])
            self.assertEqual(payload["status_page_sources"], [])
            code, out = _run(["--config", cfg_path, "--status",
                              "--endpoint", "db"])
            self.assertEqual(code, 1)
            self.assertEqual(
                [(ep["name"], ep["status"])
                 for ep in json.loads(out)["endpoints"]],
                [("db", "DOWN")])

    def test_status_endpoint_row_matches_unscoped_row(self):
        # The scoped row comes from the same shared
        # status_payload_from_history, so it is the row the
        # unscoped flag prints for that endpoint (downtime of an
        # ongoing outage accrues to each build's own "now" and
        # is not compared).
        with tempfile.TemporaryDirectory() as d:
            hist_path = os.path.join(d, "history.json")
            now = time.time()
            self._write_history(hist_path, [
                _result("web", True, now - 5),
                _result("db", True, now - 5)])
            cfg_path = self._write_config(d, hist_path)
            _, out = _run(["--config", cfg_path, "--status"])
            unscoped = {ep["name"]: ep
                        for ep in json.loads(out)["endpoints"]}
            code, out = _run(["--config", cfg_path, "--status",
                              "--endpoint", "db"])
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(out)["endpoints"],
                             [unscoped["db"]])

    def test_status_endpoint_unknown_is_a_usage_error(self):
        # An unknown name is a usage error (exit 2), like the
        # reports — not an empty payload, which would exit 0
        # and let a typo pass a gate.
        with tempfile.TemporaryDirectory() as d:
            cfg_path = self._write_config(d)
            code, out = _run(["--config", cfg_path, "--status",
                              "--endpoint", "nope"])
            self.assertEqual(code, 2)
            self.assertEqual(out, "")

    def test_status_endpoint_never_checked_exits_1(self):
        with tempfile.TemporaryDirectory() as d:
            hist_path = os.path.join(d, "history.json")
            now = time.time()
            self._write_history(hist_path, [
                _result("web", True, now - 5)])
            cfg_path = self._write_config(d, hist_path)
            code, out = _run(["--config", cfg_path, "--status",
                              "--endpoint", "db"])
            self.assertEqual(code, 1)
            self.assertEqual(
                json.loads(out)["endpoints"][0]["status"],
                "UNKNOWN")

    def test_endpoint_without_status_or_report_is_usage_error(self):
        with tempfile.TemporaryDirectory() as d:
            cfg_path = self._write_config(d)
            code, _ = _run(["--config", cfg_path,
                            "--endpoint", "web"])
            self.assertEqual(code, 2)
            code, _ = _run(["--config", cfg_path, "--healthz",
                            "--endpoint", "web"])
            self.assertEqual(code, 2)

    def test_status_agrees_with_the_live_endpoint(self):
        # Live-server smoke test: the flag's payload agrees with
        # what GET /api/status serves for the same history — the
        # same per-endpoint rows. generated_at is each build's
        # own time and is not compared.
        history = History()
        now = time.time()
        history.record(_result("web", True, now - 5))
        history.record(_result("db", False, now - 5))
        server = ThreadingHTTPServer(
            ("127.0.0.1", 0),
            make_handler(history, [WEB, DB],
                         status_page_sources=[]))
        port = server.server_address[1]
        threading.Thread(target=server.serve_forever,
                         daemon=True).start()
        try:
            with urllib.request.urlopen(
                    f"http://127.0.0.1:{port}/api/status") as resp:
                self.assertEqual(resp.status, 200)
                live = json.loads(resp.read().decode("utf-8"))
        finally:
            server.shutdown()
            server.server_close()
        with tempfile.TemporaryDirectory() as d:
            hist_path = os.path.join(d, "history.json")
            history.save(hist_path)
            cfg_path = self._write_config(d, hist_path)
            code, out = _run(["--config", cfg_path, "--status"])
        self.assertEqual(code, 1)  # db is DOWN
        flag = json.loads(out)
        self.assertEqual(set(flag), set(live))
        # An ongoing outage's downtime and incident duration
        # accrue to each build's own "now", so those tick between
        # the live fetch and the flag run; everything else must
        # agree exactly.
        for payload in (flag, live):
            for ep in payload["endpoints"]:
                for field in ("downtime_24h_seconds",
                              "downtime_7d_seconds",
                              "downtime_30d_seconds"):
                    ep.pop(field)
                for incident in ep["recent_incidents"]:
                    incident.pop("duration_s")
        self.assertEqual(flag["endpoints"], live["endpoints"])
        self.assertEqual(flag["status_page_sources"],
                         live["status_page_sources"])


if __name__ == "__main__":
    unittest.main()
