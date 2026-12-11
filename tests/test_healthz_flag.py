"""Tests for the one-shot --healthz flag."""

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

from healthcheck import __version__
from healthcheck.checker import CheckResult
from healthcheck.cli import main
from healthcheck.server import (healthz_payload,
                                healthz_payload_from_history,
                                make_handler)
from healthcheck.store import History


def _result(name, ok, at):
    return CheckResult(name=name, ok=ok, latency_ms=12.5,
                       checked_at=at)


WEB = {"name": "web", "type": "http", "url": "http://example.com"}
DB = {"name": "db", "type": "tcp", "host": "127.0.0.1", "port": 5432}
STARTED = 1_700_000_000.0


class HealthzPayloadFromHistoryTests(unittest.TestCase):
    def test_started_at_is_the_earliest_recorded_check(self):
        # The persisted history carries no start time, so the
        # one-shot payload takes the earliest recorded check as
        # the start — a lower bound on when the monitor actually
        # started, the same convention --readyz uses.
        history = History()
        history.record(_result("web", True, STARTED + 10))
        history.record(_result("db", False, STARTED + 20))
        payload = healthz_payload_from_history(
            history, [WEB, DB], now=STARTED + 60)
        self.assertEqual(payload, {
            "status": "ok",
            "version": __version__,
            "started_at": STARTED + 10,
            "uptime_seconds": 50.0,
            "endpoints": 2,
        })

    def test_down_endpoint_is_still_ok(self):
        # Liveness is about the monitor, not the monitored
        # endpoints: a DOWN endpoint still reports ok, like the
        # live endpoint.
        history = History()
        history.record(_result("web", False, STARTED + 10))
        payload = healthz_payload_from_history(
            history, [WEB], now=STARTED + 60)
        self.assertEqual(payload["status"], "ok")

    def test_stale_history_is_still_ok(self):
        # Staleness is readiness's question (--readyz), not
        # liveness's: an old history still reports ok here.
        history = History()
        history.record(_result("web", True, STARTED + 10))
        payload = healthz_payload_from_history(
            history, [WEB], now=STARTED + 100_000)
        self.assertEqual(payload["status"], "ok")
        self.assertEqual(payload["uptime_seconds"], 99_990.0)

    def test_no_history_is_ok_with_now_as_start(self):
        history = History()
        payload = healthz_payload_from_history(
            history, [WEB, DB], now=STARTED + 60)
        self.assertEqual(payload, {
            "status": "ok",
            "version": __version__,
            "started_at": STARTED + 60,
            "uptime_seconds": 0.0,
            "endpoints": 2,
        })

    def test_no_endpoints_configured_is_ok(self):
        # The live endpoint answers ok with zero endpoints too.
        payload = healthz_payload_from_history(
            History(), [], now=STARTED + 60)
        self.assertEqual(payload["status"], "ok")
        self.assertEqual(payload["endpoints"], 0)

    def test_agrees_with_shared_healthz_payload(self):
        # The from-history helper is the shared healthz_payload
        # the route serves, fed the earliest recorded check.
        history = History()
        history.record(_result("web", True, STARTED + 10))
        self.assertEqual(
            healthz_payload_from_history(
                history, [WEB], now=STARTED + 60),
            healthz_payload(STARTED + 10, [WEB], now=STARTED + 60))


def _run(argv):
    """Run main() with argv, capturing stdout; return (code, output)."""
    out, err = io.StringIO(), io.StringIO()
    try:
        with redirect_stdout(out), redirect_stderr(err):
            code = main(argv)
    except SystemExit as exc:
        return exc.code, out.getvalue()
    return code, out.getvalue()


