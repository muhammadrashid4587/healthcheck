"""Tests for the --endpoint NAME filter for the one-shot
--cert-expiry-alert: the same scoping --latency-p99-alert gained
in 0.111.0, now for the cert-expiry alert — only the named
endpoint is evaluated, so a cron job can page for one service
without alerting on (or being failed by) the rest of the estate.
An unknown name is a usage error (exit 2) naming the name, like
the reports, and nothing is sent."""

import io
import json
import os
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from healthcheck.checker import CheckResult
from healthcheck.cli import main
from healthcheck.store import History


def _history():
    """Both api (5 days left) and web (10 days left) are inside
    the default 30-day warning window, so an unscoped run alerts
    twice and a scoped run proves it evaluated only the named
    endpoint. far is outside the window and db has no
    certificate. The half hour keeps the whole-days count stable
    between seeding and the run."""
    ref = time.time()
    hist = History()
    for name, expires in (
            ("api", ref + 5 * 86400 + 1800),
            ("web", ref + 10 * 86400 + 1800),
            ("far", ref + 90 * 86400),
            ("db", None)):
        hist.record(CheckResult(name=name, ok=True, latency_ms=10.0,
                                checked_at=ref,
                                cert_expires_at=expires))
    return hist


class _CaptureHandler(BaseHTTPRequestHandler):
    received = []

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(length)
        type(self).received.append((self.path, body))
        self.send_response(200)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *args):
        pass


class CertExpiryAlertEndpointCliTests(unittest.TestCase):
    def setUp(self):
        _CaptureHandler.received = []
        self.server = ThreadingHTTPServer(("127.0.0.1", 0),
                                          _CaptureHandler)
        self.thread = threading.Thread(
            target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.server.server_port}/hook"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def _setup(self, d, webhook=True):
        cfg_path = os.path.join(d, "config.json")
        hist_path = os.path.join(d, "history.json")
        cfg = {
            "history_file": hist_path,
            "endpoints": [
                {"name": "api", "type": "http",
                 "url": "https://example.com"},
                {"name": "web", "type": "http",
                 "url": "https://example.com"},
                {"name": "far", "type": "http",
                 "url": "https://example.com"},
                {"name": "db", "type": "tcp", "host": "127.0.0.1",
                 "port": 5432},
            ],
        }
        if webhook:
            cfg["webhook_url"] = self.url
        with open(cfg_path, "w", encoding="utf-8") as fh:
            json.dump(cfg, fh)
        _history().save(hist_path)
        return cfg_path

    def _run(self, cfg_path, *extra):
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(
                main(["--config", cfg_path, "--cert-expiry-alert",
                      *extra]), 0)
        return out.getvalue()

    def _sent_endpoints(self):
        return [json.loads(body)["endpoint"]
                for _, body in _CaptureHandler.received]

    def test_scoped_alert_fires_only_for_the_named_endpoint(self):
        with tempfile.TemporaryDirectory() as d:
            text = self._run(self._setup(d), "--endpoint", "api")
            self.assertEqual(self._sent_endpoints(), ["api"])
            self.assertIn("Cert expiry alert sent for api:", text)
            self.assertNotIn("web", text)

    def test_scoped_alert_can_name_the_other_warning(self):
        with tempfile.TemporaryDirectory() as d:
            text = self._run(self._setup(d), "--endpoint", "web")
            self.assertEqual(self._sent_endpoints(), ["web"])
            payload = json.loads(_CaptureHandler.received[0][1])
            self.assertEqual(payload["type"], "cert_expiry")
            self.assertEqual(payload["days_remaining"], 10)
            self.assertEqual(payload["warn_days"], 30)
            self.assertIn("Cert expiry alert sent for web:", text)

    def test_scoped_alert_outside_the_window_sends_nothing(self):
        with tempfile.TemporaryDirectory() as d:
            text = self._run(self._setup(d), "--endpoint", "far")
            self.assertEqual(_CaptureHandler.received, [])
            self.assertIn(
                "No certificates expiring soon to alert on.", text)

    def test_scoped_alert_with_no_certificate_sends_nothing(self):
        with tempfile.TemporaryDirectory() as d:
            text = self._run(self._setup(d), "--endpoint", "db")
            self.assertEqual(_CaptureHandler.received, [])
            self.assertIn(
                "No certificates expiring soon to alert on.", text)

    def test_unknown_endpoint_exits_2_and_sends_nothing(self):
        with tempfile.TemporaryDirectory() as d:
            cfg_path = self._setup(d)
            err = io.StringIO()
            with redirect_stderr(err):
                with self.assertRaises(SystemExit) as ctx:
                    main(["--config", cfg_path, "--cert-expiry-alert",
                          "--endpoint", "nope"])
            self.assertEqual(ctx.exception.code, 2)
            self.assertIn("unknown endpoint: nope", err.getvalue())
            self.assertEqual(_CaptureHandler.received, [])

    def test_unknown_endpoint_exits_2_without_a_webhook(self):
        # The name is validated before the no-webhook early
        # return, so a typo cannot pass silently just because
        # nothing could have been sent anyway.
        with tempfile.TemporaryDirectory() as d:
            cfg_path = self._setup(d, webhook=False)
            err = io.StringIO()
            with redirect_stderr(err):
                with self.assertRaises(SystemExit) as ctx:
                    main(["--config", cfg_path, "--cert-expiry-alert",
                          "--endpoint", "nope"])
            self.assertEqual(ctx.exception.code, 2)
            self.assertIn("unknown endpoint: nope", err.getvalue())

    def test_endpoint_without_a_scoped_flag_is_rejected(self):
        with tempfile.TemporaryDirectory() as d:
            cfg_path = self._setup(d)
            err = io.StringIO()
            with redirect_stderr(err):
                with self.assertRaises(SystemExit) as ctx:
                    main(["--config", cfg_path, "--endpoint", "api"])
            self.assertEqual(ctx.exception.code, 2)
            self.assertIn("--cert-expiry-alert", err.getvalue())


if __name__ == "__main__":
    unittest.main()
