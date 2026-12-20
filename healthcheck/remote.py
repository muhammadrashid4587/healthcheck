"""Remote status-page source: scrape another healthcheck instance's
`GET /api/status` over HTTP.

`fetch_remote_status` fetches the JSON snapshot a remote instance
serves (the same shape `status_snapshot` returns) and wraps it in an
`ApiStatusHistory` — a `History` that answers from the snapshot
instead of recorded checks, so the static status page can render the
remote instance under its own labelled section with the same rules
as a local source.

A snapshot is not history: it carries the remote instance's current
status and its uptime figures (all-time, 24h, 7d, computed by the
remote instance with the same rules), its latency percentiles and
the p95/p99 latency-alert state it judged them against (threshold,
alert, sample size, and when the breach alert fired), and its
window those percentiles and alerts were judged over
(`latency_p95_window_hours`), its TLS certificate expiry with
the warning window and when the
cert-expiry alert fired, its SLA target with this month's
breach, shortfall and when the breach alert fired, and its
current outage with the fail streak, alert threshold, re-page
cooldown and when it last paged, the HTTP request it is
checked with (method, extra header names, expected status),
how it is checked and last answered (its own check
interval, latency budget, retries spent on the most recent
check, and the actual HTTP status that check returned), and
the policy around those checks (retries spent across its
recorded history, whether a failed check is retried, the
endpoint it depends on, and its maintenance windows),
how it is checked at all (its `type` — http or tcp), its
downtime / incident aggregates (the outage time in the
last 24h / 7d / 30d, its recent incidents, and their
duration histogram), and why it last failed (the error
string of its most recent failed check), but no per-check
records. So there is
no latency sparkline for a remote source — the page shows
"-" for the sparkline rather than inventing one from one
sample — while its Downtime column, incident list and Last error
column render from the aggregates and error its snapshot
reports. A remote endpoint
that is DOWN at scrape time is still counted down in the
section banner, like a local one.

An unreachable instance, a non-200 response, bad JSON, or a payload
that is not a status snapshot logs a warning and returns None — the
caller renders that source's section empty instead of taking the
whole page down.
"""

from __future__ import annotations

import json
import logging
import math
import time
import urllib.error
import urllib.request

from .checker import normalize_http_method
from .maintenance import parse_maintenance_window
from .store import History

log = logging.getLogger("healthcheck")

# Statuses a remote instance can report for an endpoint; anything
# else in a payload is not a status snapshot we understand.
KNOWN_STATUSES = ("UP", "DOWN", "SKIPPED", "MAINTENANCE", "UNKNOWN")

# How long to wait for a remote instance's /api/status before giving
# up on that source (seconds).
DEFAULT_TIMEOUT = 5.0