class HealthzFlagTests(unittest.TestCase):
    def _write_config(self, d, history_path=None):
        cfg = {"interval_seconds": 30, "endpoints": [WEB, DB]}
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

    def test_healthz_exits_0_and_prints_payload(self):
        with tempfile.TemporaryDirectory() as d:
            hist_path = os.path.join(d, "history.json")
            now = time.time()
            self._write_history(hist_path, [
                ("web", True, now - 5), ("db", False, now - 5)])
            cfg_path = self._write_config(d, hist_path)
            code, out = _run(["--config", cfg_path, "--healthz"])
            self.assertEqual(code, 0)
            payload = json.loads(out)
            self.assertEqual(payload["status"], "ok")
            self.assertEqual(payload["version"], __version__)
            self.assertEqual(payload["endpoints"], 2)
            # started_at is the earliest recorded check, not the
            # process start.
            self.assertAlmostEqual(payload["started_at"], now - 5,
                                   delta=1)
            self.assertGreaterEqual(payload["uptime_seconds"], 0.0)

    def test_healthz_exits_0_with_no_history_file_configured(self):
        # No history_file anywhere means no persisted history to
        # measure uptime from — the flag still prints the payload
        # (started_at is now, uptime 0) and exits 0, like the
        # live endpoint answering ok.
        with tempfile.TemporaryDirectory() as d:
            cfg_path = self._write_config(d)
            code, out = _run(["--config", cfg_path, "--healthz"])
            self.assertEqual(code, 0)
            payload = json.loads(out)
            self.assertEqual(payload["status"], "ok")
            self.assertEqual(payload["endpoints"], 2)
            self.assertAlmostEqual(payload["started_at"], time.time(),
                                   delta=5)
            self.assertLess(payload["uptime_seconds"], 5)

    def test_healthz_exits_0_when_history_is_stale(self):
        # A stale history is not-ready (--readyz exits 1) but
        # still live: --healthz exits 0.
        with tempfile.TemporaryDirectory() as d:
            hist_path = os.path.join(d, "history.json")
            old = time.time() - 100_000
            self._write_history(hist_path, [
                ("web", True, old), ("db", False, old)])
            cfg_path = self._write_config(d, hist_path)
            code, out = _run(["--config", cfg_path, "--healthz"])
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(out)["status"], "ok")

    def test_healthz_honours_history_file_flag(self):
        with tempfile.TemporaryDirectory() as d:
            hist_path = os.path.join(d, "history.json")
            now = time.time()
            self._write_history(hist_path, [("web", True, now - 30)])
            cfg_path = self._write_config(d)
            code, out = _run(["--config", cfg_path, "--healthz",
                              "--history-file", hist_path])
            self.assertEqual(code, 0)
            payload = json.loads(out)
            self.assertAlmostEqual(payload["started_at"], now - 30,
                                   delta=1)

    def test_healthz_does_not_start_the_monitor(self):
        # main() returns instead of serving forever: the flag is
        # one-shot, and the process exits right after printing.
        with tempfile.TemporaryDirectory() as d:
            cfg_path = self._write_config(d)
            code, _ = _run(["--config", cfg_path, "--healthz"])
            self.assertEqual(code, 0)

    def test_healthz_with_endpoint_is_a_usage_error(self):
        # --healthz covers every configured endpoint, like the
        # live endpoint — --endpoint does not scope it.
        with tempfile.TemporaryDirectory() as d:
            cfg_path = self._write_config(d)
            code, _ = _run(["--config", cfg_path, "--healthz",
                            "--endpoint", "web"])
            self.assertEqual(code, 2)

    def test_healthz_agrees_with_the_live_endpoint(self):
        # Live-server smoke test: the flag's payload agrees with
        # what GET /healthz serves for the same history — the
        # same status, version, and endpoint count. started_at
        # and uptime_seconds differ by design: the live endpoint
        # measures from the monitor's start, the flag from the
        # earliest recorded check, since the history file
        # carries no start time.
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
                    f"http://127.0.0.1:{port}/healthz") as resp:
                self.assertEqual(resp.status, 200)
                live = json.loads(resp.read().decode("utf-8"))
        finally:
            server.shutdown()
            server.server_close()
        with tempfile.TemporaryDirectory() as d:
            hist_path = os.path.join(d, "history.json")
            history.save(hist_path)
            cfg_path = self._write_config(d, hist_path)
            code, out = _run(["--config", cfg_path, "--healthz"])
        self.assertEqual(code, 0)
        flag = json.loads(out)
        self.assertEqual(set(flag), set(live))
        self.assertEqual(flag["status"], live["status"])
        self.assertEqual(flag["version"], live["version"])
        self.assertEqual(flag["endpoints"], live["endpoints"])
        self.assertAlmostEqual(flag["started_at"], now - 5, delta=1)
        self.assertEqual(live["started_at"], STARTED)


if __name__ == "__main__":
    unittest.main()
