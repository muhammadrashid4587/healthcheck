"""Tests for timestamp validation on remote read-back
(`ApiStatusHistory`).

0.180.0 validated the uptime/latency figures and named the
next step: `last_checked_at` was only checked numeric at
load (a bool, Infinity/NaN, or a negative epoch passed) and
`generated_at` was not checked at all, even though it backs
the synthesised entry's checked-at fallback and the SLA
month. 0.181.0 validates both at load like the figures
before them: a finite, positive epoch second, no bools —
anything else is not a snapshot the generating instance
emitted, and the source is rejected whole (fetch renders
it empty).
"""

import math
import unittest

from healthcheck.remote import ApiStatusHistory
from healthcheck.server import status_snapshot

NOW = 1_700_000_000.0
MALFORMED = (0, 0.0, -1.0, math.inf, -math.inf, math.nan,
             True, False, "1700000000")


def _endpoint(name="api", **overrides):
    ep = {"name": name, "status": "UP", "latency_ms": 12.5,
          "last_checked_at": NOW}
    ep.update(overrides)
    return ep


def _remote(*endpoints, generated_at=NOW):
    if not endpoints:
        endpoints = (_endpoint(),)
    return ApiStatusHistory({"generated_at": generated_at,
                             "endpoints": list(endpoints)})


class RemoteTimestampTests(unittest.TestCase):
    def test_valid_timestamps_are_read_back(self):
        remote = _remote()
        self.assertEqual(remote.current("api")["checked_at"], NOW)
        row = status_snapshot(
            remote, [{"name": "api"}], now=NOW)["endpoints"][0]
        self.assertEqual(row["last_checked_at"], NOW)

    def test_integer_timestamps_are_valid(self):
        remote = _remote(_endpoint(last_checked_at=int(NOW)),
                         generated_at=int(NOW))
        self.assertEqual(remote.current("api")["checked_at"],
                         int(NOW))

    def test_null_and_missing_timestamps_still_pass(self):
        # Explicit null last_checked_at: never checked.
        # Missing fields / null generated_at: an older
        # snapshot, read as no stamp.
        nulls = _remote(_endpoint(last_checked_at=None),
                        generated_at=None)
        self.assertGreater(nulls.current("api")["checked_at"], 0)
        older = _endpoint()
        del older["last_checked_at"]
        remote = ApiStatusHistory({"endpoints": [older]})
        self.assertGreater(remote.current("api")["checked_at"], 0)

    def test_malformed_last_checked_at_is_rejected(self):
        for value in MALFORMED:
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    _remote(_endpoint(last_checked_at=value))

    def test_malformed_generated_at_is_rejected(self):
        for value in MALFORMED:
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    _remote(generated_at=value)

    def test_malformed_generated_at_rejected_with_no_endpoints(self):
        with self.assertRaises(ValueError):
            ApiStatusHistory({"generated_at": math.inf,
                              "endpoints": []})

    def test_one_bad_endpoint_rejects_the_snapshot(self):
        with self.assertRaises(ValueError):
            _remote(_endpoint(), _endpoint(
                name="db", last_checked_at=-1.0))


if __name__ == "__main__":
    unittest.main()