class ApiStatusHistory(History):
    """A History backed by one remote /api/status snapshot.

    Uptime and latency figures come straight from the snapshot —
    they were computed by the remote instance with the same rules
    as the local history math — while `recent` is empty, because a
    snapshot carries no per-check records: no sparkline. Its
    downtime windows, recent incidents and duration histogram
    are read back from the aggregates the snapshot carries
    (`downtime_incident_state`). `current` synthesises one entry
    per endpoint from its snapshot status, so `endpoint_status`
    and the page table
    judge it exactly like a local endpoint.
    """

    def __init__(self, snapshot, maxlen=100):
        super().__init__(maxlen=maxlen)
        if not isinstance(snapshot, dict):
            raise ValueError(
                f"remote status snapshot must be an object, not "
                f"{type(snapshot).__name__}")
        endpoints = snapshot.get("endpoints")
        if not isinstance(endpoints, list):
            raise ValueError(
                "remote status snapshot has no 'endpoints' list")
        self._snapshot = {}
        for ep in endpoints:
            if not isinstance(ep, dict) or not isinstance(
                    ep.get("name"), str):
                raise ValueError(
                    f"remote status endpoint is not an object with a "
                    f"name: {ep!r}")
            status = ep.get("status")
            if status not in KNOWN_STATUSES:
                raise ValueError(
                    f"remote endpoint {ep['name']!r} has unknown "
                    f"status {status!r}")
            # The core figures are validated at load, like their
            # types always were: an uptime is a finite percentage
            # in [0, 100] and a latency a finite, non-negative
            # number of milliseconds — the generating instance
            # computes both that way, so a bool, a non-finite
            # figure (JSON's Infinity/NaN parse in Python), or
            # one out of range is not a snapshot it emitted, and
            # the whole source renders empty rather than showing
            # 101% uptime or a negative latency. Null (no data /
            # no check yet) and a missing field (an older
            # snapshot) still pass, exactly as before.
            for key in ("uptime_pct", "uptime_24h_pct", "uptime_7d_pct",
                        "uptime_30d_pct"):
                value = ep.get(key)
                if value is not None and (
                        isinstance(value, bool)
                        or not isinstance(value, (int, float))
                        or not math.isfinite(value)
                        or not 0 <= value <= 100):
                    raise ValueError(
                        f"remote endpoint {ep['name']!r}: {key} must be "
                        f"a finite percentage between 0 and 100 or "
                        f"null, not {value!r}")
            latency = ep.get("latency_ms")
            if latency is not None and (
                    isinstance(latency, bool)
                    or not isinstance(latency, (int, float))
                    or not math.isfinite(latency) or latency < 0):
                raise ValueError(
                    f"remote endpoint {ep['name']!r}: latency_ms must "
                    f"be a finite, non-negative number or null, not "
                    f"{latency!r}")
            # The timestamps are validated the same way: a
            # last-checked time is a finite, positive epoch
            # second — the generating instance stamps it from
            # a recorded check — so a bool, a non-finite figure
            # (JSON's Infinity/NaN parse in Python), or a
            # zero/negative time is not a snapshot it emitted.
            # Null (never checked) and a missing field (an
            # older snapshot) still pass, exactly as before.
            checked_at = ep.get("last_checked_at")
            if checked_at is not None and (
                    isinstance(checked_at, bool)
                    or not isinstance(checked_at, (int, float))
                    or not math.isfinite(checked_at)
                    or checked_at <= 0):
                raise ValueError(
                    f"remote endpoint {ep['name']!r}: last_checked_at "
                    f"must be a finite, positive epoch second or "
                    f"null, not {checked_at!r}")
            self._snapshot[ep["name"]] = ep
        # The snapshot's own stamp gets the same validation:
        # it backs the synthesised entry's checked-at fallback
        # and the SLA month, so a bool, non-finite, or
        # zero/negative figure must not be judged from.
        # Missing/null (an older snapshot) still passes and
        # reads as no stamp, exactly as before.
        generated_at = snapshot.get("generated_at")
        if generated_at is not None and (
                isinstance(generated_at, bool)
                or not isinstance(generated_at, (int, float))
                or not math.isfinite(generated_at)
                or generated_at <= 0):
            raise ValueError(
                f"remote status snapshot: generated_at must be a "
                f"finite, positive epoch second or null, not "
                f"{generated_at!r}")
        self._generated_at = generated_at

    def names(self):
        return sorted(self._snapshot)

    def _entry(self, name):
        ep = self._snapshot.get(name)
        if ep is None:
            return None
        status = ep["status"]
        if status == "UNKNOWN":
            return None
        checked_at = ep.get("last_checked_at")
        if checked_at is None:
            checked_at = self._generated_at or time.time()
        # The most recent check's reported facts, when the
        # snapshot carries them readably: the synthesised entry
        # carries them like a recorded one, so the HTTP status
        # and Retries columns (and a re-served row) show what
        # the remote check actually returned and spent. An
        # older or malformed snapshot reports neither: the code
        # stays None and retries stays None — unknown, never an
        # invented 0.
        reported = self.check_state(name) or {}
        # The dependency the snapshot reported, when it reports
        # one readably: the synthesised entry carries it like a
        # recorded skip does, so a SKIPPED remote endpoint names
        # what it is waiting on. An older or malformed snapshot
        # names none.
        policy = self.check_policy_state(name) or {}
        depends_on = policy.get("depends_on")
        # A DOWN endpoint's most recent check is a failed one,
        # so the error its snapshot reported as `last_error`
        # is that check's error: the synthesised entry carries
        # it like a recorded one. For any other status the
        # reported error may belong to an older check (a
        # recovered endpoint keeps it), so the entry does not
        # claim it as its own.
        last_error = (self.last_error(name)
                      if status == "DOWN" else None)
        entry = {
            "ok": status == "UP",
            "latency_ms": round(ep["latency_ms"], 1)
            if ep.get("latency_ms") is not None else 0.0,
            "status_code": reported.get("status_code"),
            "retries": reported.get("retries"),
            "error": last_error,
            "checked_at": checked_at,
            "skipped": status == "SKIPPED",
            "depends_on": depends_on,
            "unconfirmed": False,
            "maintenance": status == "MAINTENANCE",
        }
        if status == "SKIPPED" and depends_on:
            # The snapshot does not say why the dependency is not
            # up; name it, so the page shows the reason like a
            # local skip does.
            entry["error"] = (f"dependency {depends_on!r} is "
                              f"not up")
        return entry

    def current(self, name):
        return self._entry(name)

    def recent(self, name, n=10):
        # A snapshot has no per-check records: no sparkline can
        # be derived from it, and none is invented. (Its
        # incidents are the reported aggregates, read back by
        # `recent_incidents`.)
        return []

    def uptime_pct(self, name):
        ep = self._snapshot.get(name)
        return None if ep is None else ep.get("uptime_pct")

    def uptime_pct_window(self, name, seconds, now=None):
        ep = self._snapshot.get(name)
        if ep is None:
            return None
        if seconds == 24 * 3600:
            return ep.get("uptime_24h_pct")
        if seconds == 7 * 24 * 3600:
            return ep.get("uptime_7d_pct")
        if seconds == 30 * 24 * 3600:
            return ep.get("uptime_30d_pct")
        return ep.get("uptime_pct")

    def latency_percentiles(self, name, seconds=24 * 3600, now=None):
        """The snapshot's reported latency percentiles, or None.

        Reads `latency_percentiles` back out of the snapshot —
        the {"p50", "p95", "p99"} figures (ms) the remote
        instance's `GET /api/status` judged its percentiles
        column and p95/p99 alert columns from, so a remote
        source's column renders like a local endpoint's and a
        re-served row keeps the figures it was scraped with.
        The figures are as reported, over the remote
        instance's own window; a snapshot carries no per-check
        records to re-judge them over another one.

        An older snapshot that does not carry the field, and
        an explicit null (no latency readings in the window),
        both return None. So does a malformed one: anything
        but exactly the three percentile keys, a value that
        is not a finite, non-negative number (a bool, a
        string, a null, a negative or non-finite figure), or
        figures out of order — nearest-rank percentiles of
        one sample always satisfy p50 <= p95 <= p99, so a
        dict that does not is not one the generating instance
        emitted. No figures are invented or partially read
        back: the column stays "-" and a re-served row
        reports null, like the malformed fields before it.
        """
        ep = self._snapshot.get(name)
        if ep is None:
            return None
        pct = ep.get("latency_percentiles")
        if not isinstance(pct, dict) \
                or set(pct) != {"p50", "p95", "p99"}:
            return None
        for value in pct.values():
            if (isinstance(value, bool)
                    or not isinstance(value, (int, float))
                    or not math.isfinite(value) or value < 0):
                return None
        if not pct["p50"] <= pct["p95"] <= pct["p99"]:
            return None
        return {"p50": pct["p50"], "p95": pct["p95"],
                "p99": pct["p99"]}

    def latency_summary(self, name, seconds=24 * 3600, now=None):
        # A snapshot has percentiles but no sum of the latencies
        # behind them, so there is no summary to report.
        return None

    def latency_percentiles_checks(self, name, seconds=24 * 3600,
                                   now=None):
        # The count the remote instance reported beside its
        # percentiles (`latency_percentiles_checks` in its
        # /api/status payload), so its figures can be weighted
        # like a local endpoint's. An older snapshot carries no
        # count: return None rather than inventing one — in
        # particular, never 0, which would claim no check ran
        # behind figures that are right there.
        ep = self._snapshot.get(name)
        if ep is None:
            return None
        checks = ep.get("latency_percentiles_checks")
        if isinstance(checks, bool) or not isinstance(checks, int) \
                or checks < 0:
            return None
        return checks

    def _latency_alert_state(self, name, percentile):
        """One percentile's reported alert state, or None.

        Reads `latency_<percentile>_threshold_ms`,
        `latency_<percentile>_alert`,
        `latency_<percentile>_checks` and
        `latency_<percentile>_alerted_at` back out of the
        snapshot, with the percentile figure itself from
        `latency_percentiles` — the same fields the remote
        instance's `GET /api/status` judged its own alert
        columns from, so a remote source's columns render like
        a local endpoint's (alerted time included) instead of a
        bare "-" for want of endpoint config. The state is the
        shape `server.endpoint_latency_p95_alert` returns:
        {"alert", "<percentile>_ms", "checks", "threshold_ms",
        "alerted_at"}. The alerted-at field is optional — an
        older snapshot without it still reads back, with no
        alerted time — since it only decorates a firing alert.

        An older snapshot that does not carry the alert fields
        at all returns None — unknown, not "no threshold" —
        and so does a malformed or self-contradictory one (a
        non-positive or non-finite threshold, a non-boolean
        alert, a bad count, an alert that disagrees with the
        figure and
        threshold beside it): no state is invented, and the
        column stays "-". An explicit null threshold is a
        reported state, though: the remote endpoint has no
        threshold, so the state carries it and the column
        shows "-" for that reason instead. The figures are as
        reported, over the remote instance's own window; a
        snapshot carries no per-check records to re-judge
        them over another one, exactly as its percentiles
        already behave.
        """
        ep = self._snapshot.get(name)
        if ep is None:
            return None
        prefix = f"latency_{percentile}"
        if not all(f"{prefix}_{suffix}" in ep
                   for suffix in ("threshold_ms", "alert", "checks")):
            return None
        threshold = ep[f"{prefix}_threshold_ms"]
        if threshold is not None and (
                isinstance(threshold, bool)
                or not isinstance(threshold, (int, float))
                or not math.isfinite(threshold)
                or threshold <= 0):
            return None
        alert = ep[f"{prefix}_alert"]
        if not isinstance(alert, bool):
            return None
        checks = ep[f"{prefix}_checks"]
        if isinstance(checks, bool) or not isinstance(checks, int) \
                or checks < 0:
            return None
        # The figure comes through the same validated
        # read-back as the percentiles column, so a malformed
        # dict (a missing or extra key, a bad value, figures
        # out of order) yields no figure here either — and
        # beside a non-zero check count that contradicts the
        # snapshot, so no alert state is judged from it.
        pct = self.latency_percentiles(name)
        if pct is None and ep.get("latency_percentiles") is not None:
            return None
        value = pct.get(percentile) if pct is not None else None
        # The reported fields must agree with each other, as
        # they do in a payload this code generated: no readings
        # means no figure and no alert, and the alert is the
        # figure crossing the threshold. A snapshot that
        # contradicts itself cannot be judged, so none is.
        if (checks == 0) != (value is None):
            return None
        judged = (threshold is not None and value is not None
                  and value > threshold)
        if alert != judged:
            return None
        # When the breach alert fired for the current crossing,
        # or None when it has not fired (or an older snapshot
        # does not carry the field). A time beside a non-firing
        # alert contradicts the re-arm rule — a healed breach
        # drops its record — so that snapshot is not judged.
        alerted_at = ep.get(f"{prefix}_alerted_at")
        if alerted_at is not None and (
                isinstance(alerted_at, bool)
                or not isinstance(alerted_at, (int, float))
                or not math.isfinite(alerted_at)
                or alerted_at <= 0 or not alert):
            return None
        return {
            "alert": alert,
            f"{percentile}_ms": value,
            "checks": checks,
            "threshold_ms": threshold,
            "alerted_at": alerted_at,
        }

    def latency_p95_alert_state(self, name):
        """The snapshot's reported p95 alert state, or None.

        See `_latency_alert_state`: None for an older snapshot
        without the alert fields, or a malformed one.
        """
        return self._latency_alert_state(name, "p95")

    def latency_p99_alert_state(self, name):
        """The snapshot's reported p99 alert state, or None.

        The p99 twin of `latency_p95_alert_state`.
        """
        return self._latency_alert_state(name, "p99")

    def latency_window_state(self, name):
        """The snapshot's reported latency window, or None.

        Reads `latency_p95_window_hours` back out of the
        snapshot — the effective window the remote instance's
        `GET /api/status` judged its percentiles and p95/p99
        alert columns over (the endpoint's own override when
        it sets one, else that instance's configured default),
        so a re-served row, the latency snapshot rows and the
        `healthcheck_latency_p95_window_hours` gauge keep the
        window the figures were scraped with instead of the
        local default a bare endpoint would otherwise read
        as. The state carries the one field under its snapshot
        name.

        An older snapshot that does not carry the field at
        all returns None — unknown, not the 24-hour default —
        and so does a malformed one (null, a bool, a string, a
        non-positive or non-finite number: the generating
        instance always emits the effective window as a
        positive number, fractions included, so anything else
        is not a window it judged over): no state is invented,
        and the local default applies, like the fields before
        it. A caller naming its own per-endpoint window, or
        an explicit per-call window, still wins over the
        reported one (see `server.endpoint_p95_window_hours`).
        """
        ep = self._snapshot.get(name)
        if ep is None or "latency_p95_window_hours" not in ep:
            return None
        window = ep["latency_p95_window_hours"]
        if (isinstance(window, bool)
                or not isinstance(window, (int, float))
                or not math.isfinite(window) or window <= 0):
            return None
        return {"latency_p95_window_hours": window}

    def cert_expiry_alert_state(self, name):
        """The snapshot's reported cert-expiry state, or None.

        Reads `cert_expires_at`, `cert_expiry_warn_days` and
        `cert_expiry_alerted_at` back out of the snapshot — the
        same fields the remote instance's `GET /api/status`
        judged its own Cert expires column from, so a remote
        source's column renders like a local endpoint's
        (alerted time included) instead of a bare "-" for want
        of per-check records. The state is
        {"cert_expires_at", "warn_days", "alerted_at"}; the
        warning window and the alerted-at field are optional —
        an older snapshot without either still reads back, with
        no reported window (the caller defaults it) and no
        alerted time — since the window only decides "(soon)"
        and the alerted time only decorates the cell.

        An older snapshot that does not carry `cert_expires_at`
        at all returns None — unknown, not "no certificate" —
        and so does a malformed or self-contradictory one (a
        non-positive or non-finite expiry, a non-positive
        or non-finite warning window, a bad alerted time, an
        alerted time beside no certificate at all): no state
        is invented, and the column stays "-". An
        explicit null expiry is a reported state, though: the
        remote endpoint saw no certificate, so the state
        carries it and the column shows "-" for that reason
        instead. An alerted time beside a certificate outside
        the warning window is not a contradiction — the record
        is per certificate, and a warning window narrowed after
        the alert fired does not un-fire it, exactly as a local
        record still counts then.
        """
        ep = self._snapshot.get(name)
        if ep is None or "cert_expires_at" not in ep:
            return None
        expires_at = ep["cert_expires_at"]
        if expires_at is not None and (
                isinstance(expires_at, bool)
                or not isinstance(expires_at, (int, float))
                or not math.isfinite(expires_at)
                or expires_at <= 0):
            return None
        warn_days = ep.get("cert_expiry_warn_days")
        if warn_days is not None and (
                isinstance(warn_days, bool)
                or not isinstance(warn_days, (int, float))
                or not math.isfinite(warn_days)
                or warn_days <= 0):
            return None
        # When the cert-expiry alert fired for this certificate,
        # or None when it has not fired (or an older snapshot
        # does not carry the field). A time beside no
        # certificate contradicts the per-certificate record —
        # there is no certificate it could have fired for — so
        # that snapshot is not judged.
        alerted_at = ep.get("cert_expiry_alerted_at")
        if alerted_at is not None and (
                isinstance(alerted_at, bool)
                or not isinstance(alerted_at, (int, float))
                or not math.isfinite(alerted_at)
                or alerted_at <= 0 or expires_at is None):
            return None
        return {
            "cert_expires_at": expires_at,
            "warn_days": warn_days,
            "alerted_at": alerted_at,
        }

    def sla_breach_alert_state(self, name):
        """The snapshot's reported SLA breach state, or None.

        Reads `sla_target`, `sla_breach`, `sla_shortfall_pct`
        and `sla_breach_alerted_at` back out of the snapshot —
        the same fields the remote instance's `GET /api/status`
        judged its own SLA breach column from, so a remote
        source's column renders like a local endpoint's
        (alerted time included) instead of a bare "-" for want
        of endpoint config or per-check records. The state is
        {"target", "breach", "shortfall_pct", "alerted_at",
        "month"}; the alerted-at field is optional — an older
        snapshot without it still reads back, with no alerted
        time — since it only decorates a breach. `month` is
        the snapshot's own calendar month (from
        `generated_at`, None when that is missing or unusable):
        the breach figures describe that month, so a caller
        judging a different one must not use them.

        An older snapshot that does not carry the target /
        breach / shortfall fields at all returns None —
        unknown, not "no target" — and so does a malformed or
        self-contradictory one (a target outside (0, 100], a
        non-boolean breach, a shortfall beside no breach or
        none beside a breach, a shortfall past the target, an
        alerted time beside no target, or one outside the
        snapshot's month): no state is invented, and the column
        stays "-". An explicit null target is a reported state,
        though: the remote endpoint has no target, so the state
        carries it and the column shows "-" for that reason
        instead. An alerted time beside no current breach is
        not a contradiction — the alert fired earlier in the
        month and uptime has since recovered past the target,
        exactly as a local record still counts then; only the
        breach cell hides it, as a local one does.
        """
        ep = self._snapshot.get(name)
        if ep is None or not all(
                key in ep for key in ("sla_target", "sla_breach",
                                      "sla_shortfall_pct")):
            return None
        target = ep["sla_target"]
        if target is not None and (
                isinstance(target, bool)
                or not isinstance(target, (int, float))
                or not 0 < target <= 100):
            return None
        breach = ep["sla_breach"]
        if not isinstance(breach, bool):
            return None
        shortfall = ep["sla_shortfall_pct"]
        if breach:
            if (target is None or isinstance(shortfall, bool)
                    or not isinstance(shortfall, (int, float))
                    or not 0 < shortfall <= target):
                return None
        elif shortfall is not None:
            return None
        generated = self._generated_at
        month = None
        if (isinstance(generated, (int, float))
                and not isinstance(generated, bool)
                and generated > 0):
            stamp = time.localtime(generated)
            month = f"{stamp.tm_year:04d}-{stamp.tm_mon:02d}"
        # When the breach alert fired this month, or None when
        # it has not fired (or an older snapshot does not carry
        # the field). A time beside no target contradicts the
        # per-month record — there is no target it could have
        # breached — and so does one outside the snapshot's
        # month, which the generating instance never emits.
        alerted_at = ep.get("sla_breach_alerted_at")
        if alerted_at is not None:
            if (isinstance(alerted_at, bool)
                    or not isinstance(alerted_at, (int, float))
                    or not math.isfinite(alerted_at)
                    or alerted_at <= 0 or target is None):
                return None
            if month is not None:
                stamp = time.localtime(alerted_at)
                if f"{stamp.tm_year:04d}-{stamp.tm_mon:02d}" != month:
                    return None
        return {
            "target": target,
            "breach": breach,
            "shortfall_pct": shortfall,
            "alerted_at": alerted_at,
            "month": month,
        }

    def down_alert_state(self, name):
        """The snapshot's reported down-alert state, or None.

        Reads `down_since`, `consecutive_failures`,
        `alert_threshold`, `alert_cooldown_s` and
        `last_alerted_at` back out of the snapshot — the same
        fields the remote instance's `GET /api/status` judged
        its own Down since / Fail streak / Alert at / Cooldown
        columns from, so a remote source's columns render like
        a local endpoint's (re-alert countdown included)
        instead of "-" / 0 / the default threshold for want of
        endpoint config or per-check records. The state carries
        those five fields under their snapshot names; the
        last-paged field is optional — an older snapshot
        without it still reads back, with no paged time — since
        it only decorates the cooldown. The remaining-cooldown
        figure is not read back: it is derived from the
        cooldown and the paged time, exactly as a local row
        derives it, so it can never disagree with them.

        An older snapshot that does not carry the outage /
        streak / threshold / cooldown fields at all returns
        None — unknown, not "no outage" — and so does a
        malformed or self-contradictory one (a bad alert
        threshold, a non-positive or non-finite cooldown, a
        bad streak, a streak beside no outage start or the
        reverse, a DOWN endpoint with no
        failure run, a failure run beside a SKIPPED /
        MAINTENANCE / UNKNOWN status, a paged time beside no
        outage or before the outage started): no state is
        invented, and the columns stay as they were. An
        explicit null cooldown is a reported state, though:
        the remote endpoint never re-pages, so the state
        carries it and the column shows "-" for that reason
        instead. A still-UP endpoint may carry a failure run —
        unconfirmed failures below the flap threshold — and a
        paged time beside it is not judged either way, since
        the flap threshold is not in the snapshot.
        """
        ep = self._snapshot.get(name)
        if ep is None or not all(
                key in ep for key in ("down_since",
                                      "consecutive_failures",
                                      "alert_threshold",
                                      "alert_cooldown_s")):
            return None
        down_since = ep["down_since"]
        if down_since is not None and (
                isinstance(down_since, bool)
                or not isinstance(down_since, (int, float))
                or not math.isfinite(down_since)
                or down_since <= 0):
            return None
        streak = ep["consecutive_failures"]
        if isinstance(streak, bool) or not isinstance(streak, int) \
                or streak < 0:
            return None
        threshold = ep["alert_threshold"]
        if isinstance(threshold, bool) \
                or not isinstance(threshold, int) or threshold < 1:
            return None
        cooldown = ep["alert_cooldown_s"]
        if cooldown is not None and (
                isinstance(cooldown, bool)
                or not isinstance(cooldown, (int, float))
                or not math.isfinite(cooldown)
                or cooldown <= 0):
            return None
        # The outage start and the streak are the same run of
        # failures, so they are present together or not at
        # all; a DOWN endpoint is that run confirmed, and a
        # skipped / maintenance / never-checked endpoint ran
        # no check that could start one.
        if (streak == 0) != (down_since is None):
            return None
        status = ep["status"]
        if status == "DOWN" and down_since is None:
            return None
        if status in ("SKIPPED", "MAINTENANCE", "UNKNOWN") \
                and down_since is not None:
            return None
        # When the current outage last paged, or None when it
        # never paged (or an older snapshot does not carry the
        # field). A time beside no outage contradicts the
        # per-outage record — a recovery clears it — and so
        # does one before the outage started, which the
        # generating instance never emits.
        last_alerted_at = ep.get("last_alerted_at")
        if last_alerted_at is not None and (
                isinstance(last_alerted_at, bool)
                or not isinstance(last_alerted_at, (int, float))
                or not math.isfinite(last_alerted_at)
                or last_alerted_at <= 0 or down_since is None
                or last_alerted_at < down_since):
            return None
        return {
            "down_since": down_since,
            "consecutive_failures": streak,
            "alert_threshold": threshold,
            "alert_cooldown_s": cooldown,
            "last_alerted_at": last_alerted_at,
        }

    def down_since(self, name):
        """The snapshot's reported outage start, or None.

        From the same reported state `down_alert_state` reads
        back, so a malformed or self-contradictory snapshot
        shows no outage start rather than a duration beside a
        streak that cannot be judged.
        """
        state = self.down_alert_state(name)
        return None if state is None else state["down_since"]

    def consecutive_failures(self, name):
        """The snapshot's reported fail streak, or 0.

        From the same reported state `down_alert_state` reads
        back, so the streak and the outage clock are the same
        run and can never disagree.
        """
        state = self.down_alert_state(name)
        return 0 if state is None else state["consecutive_failures"]

    def http_request_state(self, name):
        """The snapshot's reported HTTP request config, or None.

        Reads `method`, `headers` and `expect_status` back out
        of the snapshot — the same fields the remote instance's
        `GET /api/status` judged its own Method / Headers / HTTP
        status columns from, so a remote source's columns render
        like a local endpoint's (`HEAD`, `Authorization,
        X-Api-Key`, `expected 204, got 204`) instead of "-" for
        want of endpoint config. The state carries those three
        fields under their snapshot names; `headers` is the
        sorted list of header names the payload carries (never
        values — those never leave the generating instance's
        config), or None when the check sends none. The actual
        status code is not part of the state: it is a per-check
        fact, read back separately by `check_state`, so the
        HTTP status cell shows `got -` when that state is
        absent or unreadable.

        An older snapshot that does not carry the three fields
        at all returns None — unknown, not "default GET, no
        headers, any 2xx/3xx" — and so does a malformed or
        self-contradictory one (a method outside the allowed
        set, a header list that is empty, holds a blank or
        non-string name, or repeats one, an expected status
        outside 100-599, any of the three set beside a `tcp`
        or unknown `type`, which config load rejects): no
        state is invented, and the columns stay "-". Explicit
        nulls are a reported state, though: the remote endpoint
        uses the default GET, sends no extra headers, and
        accepts any 2xx/3xx, so the state carries them and the
        columns show "-" for that reason instead.
        """
        ep = self._snapshot.get(name)
        if ep is None or not all(
                key in ep for key in ("method", "headers",
                                      "expect_status")):
            return None
        try:
            method = normalize_http_method(ep["method"])
        except ValueError:
            return None
        headers = ep["headers"]
        if headers is not None and (
                not isinstance(headers, list) or not headers
                or any(not isinstance(header, str)
                       or not header.strip() for header in headers)
                or len(set(headers)) != len(headers)):
            return None
        expect_status = ep["expect_status"]
        if expect_status is not None and (
                isinstance(expect_status, bool)
                or not isinstance(expect_status, int)
                or not 100 <= expect_status <= 599):
            return None
        # Only http endpoints carry a method, headers, or an
        # expected status; config load rejects any of the three
        # on a tcp endpoint, and an unknown type is one the
        # checker would reject outright. An older snapshot with
        # no `type` at all is not judged on it.
        if "type" in ep and ep["type"] not in ("http", "tcp"):
            return None
        if ep.get("type") == "tcp" and (
                method is not None or headers is not None
                or expect_status is not None):
            return None
        return {
            "method": method,
            "headers": sorted(headers) if headers else None,
            "expect_status": expect_status,
        }

    def check_state(self, name):
        """The snapshot's reported check settings/result, or None.

        Reads `check_interval_s`, `max_latency_ms`, `retries`
        and `status_code` back out of the snapshot — the same
        fields the remote instance's `GET /api/status` judged
        its own Check every / Latency budget / Retries / HTTP
        status columns from, so a remote source's columns
        render like a local endpoint's (`60 s`, `500 ms`, `1`,
        `expected 204, got 204`) instead of "-" for want of
        endpoint config or per-check records. The state carries
        those four fields under their snapshot names; the
        synthesised current entry carries the reported retries
        and status code too, like a recorded check.

        An older snapshot that does not carry the four fields
        at all returns None — unknown, not "global interval,
        no budget, no retries, no code" — and so does a
        malformed or self-contradictory one (a non-positive
        or non-finite interval or budget, retries outside
        0/1, a status code outside 100-599, retries or a code
        beside a status no check ran for, a retry beside a
        skipped / maintenance round, a code beside a `tcp` or
        unknown `type`): no state is invented, and the columns
        stay "-". Explicit nulls are a reported state, though:
        the remote endpoint uses the global interval, has no
        latency budget, and (never checked, TCP, or no
        response) returned no code, so the state carries them
        and the columns show "-" for that reason instead.
        """
        ep = self._snapshot.get(name)
        if ep is None or not all(
                key in ep for key in ("check_interval_s",
                                      "max_latency_ms", "retries",
                                      "status_code")):
            return None
        for key in ("check_interval_s", "max_latency_ms"):
            value = ep[key]
            if value is not None and (
                    isinstance(value, bool)
                    or not isinstance(value, (int, float))
                    or not math.isfinite(value) or value <= 0):
                return None
        retries = ep["retries"]
        if retries is not None and (
                isinstance(retries, bool)
                or not isinstance(retries, int)
                or retries not in (0, 1)):
            return None
        status_code = ep["status_code"]
        if status_code is not None and (
                isinstance(status_code, bool)
                or not isinstance(status_code, int)
                or not 100 <= status_code <= 599):
            return None
        # Retries are None exactly when never checked (UNKNOWN)
        # and 0/1 once a check round was recorded — a skipped
        # or maintenance round ran no attempt that could be
        # retried, so it always reports 0. A status code needs
        # a check that actually ran over HTTP: none beside
        # UNKNOWN / SKIPPED / MAINTENANCE, and none for tcp.
        # An older snapshot with no `type` at all is not judged
        # on it; an unknown type is one the checker rejects.
        status = ep["status"]
        if (retries is None) != (status == "UNKNOWN"):
            return None
        if status in ("SKIPPED", "MAINTENANCE") and retries != 0:
            return None
        if status in ("UNKNOWN", "SKIPPED", "MAINTENANCE") \
                and status_code is not None:
            return None
        if "type" in ep and ep["type"] not in ("http", "tcp"):
            return None
        if ep.get("type") == "tcp" and status_code is not None:
            return None
        return {
            "check_interval_s": ep["check_interval_s"],
            "max_latency_ms": ep["max_latency_ms"],
            "retries": retries,
            "status_code": status_code,
        }

    def check_policy_state(self, name):
        """The snapshot's reported retry/dependency policy, or None.

        Reads `retries_total`, `retry_on_failure`, `depends_on`
        and `maintenance_windows` back out of the snapshot —
        the same fields the remote instance's `GET /api/status`
        judged its own Depends on / Maintenance columns and
        its retries-total / retry / dependency / window-count
        gauges from, so a remote source's columns render like a
        local endpoint's (`db`, `Sat 02:00–04:00`) instead of
        "-" for want of endpoint config, and a re-served row
        keeps the total and the effective retry setting it was
        scraped with instead of an invented 0 / on. The state
        carries those four fields under their snapshot names;
        the windows are copies in the snapshot's own
        {start, end, days} shape, and the synthesised current
        entry carries the reported dependency too, like a
        recorded skip.

        An older snapshot that does not carry the four fields
        at all returns None — unknown, not "no retries spent,
        retries on, no dependency, no windows" — and so does a
        malformed or self-contradictory one (a negative or
        non-integer total, a non-boolean retry setting, a
        dependency that is not another endpoint in the
        snapshot or that cycles back, a window list config
        load would reject, a total beside a never-checked
        status, or a total smaller than the retries the most
        recent check alone spent): no state is invented, and
        the columns stay "-". Explicit null / empty values are
        a reported state, though: the remote endpoint has no
        dependency and declares no windows, so the state
        carries them and the columns show "-" for that reason
        instead. A retry setting of off beside retries already
        spent is not a contradiction — the setting can be
        turned off after those checks ran, exactly as a local
        history still sums them — and neither is a SKIPPED
        status beside no dependency or a MAINTENANCE one beside
        no windows, since a reload can drop the config while
        the recorded round still stands.
        """
        ep = self._snapshot.get(name)
        if ep is None or not all(
                key in ep for key in ("retries_total",
                                      "retry_on_failure",
                                      "depends_on",
                                      "maintenance_windows")):
            return None
        total = ep["retries_total"]
        if isinstance(total, bool) or not isinstance(total, int) \
                or total < 0:
            return None
        retry_on_failure = ep["retry_on_failure"]
        if not isinstance(retry_on_failure, bool):
            return None
        depends_on = ep["depends_on"]
        if depends_on is not None and (
                not isinstance(depends_on, str)
                or depends_on == name
                or depends_on not in self._snapshot):
            return None
        # The dependency chain must not cycle back — config
        # load rejects a cycle outright, since every endpoint
        # in it would wait on another forever. Only readable
        # links are followed; a malformed link further up the
        # chain fails that endpoint's own state, not this one.
        seen = {name}
        dep = depends_on
        while dep is not None:
            if dep in seen:
                return None
            seen.add(dep)
            nxt = self._snapshot[dep].get("depends_on")
            dep = nxt if isinstance(nxt, str) \
                and nxt in self._snapshot else None
        windows = ep["maintenance_windows"]
        if not isinstance(windows, list):
            return None
        copied = []
        for spec in windows:
            try:
                parse_maintenance_window(spec, name)
            except ValueError:
                return None
            days = spec.get("days")
            copied.append({
                "start": spec["start"], "end": spec["end"],
                "days": list(days) if isinstance(days, list)
                        else days})
        # The total sums the recorded history, so a
        # never-checked endpoint (no recorded round at all)
        # spent none, and the total can never be smaller than
        # the retries the most recent check alone spent, when
        # the snapshot reports that figure readably.
        if ep["status"] == "UNKNOWN" and total != 0:
            return None
        retries = ep.get("retries")
        if isinstance(retries, int) \
                and not isinstance(retries, bool) \
                and retries in (0, 1) and total < retries:
            return None
        return {
            "retries_total": total,
            "retry_on_failure": retry_on_failure,
            "depends_on": depends_on,
            "maintenance_windows": copied,
        }

    def retries_total(self, name):
        """The snapshot's reported retries total, or None.

        From the same reported state `check_policy_state`
        reads back, so a malformed or self-contradictory
        snapshot reports no total at all rather than an
        invented 0 — unknown is not a clean history, exactly
        as unknown retries on the most recent check is None.
        """
        state = self.check_policy_state(name)
        return None if state is None else state["retries_total"]

    def endpoint_type_state(self, name):
        """The snapshot's reported check kind, or None.

        Reads `type` back out of the snapshot — the same
        field the remote instance's `GET /api/status` judged
        its own row and its `healthcheck_type` gauge from, so
        a re-served row and gauge keep the kind the endpoint
        was scraped with (`tcp` for a bare connect check)
        instead of the "http" a bare endpoint with no config
        defaults to. The state carries the one field under
        its snapshot name.

        An older snapshot that does not carry `type` at all
        returns None — unknown, not "http" — and so does a
        malformed one (anything but "http", "tcp" or null: an
        unknown kind, a differently-cased one, a non-string):
        no state is invented, and the row and gauge fall back
        to the "http" default a bare endpoint reads as, like
        the retry setting falls back to on. An explicit null
        is a reported state, though: the generating instance
        reports null for a type the checker would reject as
        unknown, so the state carries it and the re-served
        row stays null and the gauge stays omitted, exactly
        as the scraped payload had them. Fields that cannot
        sit beside a kind (a method or status code beside
        `tcp`) are not judged here: the states that read
        those back already refuse them, so a re-served row
        drops them rather than the kind.
        """
        ep = self._snapshot.get(name)
        if ep is None or "type" not in ep:
            return None
        kind = ep["type"]
        if kind is not None and kind not in ("http", "tcp"):
            return None
        return {"type": kind}

    def cert_expiry(self, name):
        """The snapshot's reported certificate expiry, or None.

        From the same reported state `cert_expiry_alert_state`
        reads back, so a malformed or self-contradictory
        snapshot shows no expiry at all rather than days
        beside an alerted time that cannot be judged.
        """
        state = self.cert_expiry_alert_state(name)
        return None if state is None else state["cert_expires_at"]

    def last_error_state(self, name):
        """The snapshot's reported last-error state, or None.

        Reads `last_error` back out of the snapshot — the
        same field the remote instance's `GET /api/status`
        judged its own Last error column from, so a remote
        source's column renders like a local endpoint's (the
        error stays after a later success, so a recovered
        endpoint still shows why it last failed) instead of a
        bare "-" for want of per-check records, and a
        re-served row keeps the error it was scraped with.
        The state carries the one field under its snapshot
        name. The string is opaque — it is whatever the
        failing check recorded, carried verbatim (an empty
        string included: a check whose exception stringified
        empty records exactly that, and the column shows "-"
        for it either way).

        An older snapshot that does not carry `last_error`
        at all returns None — unknown, not "never failed" —
        and so does a malformed or self-contradictory one (a
        non-string error, an error beside a never-checked
        UNKNOWN status, or no error beside a DOWN status, a
        readable fail streak, or reported incidents — a
        failed check always records its error, so a failure
        the snapshot itself reports cannot sit beside no
        error at all): no state is invented, and the column
        stays "-". An explicit null is a reported state,
        though: the remote endpoint never failed, so the
        state carries it and the column shows "-" for that
        reason instead. A SKIPPED or MAINTENANCE endpoint may
        carry an older error — skips and maintenance rounds
        never failed, so they neither set nor clear it,
        exactly as a local history keeps it across them.
        """
        ep = self._snapshot.get(name)
        if ep is None or "last_error" not in ep:
            return None
        error = ep["last_error"]
        if error is not None and not isinstance(error, str):
            return None
        status = ep["status"]
        if status == "UNKNOWN" and error is not None:
            return None
        if error is None:
            # A failure the snapshot itself reports — a
            # confirmed outage, a readable run of consecutive
            # failures, or a reported incident — was a check
            # that ran and failed, and such a check always
            # records its error. Only readable figures are
            # judged; a malformed streak or incident list
            # fails its own state, not this one.
            streak = ep.get("consecutive_failures")
            incidents = ep.get("recent_incidents")
            if (status == "DOWN"
                    or (isinstance(streak, int)
                        and not isinstance(streak, bool)
                        and streak > 0)
                    or (isinstance(incidents, list)
                        and incidents)):
                return None
        return {"last_error": error}

    def last_error(self, name):
        """The snapshot's reported last error, or None.

        From the same reported state `last_error_state`
        reads back, so an older, malformed or
        self-contradictory snapshot shows no error at all
        rather than one its own status contradicts — unknown
        and never-failed both read as None here, exactly as
        a local history with no failed check does, and the
        column shows "-" for either.
        """
        state = self.last_error_state(name)
        return None if state is None else state["last_error"]

    def downtime_incident_state(self, name):
        """The snapshot's reported downtime/incident aggregates.

        Reads `downtime_24h_seconds`, `downtime_7d_seconds`,
        `downtime_30d_seconds`, `recent_incidents` and
        `duration_histogram` back out of the snapshot — the
        same fields the remote instance's `GET /api/status`
        judged its own Downtime column and recent-incidents
        list from, so a remote source's column and list render
        like a local endpoint's (`40m 0s`, the outages with
        their histogram) instead of "-" and "No incidents
        recorded." for want of per-check records, and a
        re-served row and the downtime gauges keep the
        aggregates they were scraped with. The state carries
        those five fields under their snapshot names, the
        incidents and buckets as copies.

        An older snapshot that does not carry the five fields
        at all returns None — unknown, not "no downtime, no
        incidents" — and so does a malformed or
        self-contradictory one (downtime outside its window
        or shrinking as the window grows, more incidents
        than the payload's cap of 5, an incident whose end /
        ongoing flag / duration disagree, incidents out of
        order or overlapping, a histogram that does not
        bucket the incidents beside it, downtime beside no
        incidents, an ongoing incident beside an UP status,
        incidents beside a never-checked UNKNOWN, or a DOWN
        status with no ongoing incident): no state is
        invented, and the column and
        list stay "-" / empty. The downtime windows sum
        every recorded incident, not just the recent five,
        so they may exceed the listed incidents' durations;
        and the figures are as reported at scrape time — an
        ongoing incident's duration and the downtime windows
        do not accrue past it, exactly as the uptime figures
        already behave, since a snapshot carries no
        per-check records to re-judge them from.
        """
        ep = self._snapshot.get(name)
        if ep is None or not all(
                key in ep for key in ("downtime_24h_seconds",
                                      "downtime_7d_seconds",
                                      "downtime_30d_seconds",
                                      "recent_incidents",
                                      "duration_histogram")):
            return None
        downtime = {}
        previous = 0.0
        for key, window in (("downtime_24h_seconds", 24 * 3600),
                            ("downtime_7d_seconds", 7 * 24 * 3600),
                            ("downtime_30d_seconds",
                             30 * 24 * 3600)):
            value = ep[key]
            if (isinstance(value, bool)
                    or not isinstance(value, (int, float))
                    or not math.isfinite(value)
                    or not previous <= value <= window):
                return None
            downtime[key] = float(value)
            previous = value
        reported = ep["recent_incidents"]
        if not isinstance(reported, list) or len(reported) > 5:
            return None
        incidents = []
        for incident in reported:
            if not isinstance(incident, dict) or not all(
                    key in incident for key in
                    ("start", "end", "checks", "ongoing",
                     "duration_s")):
                return None
            start = incident["start"]
            end = incident["end"]
            checks = incident["checks"]
            ongoing = incident["ongoing"]
            duration = incident["duration_s"]
            if (isinstance(start, bool)
                    or not isinstance(start, (int, float))
                    or not math.isfinite(start) or start <= 0
                    or isinstance(checks, bool)
                    or not isinstance(checks, int) or checks < 1
                    or not isinstance(ongoing, bool)
                    or isinstance(duration, bool)
                    or not isinstance(duration, (int, float))
                    or not math.isfinite(duration)
                    or duration < 0):
                return None
            if ongoing != (end is None):
                return None
            if end is not None and (
                    isinstance(end, bool)
                    or not isinstance(end, (int, float))
                    or not math.isfinite(end) or end < start
                    or abs(duration - (end - start)) > 0.051):
                return None
            incidents.append({
                "start": start, "end": end, "checks": checks,
                "ongoing": ongoing,
                "duration_s": float(duration)})
        # Newest first, non-overlapping, and only the newest
        # can still be running — the grouping that generated
        # the payload produces nothing else.
        for newer, older in zip(incidents, incidents[1:]):
            if older["ongoing"] or older["end"] > newer["start"]:
                return None
        status = ep["status"]
        ongoing = bool(incidents and incidents[0]["ongoing"])
        if status == "DOWN" and not ongoing:
            return None
        if status in ("UP", "UNKNOWN") and ongoing:
            return None
        if status == "UNKNOWN" and incidents:
            return None
        if not incidents and downtime["downtime_30d_seconds"]:
            return None
        histogram = ep["duration_histogram"]
        if not isinstance(histogram, list) or len(histogram) != len(
                self.DURATION_HISTOGRAM_BUCKETS):
            return None
        counts = [0] * len(self.DURATION_HISTOGRAM_BUCKETS)
        for incident in incidents:
            for i, (_label, low, high) in enumerate(
                    self.DURATION_HISTOGRAM_BUCKETS):
                if incident["duration_s"] >= low and (
                        high is None
                        or incident["duration_s"] < high):
                    counts[i] += 1
                    break
        buckets = []
        for bucket, (label, low, high), count in zip(
                histogram, self.DURATION_HISTOGRAM_BUCKETS,
                counts):
            if not isinstance(bucket, dict) or not all(
                    key in bucket for key in
                    ("label", "min_s", "max_s", "count")):
                return None
            if (bucket["label"] != label
                    or isinstance(bucket["min_s"], bool)
                    or bucket["min_s"] != low
                    or isinstance(bucket["max_s"], bool)
                    or bucket["max_s"] != high
                    or isinstance(bucket["count"], bool)
                    or bucket["count"] != count):
                return None
            buckets.append({"label": label, "min_s": low,
                            "max_s": high, "count": count})
        return {**downtime, "recent_incidents": incidents,
                "duration_histogram": buckets}

    def downtime_seconds_window(self, name, seconds, now=None):
        """The snapshot's reported downtime for a window.

        The 24h / 7d / 30d figures the snapshot carries, as
        reported at scrape time (`now` cannot re-judge them
        without per-check records, exactly as the uptime
        windows behave). Any other window, and an older or
        malformed snapshot, reports 0.0 — the fallback a
        remote source showed before the aggregates were read
        back, so the Downtime column stays "-".
        """
        state = self.downtime_incident_state(name)
        if state is None:
            return 0.0
        for window, key in ((24 * 3600, "downtime_24h_seconds"),
                            (7 * 24 * 3600,
                             "downtime_7d_seconds"),
                            (30 * 24 * 3600,
                             "downtime_30d_seconds")):
            if seconds == window:
                return state[key]
        return 0.0

    def recent_incidents(self, name, limit=5, now=None):
        """The snapshot's reported recent incidents, newest first.

        At most the five the payload carries, sliced to
        `limit` like a recorded history's; durations are as
        reported at scrape time, so an ongoing incident's
        does not accrue to `now`. An older or malformed
        snapshot reports none, rather than inventing one
        from the current status.
        """
        state = self.downtime_incident_state(name)
        if state is None:
            return []
        return [dict(incident) for incident in
                state["recent_incidents"][:limit]]

    def incident_duration_histogram(self, name, limit=None,
                                    now=None):
        """The snapshot's reported duration histogram.

        Bucketed from the reported incidents sliced to
        `limit`, so it can never disagree with the incidents
        `recent_incidents` lists at the same limit; at the
        payload's own limit of 5 (or no limit) that is the
        histogram the snapshot carried, which the state
        already checked against those incidents. An older or
        malformed snapshot gets all zeroes, like an endpoint
        with no incidents.
        """
        incidents = self.recent_incidents(name, limit=limit,
                                          now=now)
        counts = [0] * len(self.DURATION_HISTOGRAM_BUCKETS)
        for incident in incidents:
            for i, (_label, low, high) in enumerate(
                    self.DURATION_HISTOGRAM_BUCKETS):
                if incident["duration_s"] >= low and (
                        high is None
                        or incident["duration_s"] < high):
                    counts[i] += 1
                    break
        return [{"label": label, "min_s": low, "max_s": high,
                 "count": count}
                for (label, low, high), count in zip(
                    self.DURATION_HISTOGRAM_BUCKETS, counts)]

    def incidents_total(self, name):
        """The snapshot's reported incident count, or None.

        The payload caps its incident list at 5, so below the
        cap the list is the whole recorded history and its
        length is the total; at the cap the total is unknown
        — at least 5 — and None says so, rather than an
        invented 5, exactly as an unreported retries total
        is None. An older or malformed snapshot reports 0,
        the fallback a remote source showed before the
        aggregates were read back.
        """
        state = self.downtime_incident_state(name)
        if state is None:
            return 0
        total = len(state["recent_incidents"])
        return total if total < 5 else None


