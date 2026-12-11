"""Tests for the one-shot --readyz flag."""

import io
import json
import os
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from contextlib import redirect_stderr, redirect_stdout
from http.server import ThreadingHTTPServer

from healthcheck import __version__
from healthcheck.checker import CheckResult
from healthcheck.cli import main
from healthcheck.server import (make_handler, readyz_payload,
                                readyz_payload_from_history)
from healthcheck.store import History


def _result(name, ok, at):
    return CheckResult(name=name, ok=ok, latency_ms=12.5,
                       checked_at=at)


WEB = {"name": "web", "type": "http", "url": "http://example.com"}
DB = {"name": "db", "type": "tcp", "host": "127.0.0.1", "port": 5432}
STARTED = 1_700_000_000.0


class ReadyzPayloadFromHistoryTests(unittest.TestCase):
    def test_started_at_is_the_earliest_recorded_check(self):
        # The persisted history carries no start time, so the
        # one-shot payload takes the earliest recorded check as
        # the start — a lower bound on when the monitor actually
        # started, and every recorded check is at or after it.
        history = History()
        history.record(_result("web", True, STARTED + 10))
        history.record(_result("db", False, STARTED + 20))
        payload = readyz_payload_from_history(
            history, [WEB, DB], now=STARTED + 60)
        self.assertEqual(payload["status"], "ready")
        self.assertEqual(payload["started_at"], STARTED + 10)
        self.assertEqual(payload["uptime_seconds"], 50.0)
        self.assertEqual(payload["endpoints"], 2)
        self.assertEqual(payload["checked_endpoints"], 2)
        self.assertEqual(payload["pending_endpoints"], [])
        self.assertEqual(payload["last_check_at"], STARTED + 20)
        self.assertEqual(payload["staleness_seconds"], 40.0)
        self.assertEqual(payload["staleness_threshold_seconds"], 90)
        self.assertIsNone(payload["reason"])
        self.assertEqual(payload["version"], __version__)

    def test_stale_history_is_not_ready(self):
        history = History()
        history.record(_result("web", True, STARTED + 10))
        history.record(_result("db", False, STARTED + 20))
        payload = readyz_payload_from_history(
            history, [WEB, DB], now=STARTED + 2000)
        self.assertEqual(payload["status"], "not_ready")
        self.assertEqual(payload["started_at"], STARTED + 10)
        self.assertEqual(
            payload["reason"],
            "checks are stale: last check 1980s ago (threshold 90s)")

    def test_pending_endpoint_is_named(self):
        history = History()
        history.record(_result("web", True, STARTED + 10))
        payload = readyz_payload_from_history(
            history, [WEB, DB], now=STARTED + 60)
        self.assertEqual(payload["status"], "not_ready")
        self.assertEqual(payload["checked_endpoints"], 1)
        self.assertEqual(payload["pending_endpoints"], ["db"])
        self.assertEqual(payload["reason"],
                         "waiting for first check of: db")

    def test_no_history_is_not_ready_with_now_as_start(self):
        history = History()
        payload = readyz_payload_from_history(
            history, [WEB, DB], now=STARTED + 60)
        self.assertEqual(payload["status"], "not_ready")
        self.assertEqual(payload["started_at"], STARTED + 60)
        self.assertEqual(payload["uptime_seconds"], 0.0)
        self.assertEqual(payload["reason"], "no checks recorded yet")

    def test_down_endpoint_still_counts_as_checked(self):
        # Readiness is about the monitor, not the monitored
        # endpoints: a DOWN endpoint still counts as checked.
        history = History()
        history.record(_result("web", False, STARTED + 10))
        payload = readyz_payload_from_history(
            history, [WEB], now=STARTED + 60)
        self.assertEqual(payload["status"], "ready")

    def test_no_endpoints_configured_is_not_ready(self):
        history = History()
        payload = readyz_payload_from_history(
            history, [], now=STARTED + 60)
        self.assertEqual(payload["status"], "not_ready")
        self.assertEqual(payload["reason"], "no endpoints configured")

    def test_interval_sets_the_staleness_threshold(self):
        history = History()
        history.record(_result("web", True, STARTED + 10))
        payload = readyz_payload_from_history(
            history, [WEB], now=STARTED + 200,
            interval_seconds=120)
        self.assertEqual(payload["status"], "ready")
        self.assertEqual(payload["staleness_threshold_seconds"], 360)


