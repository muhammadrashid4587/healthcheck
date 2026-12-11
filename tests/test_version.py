"""Tests for the --version flag."""

import io
import os
import tempfile
import unittest
from contextlib import redirect_stdout

from healthcheck import __version__
from healthcheck.cli import main


def _run_version(argv):
    """Run main() with argv, capturing stdout; return (exit code, output)."""
    buf = io.StringIO()
    try:
        with redirect_stdout(buf):
            main(argv)
    except SystemExit as exc:
        return exc.code, buf.getvalue()
    return None, buf.getvalue()


class VersionFlagTests(unittest.TestCase):
    def test_version_prints_prog_and_version(self):
        code, out = _run_version(["--version"])
        self.assertEqual(code, 0)
        self.assertEqual(out.strip(), f"healthcheck {__version__}")

    def test_version_matches_package_version(self):
        self.assertEqual(__version__, "0.115.0")

    def test_version_needs_no_config_file(self):
        # A deploy script asks the installed healthcheck what version
        # it is — that must work with no config file anywhere near.
        with tempfile.TemporaryDirectory() as d:
            missing = os.path.join(d, "no-such-config.json")
            self.assertFalse(os.path.exists(missing))
            code, out = _run_version(["--config", missing, "--version"])
            self.assertEqual(code, 0)
            self.assertEqual(out.strip(), f"healthcheck {__version__}")

    def test_version_wins_over_other_flags(self):
        # --version answers before anything else runs: no monitor
        # starts, no report is printed, no config is read.
        with tempfile.TemporaryDirectory() as d:
            missing = os.path.join(d, "no-such-config.json")
            code, out = _run_version(
                ["--config", missing, "--version", "--once"])
            self.assertEqual(code, 0)
            self.assertEqual(out.strip(), f"healthcheck {__version__}")


if __name__ == "__main__":
    unittest.main()