def _status_url(url):
    """The /api/status URL for a remote instance's base URL.

    A base URL gets "/api/status" appended; a URL that already
    points at /api/status is used as-is, so either form works.
    """
    base = url.rstrip("/")
    if base.endswith("/api/status"):
        return base
    return base + "/api/status"


def fetch_remote_status(url, timeout=DEFAULT_TIMEOUT):
    """Fetch a remote instance's /api/status as an ApiStatusHistory.

    `url` is the instance's base URL (or its /api/status URL
    directly). Returns None — after logging a warning — when the
    instance is unreachable, does not answer 200, returns bad
    JSON, or returns something that is not a status snapshot, so
    the caller can render that source empty instead of failing
    the whole page.
    """
    status_url = _status_url(url)
    try:
        with urllib.request.urlopen(status_url, timeout=timeout) as resp:
            if resp.status != 200:
                raise urllib.error.HTTPError(
                    status_url, resp.status, "non-200 response",
                    resp.headers, None)
            payload = json.load(resp)
    except (OSError, ValueError, urllib.error.HTTPError) as exc:
        log.warning("remote status source %s unreachable (%s); "
                    "rendering empty", url, exc)
        return None
    try:
        return ApiStatusHistory(payload)
    except ValueError as exc:
        log.warning("remote status source %s returned an invalid "
                    "snapshot (%s); rendering empty", url, exc)
        return None