def _run(argv):
    """Run main() with argv, capturing stdout; return (code, output).

    main() returns its exit code for one-shot flags (only the
    argparse --version action raises SystemExit), so capture the
    return value too.
    """
    out, err = io.StringIO(), io.StringIO()
    try:
        with redirect_stdout(out), redirect_stderr(err):
            code = main(argv)
    except SystemExit as exc:
        return exc.code, out.getvalue()
    return code, out.getvalue()


class ReadyzFlagTests(unittest.TestCase):
    def _write_config(self, d, history_path=None, interval=30):
        cfg = {"interval_seconds": interval,
               "endpoints": [WEB, DB]}
        if history_path is not None:
            cfg["history_file"] = history_path
        cfg_path = os.path.join(d, "config.json")
        with open(cfg_path, "w", encoding="utf-8") as fh:
            json.dump(cfg, fh)
        return cfg_path

    def _write_history(self, path, entries):
        history = History()
        for name, ok, at in entries:
            history.record(_result(name, ok, at))
        history.save(path)
        return history

    def test_readyz_exits_0_and_prints_payload_when_ready(self):
        with tempfile.TemporaryDirectory() as d:
            hist_path = os.path.join(d, "history.json")
            now = time.time()
            self._write_history(hist_path, [
                ("web", True, now - 5), ("db", False, now - 5)])
            cfg_path = self._write_config(d, hist_path)
            code, out = _run(["--config", cfg_path, "--readyz"])
            self.assertEqual(code, 0)
            payload = json.loads(out)
            self.assertEqual(payload["status"], "ready")
            self.assertEqual(payload["version"], __version__)
            self.assertEqual(payload["endpoints"], 2)
            self.assertEqual(payload["checked_endpoints"], 2)
            self.assertEqual(payload["pending_endpoints"], [])
            self.assertIsNone(payload["reason"])
            self.assertEqual(payload["staleness_threshold_seconds"], 90)
            # started_at is the earliest recorded check, not the
            # process start.
            self.assertAlmostEqual(payload["started_at"], now - 5,
                                   delta=1)

    def test_readyz_exits_1_when_no_checks_recorded(self):
        with tempfile.TemporaryDirectory() as d:
            hist_path = os.path.join(d, "history.json")
            self._write_history(hist_path, [])
            cfg_path = self._write_config(d, hist_path)
            code, out = _run(["--config", cfg_path, "--readyz"])
            self.assertEqual(code, 1)
            payload = json.loads(out)
            self.assertEqual(payload["status"], "not_ready")
            self.assertEqual(payload["reason"], "no checks recorded yet")
            self.assertEqual(payload["pending_endpoints"],
                             ["web", "db"])

    def test_readyz_exits_1_when_checks_are_stale(self):
        with tempfile.TemporaryDirectory() as d:
            hist_path = os.path.join(d, "history.json")
            old = time.time() - 1000
            self._write_history(hist_path, [
                ("web", True, old), ("db", False, old)])
            cfg_path = self._write_config(d, hist_path)
            code, out = _run(["--config", cfg_path, "--readyz"])
            self.assertEqual(code, 1)
            payload = json.loads(out)
            self.assertEqual(payload["status"], "not_ready")
            self.assertTrue(payload["reason"].startswith(
                "checks are stale"))

    def test_readyz_exits_1_with_no_history_file_configured(self):
        # No history_file anywhere means no persisted history to
        # judge — the flag reports not-ready instead of failing,
        # like the other one-shot reports on an empty history.
        with tempfile.TemporaryDirectory() as d:
            cfg_path = self._write_config(d)
            code, out = _run(["--config", cfg_path, "--readyz"])
            self.assertEqual(code, 1)
            payload = json.loads(out)
            self.assertEqual(payload["status"], "not_ready")
            self.assertEqual(payload["reason"], "no checks recorded yet")

    def test_readyz_exits_1_while_an_endpoint_is_pending(self):
        with tempfile.TemporaryDirectory() as d:
            hist_path = os.path.join(d, "history.json")
            now = time.time()
            self._write_history(hist_path, [("web", True, now - 5)])
            cfg_path = self._write_config(d, hist_path)
            code, out = _run(["--config", cfg_path, "--readyz"])
            self.assertEqual(code, 1)
            payload = json.loads(out)
            self.assertEqual(payload["pending_endpoints"], ["db"])
            self.assertEqual(payload["reason"],
                             "waiting for first check of: db")

    def test_readyz_does_not_start_the_monitor(self):
        # main() returns instead of serving forever: the flag is
        # one-shot, and the process exits right after printing.
        with tempfile.TemporaryDirectory() as d:
            hist_path = os.path.join(d, "history.json")
            now = time.time()
            self._write_history(hist_path, [
                ("web", True, now - 5), ("db", True, now - 5)])
            cfg_path = self._write_config(d, hist_path)
            code, _ = _run(["--config", cfg_path, "--readyz"])
            self.assertEqual(code, 0)

    def test_readyz_endpoint_scopes_to_one_endpoint(self):
        # Only web has checked: the unscoped probe is not ready
        # (db pending), but scoped to web it is ready, and the
        # payload counts only the endpoint named.
        with tempfile.TemporaryDirectory() as d:
            hist_path = os.path.join(d, "history.json")
            now = time.time()
            self._write_history(hist_path, [("web", True, now - 5)])
            cfg_path = self._write_config(d, hist_path)
            code, out = _run(["--config", cfg_path, "--readyz",
                              "--endpoint", "web"])
            self.assertEqual(code, 0)
            payload = json.loads(out)
            self.assertEqual(payload["status"], "ready")
            self.assertEqual(payload["endpoints"], 1)
            self.assertEqual(payload["checked_endpoints"], 1)
            self.assertEqual(payload["pending_endpoints"], [])
            self.assertIsNone(payload["reason"])

    def test_readyz_endpoint_pending_exits_1(self):
        # Scoped to the endpoint that has not checked, the
        # probe is not ready even though the other endpoint
        # has — the exit code judges only the endpoint named.
        with tempfile.TemporaryDirectory() as d:
            hist_path = os.path.join(d, "history.json")
            now = time.time()
            self._write_history(hist_path, [("web", True, now - 5)])
            cfg_path = self._write_config(d, hist_path)
            code, out = _run(["--config", cfg_path, "--readyz",
                              "--endpoint", "db"])
            self.assertEqual(code, 1)
            payload = json.loads(out)
            self.assertEqual(payload["status"], "not_ready")
            self.assertEqual(payload["endpoints"], 1)
            self.assertEqual(payload["checked_endpoints"], 0)
            self.assertEqual(payload["pending_endpoints"], ["db"])

    def test_readyz_endpoint_staleness_judges_only_that_endpoint(self):
        # web checked long ago, db just now: scoped to web the
        # newest check is web's stale one, so the probe is not
        # ready — db's fresh check does not mask it. Scoped to
        # db the same history is ready.
        with tempfile.TemporaryDirectory() as d:
            hist_path = os.path.join(d, "history.json")
            now = time.time()
            self._write_history(hist_path, [
                ("web", True, now - 1000), ("db", True, now - 5)])
            cfg_path = self._write_config(d, hist_path)
            code, out = _run(["--config", cfg_path, "--readyz",
                              "--endpoint", "web"])
            self.assertEqual(code, 1)
            payload = json.loads(out)
            self.assertEqual(payload["status"], "not_ready")
            self.assertTrue(payload["reason"].startswith(
                "checks are stale"))
            self.assertAlmostEqual(payload["last_check_at"],
                                   now - 1000, delta=1)
            code, out = _run(["--config", cfg_path, "--readyz",
                              "--endpoint", "db"])
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(out)["status"], "ready")

    def test_readyz_endpoint_threshold_uses_scoped_interval(self):
        # web checks every 600s, db on the global 30s: scoped
        # to db the staleness window is three times db's
        # interval (90s), not three times the estate's longest.
        with tempfile.TemporaryDirectory() as d:
            hist_path = os.path.join(d, "history.json")
            now = time.time()
            self._write_history(hist_path, [
                ("web", True, now - 5), ("db", True, now - 5)])
            cfg = {"interval_seconds": 30,
                   "history_file": hist_path,
                   "endpoints": [dict(WEB, check_interval_s=600),
                                 DB]}
            cfg_path = os.path.join(d, "config.json")
            with open(cfg_path, "w", encoding="utf-8") as fh:
                json.dump(cfg, fh)
            code, out = _run(["--config", cfg_path, "--readyz",
                              "--endpoint", "db"])
            self.assertEqual(code, 0)
            payload = json.loads(out)
            self.assertEqual(
                payload["staleness_threshold_seconds"], 90)
            code, out = _run(["--config", cfg_path, "--readyz"])
            self.assertEqual(code, 0)
            payload = json.loads(out)
            self.assertEqual(
                payload["staleness_threshold_seconds"], 1800)

    def test_readyz_unknown_endpoint_is_a_usage_error(self):
        # An unknown name is exit 2, like the reports — never a
        # payload for nothing that a typo could pass a gate with.
        with tempfile.TemporaryDirectory() as d:
            cfg_path = self._write_config(d)
            code, _ = _run(["--config", cfg_path, "--readyz",
                            "--endpoint", "nope"])
            self.assertEqual(code, 2)

    def test_readyz_agrees_with_the_live_endpoint(self):
        # Live-server smoke test: the flag's payload agrees with
        # what GET /readyz serves for the same history — the
        # same status, checked and pending lists, reason, and
        # staleness window. started_at and uptime_seconds differ
        # by design: the live endpoint measures from the
        # monitor's start, the flag from the earliest recorded
        # check, since the history file carries no start time.
        history = History()
        now = time.time()
        history.record(_result("web", True, now - 5))
        history.record(_result("db", False, now - 5))
        server = ThreadingHTTPServer(
            ("127.0.0.1", 0),
            make_handler(history, [WEB, DB], started_at=STARTED))
        port = server.server_address[1]
        threading.Thread(target=server.serve_forever,
                         daemon=True).start()
        try:
            with urllib.request.urlopen(
                    f"http://127.0.0.1:{port}/readyz") as resp:
                self.assertEqual(resp.status, 200)
                live = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            self.fail(f"GET /readyz answered {exc.code}")
        finally:
            server.shutdown()
            server.server_close()
        with tempfile.TemporaryDirectory() as d:
            hist_path = os.path.join(d, "history.json")
            history.save(hist_path)
            cfg_path = self._write_config(d, hist_path)
            code, out = _run(["--config", cfg_path, "--readyz"])
        self.assertEqual(code, 0)
        flag = json.loads(out)
        self.assertEqual(flag["status"], live["status"])
        self.assertEqual(flag["version"], live["version"])
        self.assertEqual(flag["endpoints"], live["endpoints"])
        self.assertEqual(flag["checked_endpoints"],
                         live["checked_endpoints"])
        self.assertEqual(flag["pending_endpoints"],
                         live["pending_endpoints"])
        self.assertEqual(flag["reason"], live["reason"])
        self.assertEqual(flag["last_check_at"], live["last_check_at"])
        self.assertAlmostEqual(flag["staleness_seconds"],
                               live["staleness_seconds"], delta=5)
        self.assertEqual(flag["staleness_threshold_seconds"],
                         live["staleness_threshold_seconds"])
        self.assertAlmostEqual(flag["started_at"], now - 5, delta=1)
        # And the shared helper agrees with the live payload too.
        direct = readyz_payload(STARTED, [WEB, DB], history)
        self.assertEqual(direct["status"], live["status"])


if __name__ == "__main__":
    unittest.main()
