"""Status dashboard over stdlib http.server.

GET / renders a plain HTML table: each endpoint, its current status,
its expected vs actual HTTP status, uptime %, most recent latency,
a sparkline of recent latencies, and last check time — plus a
"Recent incidents" section listing each endpoint's recent outages,
from the same History.recent_incidents() the API and the static
status page use. `?endpoint=NAME` filters the table and the
incidents below it to one endpoint — an unknown name is a 400
with a JSON error, like the `/api/*` reports, and the status
page sources section still lists what the static page merges. GET /api/status returns the same data as JSON, for
scripts and other tools that want to consume the live status without
scraping the HTML. GET /api/sla returns the monthly SLA report as
JSON — the same payload as `--sla-report --sla-format json`, for
the current month unless `?month=YYYY-MM` names another, with
`?endpoint=NAME` to filter to one endpoint (its breaches list
then names only the row served). GET
/api/latency-p95 returns the windowed p95 latency report as JSON —
the same payload as `--latency-p95-report --latency-p95-format json`,
with `?endpoint=NAME` to filter to one endpoint and
`?window_hours=N` to look back N hours instead of the configured
default window (24 unless `latency_p95_window_hours` or
--latency-p95-default-window-hours says otherwise). GET
/api/latency-p99 is the p99 twin of that endpoint: the same payload
as `--latency-p99-report --latency-p99-format json`, with the same
`?endpoint=NAME` and `?window_hours=N` — the p99 is judged over the
same window as the p95, so the two endpoints can never disagree
about the window. GET
/api/uptime returns the rolling-window uptime summary as JSON:
per endpoint, uptime % and total downtime over the last 24 hours,
7 days, and 30 days, with the SLA target compared against the
30-day figure. GET /api/downtime returns the same downtime
figures on their own as JSON — the same payload
`--downtime-report` prints as text, per endpoint plus a total
across endpoints — with `?endpoint=NAME` to filter to one
endpoint. GET /api/cert-expiry returns the certificate-expiry
figures as JSON — the same payload `--cert-expiry-report`
prints as text, per endpoint plus the summary counts — with
`?endpoint=NAME` to filter to one endpoint; it reads the last
recorded check per endpoint, never probing live. GET
/api/incidents returns the recent incidents
— the same grouping as the dashboard, `GET /api/status`, and the
static status page — plus each endpoint's duration histogram over
those same incidents (the 7 log-spaced buckets from
`History.incident_duration_histogram()`, with the same limit, so
the histogram can never disagree with the incidents listed) — with
`?endpoint=NAME` to filter to one endpoint and `?limit=N` to cap
the incidents per endpoint (5 by default). GET /metrics returns the same data in Prometheus
text format, so a Prometheus server can scrape it. GET /healthz
answers 200 with a small JSON liveness payload — status, version,
when the monitor started, how long it has been up, and how many
endpoints it watches — while the monitor process is alive, whatever
the monitored endpoints' state, so a supervisor, a load balancer,
or a second monitor can probe the monitor itself. A check skipped
because its dependency is not UP renders as SKIPPED, with the
dependency named in the Depends on column; an endpoint inside a
maintenance window renders as MAINTENANCE, with its windows listed
in the Maintenance column. Anything else 404s.
"""

from __future__ import annotations

import csv
import html
import io
import json
import math
import re
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

from . import __version__

from .checker import (DEFAULT_CERT_EXPIRY_WARN_DAYS, cert_expiry_days,
                      cert_expiring_soon)
from .flap import DEFAULT_THRESHOLD
from .maintenance import summarize_windows
from .sla import parse_month, sla_report, sla_report_payload


def _resolve_p95_window(value):
    """The configured p95 lookback window in hours.

    `value` is a plain number of hours, or the shared
    {"hours": ...} dict the checker loop keeps in sync across
    SIGHUP reloads (see cli.run_forever) — the server reads it
    per request, so a config change applies without a restart.
    None means no configured window: the 24-hour default.
    """
    if isinstance(value, dict):
        return value.get("hours", 24)
    if value is None:
        return 24
    return value


def endpoint_p95_window_hours(ep, default_window_hours=24,
                              history=None):
    """The p95 lookback window for one endpoint, in hours.

    The endpoint's own `latency_p95_window_hours` when it sets
    one, else the window a snapshot-backed `history` read back
    (a remote source's endpoints carry no config, so its
    percentiles and alerts keep the window they were judged
    over instead of the local default), else the default
    window passed in (the configured default, 24 by default).
    A caller naming its own per-endpoint window wins over the
    reported one, exactly as explicit config beats a scraped
    snapshot elsewhere; an explicit per-call window is the
    caller's to apply over both, as the latency snapshots do.
    `default_window_hours` may be the shared {"hours": ...}
    dict the checker loop keeps in sync across SIGHUP reloads,
    so a changed default applies without a restart — the
    per-endpoint override rides on the reloaded endpoint
    dicts, so it picks up the same way. Every surface that
    judges an endpoint's p95 — the dashboard, GET /api/status,
    the snapshot, the metrics, the static status page, the
    live alerts — resolves its window through this one
    helper, so they can never disagree about which window an
    endpoint's p95 covers.
    """
    override = ep.get("latency_p95_window_hours")
    if override is not None:
        return override
    if history is not None:
        reported = history.latency_window_state(ep["name"])
        if reported is not None:
            return reported["latency_p95_window_hours"]
    return _resolve_p95_window(default_window_hours)


def latency_sparkline(history, name, width=100, height=24):
    """Inline SVG sparkline of recent latencies, or "-" with too little data.

    Uses the last 20 recorded latencies (oldest first), scaled so the
    lowest maps near the bottom and the highest near the top. A flat
    history renders as a flat line; a single point is not a line.
    Skipped and maintenance checks never ran, so they are left out
    of the line.
    """
    points = [c["latency_ms"] for c in history.recent(name, 20)
              if not c.get("skipped", False)
              and not c.get("maintenance", False)]
    if len(points) < 2:
        return "-"
    lo, hi = min(points), max(points)
    span = (hi - lo) or 1.0
    coords = []
    for i, value in enumerate(points):
        x = i * width / (len(points) - 1)
        y = height - 2 - (value - lo) / span * (height - 4)
        coords.append(f"{x:.1f},{y:.1f}")
    return (
        f'<svg width="{width}" height="{height}" viewBox="0 0 {width} {height}"'
        f' role="img" aria-label="latency history">'
        f'<polyline points="{" ".join(coords)}" fill="none"'
        f' stroke="#3366cc" stroke-width="1.5"/></svg>'
    )


def format_duration(seconds):
    """Human duration for an outage: "45s", "12m 34s", "2h 5m", "3d 4h".

    Seconds are rounded down; the two largest units are shown, so
    a long outage stays short. A negative or zero duration is "0s".
    """
    total = max(0, int(seconds))
    days, total = divmod(total, 86400)
    hours, total = divmod(total, 3600)
    minutes, secs = divmod(total, 60)
    if days:
        return f"{days}d {hours}h"
    if hours:
        return f"{hours}h {minutes}m"
    if minutes:
        return f"{minutes}m {secs}s"
    return f"{secs}s"


def endpoint_type(ep, history=None):
    """How the endpoint is checked: "http", "tcp", or None.

    The configured ``type``, defaulting to "http" exactly as
    ``check_endpoint`` dispatches an endpoint that sets none.
    Anything else — None, empty, or a type the checker would
    reject as unknown — reads as None, so neither the API nor a
    metrics label ever echoes an arbitrary config string. When
    the endpoint sets no type at all, the kind a
    snapshot-backed `history` read back counts instead, so a
    remote source's TCP endpoint re-serves as "tcp" (and a
    reported null stays null) rather than the "http" default;
    a caller naming its own type — even an unknown one — wins
    over the reported kind. Shared by ``GET /api/status`` and
    ``GET /metrics``, so the two can never disagree.
    """
    if "type" not in ep and history is not None:
        reported = history.endpoint_type_state(ep["name"])
        if reported is not None:
            return reported["type"]
    kind = ep.get("type", "http")
    return kind if kind in ("http", "tcp") else None


def endpoint_maintenance_window_count(ep, history=None):
    """How many maintenance windows the endpoint declares, or None.

    The length of the same ``maintenance_windows`` list
    ``GET /api/status`` reports (0 when none are declared, exactly
    as the API reports ``[]`` there). When the endpoint declares
    none, the windows a snapshot-backed `history` read back count
    instead, so a remote source's gauge carries the count it was
    scraped with. A value that is not a list — which config load
    rejects — reads as None, so neither a count nor any window
    detail is invented from a malformed config. Only the count is
    ever exposed by the gauge: never the days or times, which say
    when an endpoint is left unchecked.
    """
    windows = ep.get("maintenance_windows")
    if windows is not None and not isinstance(windows, list):
        return None
    if windows:
        return len(windows)
    if history is not None:
        reported = history.check_policy_state(ep["name"]) or {}
        if reported.get("maintenance_windows"):
            return len(reported["maintenance_windows"])
    return 0


def endpoint_has_own_webhook(ep):
    """Whether the endpoint pages its own webhook: 1, 0, or None.

    1 when the endpoint declares its own ``webhook`` URL — its
    alerts go to that channel instead of the global
    ``webhook_url`` (the same routing ``endpoint_webhooks``
    builds) — and 0 when it declares none, so its alerts fall
    back to the global URL when one is configured and to log
    lines only when none is. A value config load rejects (not
    a non-empty http(s) string — see
    ``validate_endpoint_webhooks``) reads as None, so a
    malformed config is never reported as paging anywhere.
    Only the presence is ever exposed: never the URL, host,
    path, or any token in it, which often carries a secret.
    """
    url = ep.get("webhook")
    if url is None:
        return 0
    if (isinstance(url, str) and url
            and url.startswith(("http://", "https://"))):
        return 1
    return None


def endpoint_has_body_assertion(ep):
    """Whether the endpoint asserts on its body: 1, 0, or None.

    1 when the endpoint declares a non-empty ``expect_body``
    substring or ``expect_body_regex`` pattern — either one
    makes a 200 that serves the wrong body count as DOWN, so
    both count here — and 0 when it declares neither (a
    status-only check; TCP endpoints read 0 too), or only an
    empty substring/pattern, which every body satisfies and
    so asserts nothing. A declaration config load rejects —
    a non-string value (explicit ``null`` included), a regex
    that does not compile, either key on a non-http endpoint,
    or either key beside a HEAD method, which carries no
    response body (see ``validate_body_assertions`` and
    ``validate_http_methods``) — reads as None, so a malformed
    config is never reported as body-checked. Only the
    presence is ever exposed: never the substring or the
    pattern, which can carry a token or other secret.
    """
    keys = [key for key in ("expect_body", "expect_body_regex")
            if key in ep]
    if not keys:
        return 0
    if endpoint_type(ep) != "http":
        return None
    method = ep.get("method")
    if isinstance(method, str) and method.upper() == "HEAD":
        return None
    values = [ep[key] for key in keys]
    if any(not isinstance(value, str) for value in values):
        return None
    pattern = ep.get("expect_body_regex")
    if pattern is not None:
        try:
            re.compile(pattern)
        except re.error:
            return None
    return 1 if any(values) else 0


def endpoint_method_text(ep, history=None):
    """The HTTP method the endpoint is checked with, or "-".

    The configured method (HEAD, POST, ...) when the endpoint sets
    one; "-" when it uses the default GET — TCP endpoints show "-"
    too, since they have no method at all. When the endpoint sets
    none, the method a snapshot-backed `history` read back counts
    instead (a remote source's endpoints carry no config, so its
    column shows the method its snapshot was checked with).
    Shared by the dashboard and the static status page, so the
    two can never disagree.
    """
    method = ep.get("method")
    if method is None and history is not None:
        reported = history.http_request_state(ep["name"]) or {}
        method = reported.get("method")
    return method or "-"


def endpoint_headers_text(ep, history=None):
    """The names of the extra request headers the check sends, or "-".

    Sorted and comma-separated ("Authorization, X-Api-Key"); "-" when
    the endpoint sends none. Only the names are ever shown — a header
    value is often a secret, so it never leaves the config file.
    When the endpoint sets none, the header names a
    snapshot-backed `history` read back count instead, so a
    remote source's column renders like a local endpoint's.
    Shared by the dashboard and the static status page.
    """
    headers = ep.get("headers")
    if not headers and history is not None:
        reported = history.http_request_state(ep["name"]) or {}
        headers = reported.get("headers")
    return ", ".join(sorted(headers)) if headers else "-"


def endpoint_http_status_text(ep, cur, history=None):
    """Expected vs actual HTTP status for an endpoint, or "-".

    "expected 204, got 200" when the endpoint asserts on a code, the
    bare actual code when it does not, "-" when no status was ever
    returned — TCP endpoints, never-checked, skipped, maintenance.
    `cur` is the endpoint's most recent recorded check, or None.
    When the endpoint asserts on no code of its own, the expected
    code a snapshot-backed `history` read back counts instead,
    and when `cur` carries no actual code, the one it read back
    counts too, so a remote source shows "expected 204, got 204"
    instead of a bare "-".
    Shared by the dashboard and the static status page.
    """
    expected = ep.get("expect_status")
    if expected is None and history is not None:
        reported = history.http_request_state(ep["name"]) or {}
        expected = reported.get("expect_status")
    actual = cur.get("status_code") if cur is not None else None
    if actual is None and history is not None:
        reported = history.check_state(ep["name"]) or {}
        actual = reported.get("status_code")
    if expected is None and actual is None:
        return "-"
    if expected is None:
        return str(actual)
    return (f"expected {expected}, got "
            f"{actual if actual is not None else '-'}")


def endpoint_cert_expiry_text(history, name, ep, now=None,
                              cert_alert=None):
    """When the endpoint's TLS certificate expires, or "-".

    Whole days left ("89d", "12d (soon)" inside the endpoint's
    `cert_expiry_warn_days` window, "expired" once it has lapsed),
    "-" when no certificate was ever seen — plain http / tcp,
    never-checked, or a check that could not read the peer
    certificate. `cert_alert` is the alert record for the
    endpoint's current certificate, when the caller has one: when
    it fired for this certificate, the time is appended
    ("5d (soon) alerted 06:12"); a record for a different
    (renewed) certificate does not count. The static status page
    passes none for a local source — a snapshot carries no alert
    records — so it shows just the days, like the dashboard
    shows once the endpoint has recovered; a remote source's
    snapshot reports the expiry, warning window and alerted
    time itself, and those read back through
    `history.cert_expiry_alert_state`, so its cell appends the
    time too. An endpoint naming its own warning window wins
    over the reported one — explicit config beats a scraped
    snapshot — but the reported alerted time still counts: the
    record is per certificate, not per window, exactly as a
    local record survives a narrowed window. Shared by the
    dashboard and the static status page, so the two can never
    disagree.
    """
    expires_at = history.cert_expiry(name)
    if expires_at is None:
        return "-"
    reported = history.cert_expiry_alert_state(name) or {}
    warn_days = ep.get("cert_expiry_warn_days")
    if warn_days is None:
        warn_days = reported.get("warn_days")
    if warn_days is None:
        warn_days = DEFAULT_CERT_EXPIRY_WARN_DAYS
    days = cert_expiry_days(expires_at, now=now)
    if days < 0:
        text = "expired"
    elif cert_expiring_soon(expires_at, warn_days, now=now):
        text = f"{days}d (soon)"
    else:
        text = f"{days}d"
    alerted = None
    if cert_alert is not None \
            and cert_alert.get("cert_expires_at") == expires_at:
        alerted = cert_alert.get("alerted_at")
    if alerted is None \
            and reported.get("cert_expires_at") == expires_at:
        # A remote source's snapshot reports when its
        # cert-expiry alert fired; the state read it back.
        alerted = reported.get("alerted_at")
    if alerted is not None:
        text += (" alerted " + time.strftime(
            "%H:%M", time.localtime(alerted)))
    return text


def latency_percentiles_text(history, name, now=None, window_hours=24):
    """Latency p50 / p95 / p99 for an endpoint, or "-".

    Nearest-rank percentiles over the last `window_hours` hours of
    recorded latencies (24 by default — the configured default
    window, so the column agrees with the p95-alert surfaces),
    from the same `History.latency_summary()` behind the
    percentiles the JSON API reports and the alert columns read
    — "12.0 / 45.0 / 90.0 ms (3 checks)", the count being how
    many latency readings the figures are based on, through the
    same `_checks_note` the alert columns and text reports use,
    so a browser reader can weight a percentile from three
    checks against one from three thousand even when the
    endpoint has no p95/p99 threshold — or "-" when the endpoint
    has no recorded latencies in the window (never checked, or
    only skips / maintenance). A remote snapshot carries the
    percentiles and, from a new enough instance, the count of the
    readings behind them (`latency_percentiles_checks` beside
    `latency_percentiles` in its /api/status payload; its
    `latency_summary` is still None, as a snapshot carries no sum),
    so its figures end in the same note; an older snapshot carries
    no count, and its figures stay bare rather than inventing one.
    Shared by the dashboard and the static status page, so the two
    can never disagree.
    """
    summary = history.latency_summary(
        name, seconds=window_hours * 3600, now=now)
    if summary is not None:
        return (f"{summary['p50']:.1f} / {summary['p95']:.1f} / "
                f"{summary['p99']:.1f} ms"
                + _checks_note({"checks": summary["count"]}))
    pct = history.latency_percentiles(name, seconds=window_hours * 3600,
                                      now=now)
    if pct is None:
        return "-"
    text = (f"{pct['p50']:.1f} / {pct['p95']:.1f} / "
            f"{pct['p99']:.1f} ms")
    checks = history.latency_percentiles_checks(
        name, seconds=window_hours * 3600, now=now)
    if checks is not None:
        text += _checks_note({"checks": checks})
    return text


def _reported_latency_alert_state(state, percentile, threshold):
    """A snapshot's reported alert state, judged for this caller.

    `state` is what a snapshot-backed history read back from a
    remote instance's `GET /api/status` (None for a recorded
    history, an older snapshot without the alert fields, or a
    malformed one — the caller then judges live, or shows no
    data). A caller that names no threshold of its own gets
    the reported state as-is: the remote endpoint's threshold,
    figure, sample size, alert and alerted time, so its column
    renders like a local endpoint's. A caller that does name a
    threshold wins over the reported one — explicit config
    beats a scraped snapshot — so the reported figure and
    sample size are re-judged against it instead of trusting
    an alert that was judged against a different threshold;
    the reported alerted time is dropped then, since that
    breach fired against the other threshold, not this one.
    """
    if state is None:
        return None
    if threshold is None or threshold == state["threshold_ms"]:
        return state
    value = state[f"{percentile}_ms"]
    return {
        "alert": value is not None and value > threshold,
        f"{percentile}_ms": value,
        "checks": state["checks"],
        "threshold_ms": threshold,
        "alerted_at": None,
    }


def endpoint_latency_p95_alert(history, ep, now=None, window_hours=24):
    """The endpoint's p95 latency-alert state, or no alert.

    Returns {"alert", "p95_ms", "checks", "threshold_ms",
    "alerted_at"}: the
    windowed p95 over the last `window_hours` hours (24 by
    default, from the same `History.latency_summary` behind
    the percentiles the API reports and the dashboard's
    percentiles column reads), "checks" — how many latency
    readings that p95 is based on (0 when none were recorded
    in the window, so a p95 from three checks can be told
    from one from three thousand) — the endpoint's
    `latency_p95_threshold_ms`, and whether the p95 exceeds the
    threshold. No threshold means no alert, ever; a threshold
    with no recorded latencies in the window means no alert
    either — no data is not a slowdown. The alert is advisory:
    it never changes the endpoint's status, like a cert-expiry
    warning or an SLA breach. Shared by the API and the
    dashboard, so the two can never disagree. A snapshot-backed
    history (a remote status-page source) has no summary to
    judge from, so its reported state is read back instead —
    threshold, alert and sample size as the remote instance
    judged them, over its own window; an older snapshot
    without the alert fields falls through to the no-data
    state, and its column stays "-".
    """
    threshold = ep.get("latency_p95_threshold_ms")
    summary = history.latency_summary(
        ep["name"], seconds=window_hours * 3600, now=now)
    if summary is None:
        reported = _reported_latency_alert_state(
            history.latency_p95_alert_state(ep["name"]), "p95",
            threshold)
        if reported is not None:
            return reported
    p95 = summary["p95"] if summary is not None else None
    return {
        "alert": (threshold is not None and p95 is not None
                  and p95 > threshold),
        "p95_ms": p95,
        "checks": summary["count"] if summary is not None else 0,
        "threshold_ms": threshold,
        # A locally judged state carries no fired time of its
        # own; the alerter's records supply it where shown. A
        # reported (remote) state carries the snapshot's.
        "alerted_at": None,
    }


def endpoint_latency_p95_alert_text(history, ep, now=None,
                                    latency_p95_alerts=None,
                                    window_hours=24,
                                    sample_size=False):
    """The endpoint's p95 latency alert, or "-".

    "ALERT 812.3 > 500 ms" when the windowed p95 over the last
    `window_hours` hours (24 by default) exceeds the endpoint's
    `latency_p95_threshold_ms`;
    "p95 210.0 / 500 ms" when it has a threshold and the p95 is
    inside it; "500 ms (no data)" when it has a threshold but no
    recorded latencies in the window yet; "-" when it has no
    threshold. From the same `endpoint_latency_p95_alert` the API
    reads, so the dashboard and the API can never disagree. When
    `latency_p95_alerts` carries a record for this endpoint and
    the alert is currently firing, the time its breach alert
    fired is appended ("ALERT 812.3 > 500 ms alerted 12:30"); a
    static snapshot carries no alert records, so it shows just
    the alert. With `sample_size` (the dashboard and static-page
    columns), the count of latency readings behind the figure is
    appended last ("ALERT 812.3 > 500 ms alerted 12:30 (3
    checks)", "500 ms (no data) (0 checks)") — the state's own
    `checks`, through the same `_checks_note` the text reports
    use, so a browser reader can weight the figure like a
    terminal one; "-" stays bare, as no figure is shown. The
    snapshot rows leave it off: their `checks` field and the
    text report's own note already carry the count, so adding
    it here would print it twice.
    """
    state = endpoint_latency_p95_alert(history, ep, now=now,
                                       window_hours=window_hours)
    threshold = state["threshold_ms"]
    if threshold is None:
        return "-"
    p95 = state["p95_ms"]
    if p95 is None:
        text = f"{threshold:g} ms (no data)"
    elif state["alert"]:
        text = f"ALERT {p95:.1f} > {threshold:g} ms"
        alert = (latency_p95_alerts or {}).get(ep["name"]) or {}
        alerted = alert.get("alerted_at")
        if alerted is None:
            # A remote source's snapshot reports when its breach
            # alert fired; the state read it back.
            alerted = state.get("alerted_at")
        if alerted is not None:
            text += (" alerted " + time.strftime(
                "%H:%M", time.localtime(alerted)))
    else:
        text = f"p95 {p95:.1f} / {threshold:g} ms"
    if sample_size:
        text += _checks_note(state)
    return text


def endpoint_latency_p99_alert(history, ep, now=None, window_hours=24):
    """The endpoint's p99 latency-alert state, or no alert.

    Returns {"alert", "p99_ms", "checks", "threshold_ms",
    "alerted_at"}: the
    windowed p99 over the last `window_hours` hours (24 by
    default, from the same `History.latency_summary` behind
    the percentiles the API reports and the dashboard's
    percentiles column reads), "checks" — how many latency
    readings that p99 is based on (0 when none were recorded
    in the window, so a p99 from three checks can be told
    from one from three thousand) — the endpoint's
    `latency_p99_threshold_ms`, and whether the p99 exceeds the
    threshold. No threshold means no alert, ever; a threshold
    with no recorded latencies in the window means no alert
    either — no data is not a slowdown. The alert is advisory:
    it never changes the endpoint's status, like a cert-expiry
    warning, an SLA breach, or the p95 alert. Shared by the API
    and the dashboard, so the two can never disagree — and the
    p99 is judged over the same window as the p95, so the two
    alert columns can never disagree about the window either.
    A snapshot-backed history reads its reported p99 state
    back instead, exactly as the p95 does.
    """
    threshold = ep.get("latency_p99_threshold_ms")
    summary = history.latency_summary(
        ep["name"], seconds=window_hours * 3600, now=now)
    if summary is None:
        reported = _reported_latency_alert_state(
            history.latency_p99_alert_state(ep["name"]), "p99",
            threshold)
        if reported is not None:
            return reported
    p99 = summary["p99"] if summary is not None else None
    return {
        "alert": (threshold is not None and p99 is not None
                  and p99 > threshold),
        "p99_ms": p99,
        "checks": summary["count"] if summary is not None else 0,
        "threshold_ms": threshold,
        # A locally judged state carries no fired time of its
        # own; the alerter's records supply it where shown. A
        # reported (remote) state carries the snapshot's.
        "alerted_at": None,
    }


def endpoint_latency_p99_alert_text(history, ep, now=None,
                                    latency_p99_alerts=None,
                                    window_hours=24,
                                    sample_size=False):
    """The endpoint's p99 latency alert, or "-".

    "ALERT 2012.3 > 1500 ms" when the windowed p99 over the last
    `window_hours` hours (24 by default) exceeds the endpoint's
    `latency_p99_threshold_ms`;
    "p99 210.0 / 1500 ms" when it has a threshold and the p99 is
    inside it; "1500 ms (no data)" when it has a threshold but no
    recorded latencies in the window yet; "-" when it has no
    threshold. From the same `endpoint_latency_p99_alert` the API
    reads, so the dashboard and the API can never disagree. When
    `latency_p99_alerts` carries a record for this endpoint and
    the alert is currently firing, the time its breach alert
    fired is appended ("ALERT 2012.3 > 1500 ms alerted 12:30"); a
    static snapshot carries no alert records, so it shows just
    the alert. With `sample_size` (the dashboard and static-page
    columns), the count of latency readings behind the figure is
    appended last, exactly as the p95 column does — the state's
    own `checks`, through the same `_checks_note` the text
    reports use; "-" stays bare, and the snapshot rows leave it
    off so the count is never printed twice.
    """
    state = endpoint_latency_p99_alert(history, ep, now=now,
                                       window_hours=window_hours)
    threshold = state["threshold_ms"]
    if threshold is None:
        return "-"
    p99 = state["p99_ms"]
    if p99 is None:
        text = f"{threshold:g} ms (no data)"
    elif state["alert"]:
        text = f"ALERT {p99:.1f} > {threshold:g} ms"
        alert = (latency_p99_alerts or {}).get(ep["name"]) or {}
        alerted = alert.get("alerted_at")
        if alerted is None:
            # A remote source's snapshot reports when its breach
            # alert fired; the state read it back.
            alerted = state.get("alerted_at")
        if alerted is not None:
            text += (" alerted " + time.strftime(
                "%H:%M", time.localtime(alerted)))
    else:
        text = f"p99 {p99:.1f} / {threshold:g} ms"
    if sample_size:
        text += _checks_note(state)
    return text


def endpoint_latency_budget_text(ep, history=None):
    """The endpoint's latency budget, or "-".

    "500 ms" from `max_latency_ms`, "-" when the endpoint has no
    budget. When the endpoint sets none, the budget a
    snapshot-backed `history` read back counts instead, so a
    remote source's column renders like a local endpoint's.
    Shared by the dashboard and the static status page, so
    the two can never disagree.
    """
    budget = ep.get("max_latency_ms")
    if budget is None and history is not None:
        reported = history.check_state(ep["name"]) or {}
        budget = reported.get("max_latency_ms")
    return f"{budget:g} ms" if budget is not None else "-"


def endpoint_check_interval_text(ep, history=None):
    """The endpoint's own check interval, or "-".

    "60 s" from `check_interval_s`, "-" when the endpoint uses the
    global interval. When the endpoint sets none, the interval a
    snapshot-backed `history` read back counts instead, so a
    remote source's column renders like a local endpoint's.
    Shared by the dashboard and the static status
    page, so the two can never disagree.
    """
    interval = ep.get("check_interval_s")
    if interval is None and history is not None:
        reported = history.check_state(ep["name"]) or {}
        interval = reported.get("check_interval_s")
    return f"{interval:g} s" if interval is not None else "-"


def endpoint_retries_text(cur, ep=None, history=None):
    """Retries spent on the endpoint's most recent check, or "-".

    "1" when a first-attempt failure recovered on the retry, "0"
    when the first attempt decided it, "-" when the endpoint was
    never checked. `cur` is the endpoint's most recent recorded
    check, or None; a snapshot-backed history's synthesised
    entry carries the retries its snapshot reported, and when
    `cur` carries none the reported figure counts instead (with
    `ep` naming the endpoint). Unknown stays "-", never an
    invented 0. Shared by the dashboard and the static status
    page, so the two can never disagree.
    """
    retries = cur.get("retries", 0) if cur is not None else None
    if retries is None and ep is not None and history is not None:
        reported = history.check_state(ep["name"]) or {}
        retries = reported.get("retries")
    return "-" if retries is None else str(retries)


def endpoint_last_error_text(history, name):
    """The endpoint's most recent failure, or "-".

    The error string of the most recent failed check that actually
    ran — skipped and maintenance rounds never failed, so they do
    not count, and it stays after a later success, so a recovered
    endpoint still shows why it last failed. "-" when the endpoint
    never failed (or was never checked). Shared by the dashboard
    and the static status page, so the two can never disagree.
    """
    return history.last_error(name) or "-"


def endpoint_alert_at_text(history, ep):
    """The endpoint's Alert at threshold, as text.

    The endpoint's own `alert_threshold` when set, else the
    threshold a snapshot-backed history read back (a remote
    source's endpoints carry no config, so its column shows the
    threshold its snapshot was judged against), else the flap
    threshold (3 by default). Shared by the dashboard and the
    static status page, so the two can never disagree.
    """
    threshold = ep.get("alert_threshold")
    if threshold is None:
        reported = history.down_alert_state(ep["name"]) or {}
        threshold = reported.get("alert_threshold")
    if threshold is None:
        threshold = DEFAULT_THRESHOLD
    return str(threshold)


def endpoint_cooldown_text(history, ep, status, now=None,
                           alert_records=None):
    """The endpoint's Cooldown column text.

    The endpoint's `alert_cooldown_s` ("300 s", "-" when it
    never re-pages) — its own when set, else the cooldown a
    snapshot-backed history read back, so a remote source's
    column renders like a local endpoint's. While the endpoint
    is DOWN and a page is behind it, the time until it pages
    again is appended ("300 s (re-alert in 4m 12s)", "300 s
    (re-alert due)" once the cooldown has elapsed): the paged
    time comes from `alert_records` (the live down-alert
    records) when given, else from the reported state a
    snapshot read back, so a remote source shows the countdown
    too. A recovery clears the record, so a recovered endpoint
    shows just the configured cooldown. Shared by the dashboard
    and the static status page, so the two can never disagree.
    """
    reported = history.down_alert_state(ep["name"]) or {}
    cooldown = ep.get("alert_cooldown_s")
    if cooldown is None:
        cooldown = reported.get("alert_cooldown_s")
    if cooldown is None:
        return "-"
    text = f"{cooldown:g} s"
    record = (alert_records or {}).get(ep["name"]) or {}
    last_alerted_at = record.get("alerted_at")
    if last_alerted_at is None:
        # The alerter's record wins; a snapshot-backed history
        # falls back to the paged time it read back.
        last_alerted_at = reported.get("last_alerted_at")
    if status == "DOWN" and last_alerted_at is not None:
        ref = time.time() if now is None else now
        remaining = cooldown - (ref - last_alerted_at)
        if remaining > 0:
            text += f" (re-alert in {format_duration(remaining)})"
        else:
            text += " (re-alert due)"
    return text


def endpoint_sla_breach_text(history, endpoints, name, now=None,
                             sla_alerts=None):
    """The endpoint's SLA breach this month, or "-".

    "BREACH -X.Xpp" when the endpoint is below its `sla_target`
    in the current calendar month — the same `sla_report` the
    `--sla-report` text report and `GET /api/sla` build on, so
    the page and the report can never disagree — "-" otherwise:
    no target, no data in the month, or meeting the target. When
    `sla_alerts` carries a record for this endpoint for this
    month, the time its breach alert fired is appended
    ("BREACH -9.9pp alerted 12:30"); a static snapshot carries
    no alert records, so it shows just the breach. `now` pins
    the month (epoch seconds, defaulting to the current time).
    A remote source's snapshot reports its target, breach,
    shortfall and alerted time itself, and those read back
    through `history.sla_breach_alert_state`, so its cell
    renders like a local endpoint's even though its endpoints
    carry no config and its history no per-check records — for
    the snapshot's own month only, and a caller naming a
    different target wins over the reported one (explicit
    config beats a scraped snapshot; with no monthly records
    to re-judge, the cell stays "-" then). A locally judged
    verdict likewise wins over a reported one. Shared by the
    dashboard and the static status page, so the two can never
    disagree.
    """
    ref = time.time() if now is None else now
    current = time.localtime(ref)
    month = f"{current.tm_year:04d}-{current.tm_mon:02d}"
    row = next((r for r in sla_report(history, endpoints,
                                      current.tm_year, current.tm_mon)
                if r["name"] == name), {})
    ep = next((e for e in endpoints if e["name"] == name), {})
    reported = history.sla_breach_alert_state(name)
    if reported is not None and (
            reported.get("month") not in (None, month)
            or (ep.get("sla_target") is not None
                and ep.get("sla_target") != reported["target"])):
        reported = None
    if row.get("met") is False:
        shortfall = row["shortfall_pct"]
    elif row.get("met") is None and reported is not None \
            and reported["breach"]:
        shortfall = reported["shortfall_pct"]
    else:
        return "-"
    text = f"BREACH -{shortfall:.1f}pp"
    alert = (sla_alerts or {}).get(name) or {}
    alerted = (alert.get("alerted_at")
               if alert.get("month") == month else None)
    if alerted is None and reported is not None:
        # A remote source's snapshot reports when its breach
        # alert fired; the state read it back.
        alerted = reported.get("alerted_at")
    if alerted is not None:
        text += (" alerted " + time.strftime(
            "%H:%M", time.localtime(alerted)))
    return text


def endpoint_downtime_text(history, name, now=None):
    """The endpoint's total downtime in the last 30 days, or "-".

    The outage time inside the last 30 days, from the same
    `History.downtime_seconds_window` the API reports as
    `downtime_30d_seconds` — an outage that started before the
    window only counts the part inside it, and an ongoing outage
    accrues to `now` — formatted with `format_duration` ("1h 23m",
    "45s"); "-" when the endpoint recorded no downtime in the
    window (never down, or never checked). A remote source's
    cell renders from the downtime its snapshot reports, like a
    local endpoint's ("-" for an older snapshot that carries no
    downtime / incident aggregates, or a malformed one); a file
    source shows its recorded downtime, like a local one.
    Lives in server.py with the other `endpoint_*_text`
    helpers the dashboard reads, so the static status page and
    the API can never disagree about the figure.
    """
    seconds = history.downtime_seconds_window(name, 30 * 24 * 3600,
                                              now=now)
    return format_duration(seconds) if seconds > 0 else "-"


def endpoint_depends_on_text(ep, history=None):
    """The endpoint this one depends on, or "-".

    The name from `depends_on` — the endpoint that must be UP for
    this one to be checked at all — "-" when it has no dependency.
    When the endpoint names none, the dependency a snapshot-backed
    `history` read back counts instead, so a remote source's
    column renders like a local endpoint's. Shared by the
    dashboard and the static status page, so the two can never
    disagree.
    """
    depends_on = ep.get("depends_on")
    if not depends_on and history is not None:
        reported = history.check_policy_state(ep["name"]) or {}
        depends_on = reported.get("depends_on")
    return depends_on or "-"


def endpoint_maintenance_text(ep, history=None):
    """The endpoint's maintenance windows, or "-".

    The same `summarize_windows` the dashboard reads — "Sat
    02:00–04:00", several windows joined with "; " — "-" when the
    endpoint declares none. When the endpoint declares none, the
    windows a snapshot-backed `history` read back count instead,
    so a remote source's column renders like a local endpoint's.
    Shared by the dashboard and the static status page, so the
    two can never disagree.
    """
    windows = ep.get("maintenance_windows")
    if not windows and history is not None:
        reported = history.check_policy_state(ep["name"]) or {}
        windows = reported.get("maintenance_windows")
    return summarize_windows(windows)


def status_snapshot(history, endpoints, now=None,
                    status_page_sources=None, sla_alerts=None,
                    cert_alerts=None, alert_records=None,
                    latency_p95_alerts=None,
                    latency_p99_alerts=None,
                    latency_p95_window_hours=24):
    """Machine-readable status for every endpoint: the same data the
    dashboard renders, as plain JSON-friendly values.

    `now` pins the windows (uptime 24h/7d/30d, downtime 24h/7d/30d,
    and latency percentiles); it defaults to the current time. Returns
    {"generated_at": <epoch seconds>, "endpoints": [...]} where
    each endpoint dict has "name", "status" (UP / DOWN / SKIPPED /
    MAINTENANCE / UNKNOWN — same rules as the dashboard, including
    unconfirmed failures below the flap threshold still showing UP),
    "depends_on" (name or None), "maintenance_windows" (list of
    {"start", "end", "days"} dicts, or []; a snapshot-backed
    history falls back to the dependency / windows / retries
    total / effective retry setting it read back where the caller
    names none of its own, so a re-served row keeps the policy it
    was scraped with), "expect_status" (the
    exact HTTP status the endpoint must return, or None when it
    accepts any 2xx/3xx), "status_code" (the most recent actual
    HTTP status, or None when the endpoint never returned one),
    "uptime_pct",
    "uptime_24h_pct", "uptime_7d_pct", "uptime_30d_pct" (None when
    there is no data in that window — no data is not downtime),
    "downtime_24h_seconds", "downtime_7d_seconds",
    "downtime_30d_seconds" (total outage time in seconds inside
    each window, from the same incident grouping the incident
    lists use — an outage that started before the window only
    counts the part inside it, and an ongoing outage accrues to
    `now`; a snapshot-backed history answers the three windows
    from the aggregates it read back, as reported at scrape
    time, so a re-served row keeps the downtime it was scraped
    with), "latency_ms" (most recent
    recorded latency, or None), "max_latency_ms" (the latency budget
    in ms the endpoint must answer within, or None when it has none
    — a check slower than the budget is DOWN, like any other failed
    check), "latency_percentiles" ({"p50", "p95", "p99"} in ms over
    the endpoint's window — its own `latency_p95_window_hours`
    when it sets one, else the configured default
    (`latency_p95_window_hours`, 24 hours by default — the same
    window the dashboard's percentiles column, the p95-alert
    surfaces, and `GET /metrics` read), or
    None when there are no recorded latencies in that window),
    "latency_percentiles_checks" (how many latency readings those
    percentiles are based on, over the same window — the summary's
    own `count`, the same figure the dashboard's percentiles
    column ends in; 0 when none ran in the window, so a script —
    or a remote status-page source scraping this payload — can
    weight a percentile from three checks against one from three
    thousand),
    "latency_p95_threshold_ms" (the p95 threshold
    in ms the endpoint's windowed p95 must stay within — measured
    over the endpoint's window (24 by default — see
    `latency_p95_window_hours` below) — or None
    when it has none) and "latency_p95_alert" (True when that p95
    exceeds the threshold — advisory only, the endpoint stays UP;
    False when it has no threshold, no recorded latencies, or the
    p95 is inside the threshold), "latency_p95_checks" (how many
    latency readings that p95 is based on, over the same window —
    the alert state's own `checks`, the same count the dashboard's
    p95 alert column ends in and the
    `healthcheck_latency_p95_checks` gauge carries; 0 when none
    ran in the window, threshold or not, so a script can weight
    the alert boolean by sample size), "latency_p95_window_hours"
    (the window the endpoint's p95 is measured over — its own
    override when it sets one, else the window a snapshot-backed
    history read back, else the configured default, so a
    re-served row keeps the window it was scraped with), and
    "latency_p95_alerted_at"
    (the epoch second the p95 breach alert fired for the current
    crossing, or None when it has not fired — a record only
    counts while the alert is still firing, since a p95 that
    falls back below its threshold re-arms and drops the
    record), "latency_p99_threshold_ms" (the p99 threshold in ms
    the endpoint's windowed p99 must stay within — measured over
    the same window as the p95, see `latency_p95_window_hours`
    above — or None when it has none), "latency_p99_alert"
    (True when that p99 exceeds the threshold — advisory only,
    the endpoint stays UP; False when it has no threshold, no
    recorded latencies, or the p99 is inside the threshold),
    "latency_p99_checks" (how many latency readings that p99 is
    based on, over the same window — the alert state's own
    `checks`, the same count the dashboard's p99 alert column
    ends in and the `healthcheck_latency_p99_checks` gauge
    carries; 0 when none ran in the window, threshold or not),
    and "latency_p99_alerted_at" (the epoch second the p99 breach
    alert fired for the current crossing, or None when it has
    not fired — same re-arm rule as the p95), "last_error" (the error string of the most
    recent failed check that actually ran — skipped and maintenance
    rounds do not count — or None when the endpoint never failed;
    it stays after a later success, so it answers "why did it last
    fail"), "type" (how the endpoint is checked — "http" or
    "tcp", defaulting to "http" when unset, exactly as the
    checker dispatches it; None for a type the checker would
    reject as unknown; a snapshot-backed history falls back
    to the kind it read back where the caller names none of
    its own, so a re-served row keeps the kind it was
    scraped with — a reported null included), "method" (the
    HTTP method the endpoint is checked with, or None when it
    uses the default GET — None for tcp
    endpoints too), "headers" (the names of the extra request
    headers the endpoint sends with its checks, sorted, or None
    when it sends none — the values are never exposed, since a
    header value is often a secret like an Authorization token;
    a snapshot-backed history falls back to the method / header
    names / expected status it read back where the caller names
    none of its own, so a re-served row keeps the request config
    it was scraped with),
    "check_interval_s" (the endpoint's own check
    interval in seconds, or None when it uses the global
    `interval_seconds`; a snapshot-backed history falls back to
    the interval / latency budget / retries / actual status code
    it read back where the caller names none of its own, so a
    re-served row keeps the check settings and last result it
    was scraped with),
    "retries" (retries spent on the most recent recorded check — 0
    when the first attempt decided it, 1 when a first-attempt
    failure recovered on the retry — or None when never checked
    or, for a snapshot-backed history, unreported)
    and "retries_total" (retries spent across the recorded history,
    so a flapping endpoint's blips stay visible; None for a
    snapshot-backed history whose snapshot does not report a total
    readably — unknown, never an invented 0),
    "retry_on_failure" (whether a failed check is retried once
    before it counts — the endpoint's effective setting, resolved
    from its own `retry_on_failure` over the config's global one
    over the default True, with --no-retry-on-failure winning;
    True when unresolved, the default), and "last_checked_at"
    (epoch seconds, or None when never checked). "sla_target" is the
    endpoint's configured SLA target, or None; "sla_breach" is True
    when the endpoint is below its target in the current calendar
    month, False when it meets it or has no target, and
    "sla_shortfall_pct" is how far short it fell (None when it did
    not breach) — the same computation as `--sla-report`, so the
    live status and the report can never disagree. "down_since" is
    the epoch second the current outage started (the first failed
    check in the current run of failures, unconfirmed ones
    included), or None when the endpoint is not currently down.
    "consecutive_failures" is how many failed checks in a row the
    endpoint has right now (0 when it is up or was never checked)
    — the same run `down_since` starts, so the count and the outage
    clock can never disagree; "alert_threshold" is the endpoint's
    own `alert_threshold` when set, else the flap threshold in
    effect (3 by default) — an operator reads the streak against
    it to see how close a still-UP endpoint is to paging: the
    endpoint flips DOWN at the flap threshold, but the alert only
    fires once the run reaches its alert_threshold.
    "alert_cooldown_s" is the seconds between pages for the
    endpoint's ongoing outage (its own `alert_cooldown_s`, the
    config's global one, or None — no re-paging, one alert per
    outage). When `alert_records` is given (the shared down-alert
    records from the checker loop), "last_alerted_at" is the epoch
    second the endpoint's current outage last paged, or None when
    it never paged (or has recovered since), and
    "alert_cooldown_remaining_s" is how many seconds until it
    pages again while it stays DOWN — 0 when the cooldown has
    already elapsed, None when it is not down, has no cooldown,
    or never paged — so an operator can see the next page coming
    without waiting for it; a snapshot-backed history falls back
    to the outage start / streak / threshold / cooldown / paged
    time it read back (a caller naming its own threshold or
    cooldown wins over the reported one, the paged time still
    counting, since the record is per outage), so a re-served row
    keeps the down-alert fields it was scraped with, the
    remaining cooldown re-derived from them.
    "recent_incidents" is the endpoint's recent outages, newest
    first (at most 5) — each {"start", "end", "checks", "ongoing",
    "duration_s"}, grouped the same way as the static status
    page's incident list, so the API and the page can never
    disagree; an ongoing incident has "end" None and its duration
    runs to `now`. "duration_histogram" buckets those same
    incidents by duration into the 7 log-spaced buckets the
    `--incidents` text report prints, from
    `History.incident_duration_histogram()` with the same limit
    of 5, so the histogram can never disagree with the incidents
    listed above it — an endpoint with no incidents gets all
    zeroes, not an omitted field. A snapshot-backed history
    answers both from the aggregates it read back, durations as
    reported at scrape time, so a re-served row keeps the
    incidents and histogram it was scraped with.
    "cert_expires_at" is the epoch second the endpoint's TLS
    certificate expires (the most recent check that could read
    it), or None when the endpoint is not HTTPS, was never
    checked, or the check could not read the peer certificate.
    "cert_expiry_days" is the whole days from `now` until that
    expiry (negative when expired, None when unknown), and
    "cert_expiry_warning" is True when the certificate expires
    within the endpoint's `cert_expiry_warn_days` (30 by default)
    — the expiry is advisory and never decides up or down.
    When `sla_alerts` is given (the shared breach-alert records from
    the checker loop), "sla_breach_alerted_at" is the epoch second
    the breach alert fired for this endpoint in the current month,
    or None when it has not fired; a snapshot-backed history falls
    back to the target / breach / shortfall / alerted time it read
    back (for the snapshot's own month, and only while the caller
    names no different target), so a re-served row keeps the SLA
    fields it was scraped with. When `cert_alerts` is given
    (the shared cert-expiry-alert records from the checker loop),
    "cert_expiry_alerted_at" is the epoch second the cert-expiry
    alert fired for the endpoint's current certificate, or None
    when it has not fired — a record for a different (renewed)
    certificate does not count; a snapshot-backed history falls
    back to the alerted time it read back, so a re-served row
    keeps the time it was scraped with. When `latency_p95_alerts` is
    given (the shared p95-breach-alert records from the checker
    loop), "latency_p95_alerted_at" is the epoch second the p95
    breach alert fired for the current crossing, or None when it
    has not fired or the p95 has since fallen back below its
    threshold. When
    `status_page_sources` is given, the merged status page sources
    (the config file's `status_page_sources` plus any
    --status-page-source flags) are listed under that key, as
    {"label", "path"|"url"} dicts, so a consumer can see what the
    static status page would merge in.
    """
    current = time.localtime()
    month_str = f"{current.tm_year:04d}-{current.tm_mon:02d}"
    report = {row["name"]: row for row in sla_report(
        history, endpoints, current.tm_year, current.tm_mon)}
    out = []
    for ep in endpoints:
        name = ep["name"]
        cur = history.current(name)
        if cur is None:
            status, latency, last = "UNKNOWN", None, None
        elif cur.get("maintenance", False):
            status, latency = "MAINTENANCE", None
            last = cur["checked_at"]
        elif cur.get("skipped", False):
            status, latency = "SKIPPED", None
            last = cur["checked_at"]
        else:
            # A failure below the flap threshold has not confirmed
            # the endpoint down yet: it still shows UP.
            status = "UP" if (cur["ok"] or cur.get("unconfirmed", False)) \
                else "DOWN"
            latency = round(cur["latency_ms"], 1)
            last = cur["checked_at"]
        windows = [
            {"start": w["start"], "end": w["end"],
             "days": w.get("days")}
            for w in (ep.get("maintenance_windows") or [])
        ]
        # The retry/dependency policy a snapshot-backed history
        # read back: a caller naming its own dependency, windows
        # or retry setting wins over the reported one, so a
        # re-served row keeps what it was scraped with only where
        # the caller sets none. The retries total itself comes
        # from `history.retries_total`, which a snapshot-backed
        # history answers from the same reported state.
        reported_policy = history.check_policy_state(name) or {}
        depends_on = ep.get("depends_on")
        if not depends_on:
            depends_on = reported_policy.get("depends_on")
        if not windows and reported_policy.get(
                "maintenance_windows"):
            windows = [
                {"start": w["start"], "end": w["end"],
                 "days": list(w["days"])
                 if isinstance(w.get("days"), list)
                 else w.get("days")}
                for w in reported_policy["maintenance_windows"]
            ]
        retry_on_failure = ep.get("retry_on_failure")
        if retry_on_failure is None:
            retry_on_failure = reported_policy.get(
                "retry_on_failure", True)
        row = report.get(name, {})
        # The SLA fields a snapshot-backed history read back:
        # usable only for the snapshot's own month and while
        # the caller names no different target — explicit
        # config beats a scraped snapshot, and with no monthly
        # records there is nothing to re-judge against it.
        reported_sla = history.sla_breach_alert_state(name)
        if reported_sla is not None and (
                reported_sla.get("month") not in (None, month_str)
                or (ep.get("sla_target") is not None
                    and ep.get("sla_target")
                    != reported_sla["target"])):
            reported_sla = None
        sla_target = ep.get("sla_target")
        if sla_target is None and reported_sla is not None:
            sla_target = reported_sla["target"]
        breached = row.get("met") is False
        shortfall = row.get("shortfall_pct") if breached else None
        if row.get("met") is None and reported_sla is not None:
            breached = reported_sla["breach"]
            shortfall = (reported_sla["shortfall_pct"]
                         if breached else None)
        alert = (sla_alerts or {}).get(name) or {}
        alerted_at = None
        if alert.get("month") == month_str:
            alerted_at = alert.get("alerted_at")
        if alerted_at is None and reported_sla is not None:
            # The alerter's record wins; a snapshot-backed
            # history falls back to the alerted time it read
            # back, so a re-served row keeps the time it was
            # scraped with — even beside a recovered breach,
            # as the generating instance emits it.
            alerted_at = reported_sla.get("alerted_at")
        expires_at = history.cert_expiry(name)
        reported_cert = history.cert_expiry_alert_state(name) or {}
        warn_days = ep.get("cert_expiry_warn_days")
        if warn_days is None:
            # A snapshot-backed history reports the warning
            # window its expiry was judged against, and the row
            # must carry that window, not the default.
            warn_days = reported_cert.get("warn_days")
        if warn_days is None:
            warn_days = DEFAULT_CERT_EXPIRY_WARN_DAYS
        ref = now if now is not None else time.time()
        cert_alert = (cert_alerts or {}).get(name) or {}
        # The alerter's record wins; a snapshot-backed history
        # falls back to the alerted time it read back, so a
        # re-served row keeps the time it was scraped with.
        cert_alerted_at = (
            cert_alert.get("alerted_at")
            if cert_alert.get("cert_expires_at") == expires_at
            else None)
        if cert_alerted_at is None \
                and reported_cert.get("cert_expires_at") \
                == expires_at:
            cert_alerted_at = reported_cert.get("alerted_at")
        # The last down alert for the current outage, and how long
        # until it pages again: only a DOWN endpoint with a
        # cooldown and a page behind it has a countdown — a
        # recovery clears the record, so a recovered endpoint
        # shows no pending re-alert.
        alert_record = (alert_records or {}).get(name) or {}
        last_alerted_at = alert_record.get("alerted_at")
        reported_down = history.down_alert_state(name) or {}
        if last_alerted_at is None:
            # The alerter's record wins; a snapshot-backed
            # history falls back to the paged time it read
            # back, so a re-served row keeps the time it was
            # scraped with.
            last_alerted_at = reported_down.get("last_alerted_at")
        cooldown = ep.get("alert_cooldown_s")
        if cooldown is None:
            cooldown = reported_down.get("alert_cooldown_s")
        alert_threshold = ep.get("alert_threshold")
        if alert_threshold is None:
            alert_threshold = reported_down.get("alert_threshold")
        if alert_threshold is None:
            alert_threshold = DEFAULT_THRESHOLD
        if (status == "DOWN" and cooldown is not None
                and last_alerted_at is not None):
            cooldown_remaining = round(
                max(0.0, cooldown - (ref - last_alerted_at)), 1)
        else:
            cooldown_remaining = None
        # The p95 breach alert for the current crossing: only a
        # record for an alert that is still firing counts — a p95
        # that fell back below its threshold re-arms, so a stale
        # record (the alerter is gone, or the breach healed
        # between rounds) shows no alert time.
        p95_window = endpoint_p95_window_hours(
            ep, latency_p95_window_hours, history=history)
        p95_state = endpoint_latency_p95_alert(
            history, ep, now=now, window_hours=p95_window)
        p95_alert = (latency_p95_alerts or {}).get(name) or {}
        # The alerter's record wins; a snapshot-backed history
        # falls back to the alerted time it read back, so a
        # re-served row keeps the time it was scraped with.
        p95_alerted_at = (
            (p95_alert.get("alerted_at")
             or p95_state.get("alerted_at"))
            if p95_state["alert"] else None)
        # The p99 breach alert for the current crossing, over the
        # same window as the p95: only a record for an alert that
        # is still firing counts — the same re-arm rule as the
        # p95, so a stale record shows no alert time.
        p99_state = endpoint_latency_p99_alert(
            history, ep, now=now, window_hours=p95_window)
        p99_alert = (latency_p99_alerts or {}).get(name) or {}
        p99_alerted_at = (
            (p99_alert.get("alerted_at")
             or p99_state.get("alerted_at"))
            if p99_state["alert"] else None)
        # The HTTP request config a snapshot-backed history read
        # back: a caller naming its own method / headers /
        # expected status wins over the reported one, so a
        # re-served row keeps the request config it was scraped
        # with only where the caller sets none.
        reported_request = history.http_request_state(name) or {}
        # The check settings / last result a snapshot-backed
        # history read back: a caller naming its own interval
        # or budget wins over the reported one, and a recorded
        # check's retries / status code win over the reported
        # ones, so a re-served row keeps what it was scraped
        # with only where the caller sets none.
        reported_check = history.check_state(name) or {}
        max_latency_ms = ep.get("max_latency_ms")
        if max_latency_ms is None:
            max_latency_ms = reported_check.get("max_latency_ms")
        check_interval_s = ep.get("check_interval_s")
        if check_interval_s is None:
            check_interval_s = reported_check.get(
                "check_interval_s")
        status_code = cur.get("status_code") \
            if cur is not None else None
        if status_code is None:
            status_code = reported_check.get("status_code")
        if cur is None or cur.get("retries", 0) is None:
            retries = reported_check.get("retries")
        else:
            retries = cur.get("retries", 0)
        expect_status = ep.get("expect_status")
        if expect_status is None:
            expect_status = reported_request.get("expect_status")
        method = ep.get("method")
        if method is None:
            method = reported_request.get("method")
        headers = (sorted(ep["headers"])
                   if ep.get("headers")
                   else reported_request.get("headers"))
        out.append({
            "name": name,
            "status": status,
            "depends_on": depends_on,
            "maintenance_windows": windows,
            "expect_status": expect_status,
            "type": endpoint_type(ep, history=history),
            "method": method,
            "headers": headers,
            "status_code": status_code,
            "cert_expires_at": expires_at,
            "cert_expiry_days": cert_expiry_days(expires_at, now=ref),
            "cert_expiry_warn_days": warn_days,
            "cert_expiry_warning": cert_expiring_soon(
                expires_at, warn_days, now=ref),
            "cert_expiry_alerted_at": cert_alerted_at,
            "uptime_pct": history.uptime_pct(name),
            "uptime_24h_pct": history.uptime_pct_window(
                name, 24 * 3600, now=ref),
            "uptime_7d_pct": history.uptime_pct_window(
                name, 7 * 24 * 3600, now=ref),
            "uptime_30d_pct": history.uptime_pct_window(
                name, 30 * 24 * 3600, now=ref),
            "downtime_24h_seconds": history.downtime_seconds_window(
                name, 24 * 3600, now=ref),
            "downtime_7d_seconds": history.downtime_seconds_window(
                name, 7 * 24 * 3600, now=ref),
            "downtime_30d_seconds": history.downtime_seconds_window(
                name, 30 * 24 * 3600, now=ref),
            "latency_ms": latency,
            "max_latency_ms": max_latency_ms,
            # The state's own threshold, not the endpoint's: a
            # snapshot-backed history reports the threshold it
            # was judged against, and the row must carry the
            # threshold the alert beside it was judged against.
            "latency_p95_threshold_ms": p95_state["threshold_ms"],
            "latency_p95_window_hours": p95_window,
            "latency_p95_alert": p95_state["alert"],
            "latency_p95_checks": p95_state["checks"],
            "latency_p95_alerted_at": p95_alerted_at,
            "latency_p99_threshold_ms": p99_state["threshold_ms"],
            "latency_p99_alert": p99_state["alert"],
            "latency_p99_checks": p99_state["checks"],
            "latency_p99_alerted_at": p99_alerted_at,
            "latency_percentiles": history.latency_percentiles(
                name, seconds=p95_window * 3600, now=now),
            "latency_percentiles_checks":
                history.latency_percentiles_checks(
                    name, seconds=p95_window * 3600, now=now),
            "last_error": history.last_error(name),
            "check_interval_s": check_interval_s,
            "retries": retries,
            "retries_total": history.retries_total(name),
            "retry_on_failure": retry_on_failure,
            "last_checked_at": last,
            "sla_target": sla_target,
            "sla_breach": breached,
            "sla_shortfall_pct": shortfall,
            "sla_breach_alerted_at": alerted_at,
            "down_since": history.down_since(name),
            "consecutive_failures": history.consecutive_failures(name),
            "alert_threshold": alert_threshold,
            "alert_cooldown_s": cooldown,
            "last_alerted_at": last_alerted_at,
            "alert_cooldown_remaining_s": cooldown_remaining,
            "recent_incidents": history.recent_incidents(name, now=now),
            "duration_histogram": history.incident_duration_histogram(
                name, limit=5, now=now),
        })
    snapshot = {"generated_at": time.time(), "endpoints": out}
    if status_page_sources is not None:
        snapshot["status_page_sources"] = [
            dict(src) for src in status_page_sources]
    return snapshot


def status_payload_from_history(history, endpoints, now=None,
                                status_page_sources=None,
                                latency_p95_window_hours=24):
    """One-shot status payload from persisted history.

    The same payload `GET /api/status` serves, built from a history
    file instead of a live monitor — for the ``--status`` flag, so
    a script can read the full status (per-endpoint status, uptime,
    latency, incidents, ...) without starting the monitor or
    scraping the dashboard. Everything comes from the shared
    `status_snapshot` the route serves, so the flag and the
    endpoint can never disagree about the same history.

    A snapshot carries no live alert records, so the alert-fired
    fields the live payload fills from the checker loop
    (`sla_breach_alerted_at`, `cert_expiry_alerted_at`,
    `latency_p95_alerted_at`, `latency_p99_alerted_at`,
    `last_alerted_at`, `alert_cooldown_remaining_s`) are None
    here, like the static status page — the history file does not
    record when an alert fired (a snapshot-backed history is the
    exception: it falls back to the times it read back).
    `status_page_sources` and
    `latency_p95_window_hours` are the config values in effect,
    passed through so the flag lists the same sources and judges
    the percentiles over the same window as the live endpoint.
    """
    return status_snapshot(
        history, endpoints, now=now,
        status_page_sources=status_page_sources,
        latency_p95_window_hours=latency_p95_window_hours)


def sla_snapshot(history, endpoints, year=None, month=None):
    """The monthly SLA report as a JSON-ready dict: the same
    payload `--sla-report --sla-format json` writes, built from
    the same `sla_report` rows, so the endpoint and the export
    can never disagree.

    With no month given, the current calendar month (local time)
    is used. Each endpoint row has `name`, `target` (the
    configured `sla_target`, or None), `uptime_pct` (None when
    the month has no counted checks), `checks`, `met`, and
    `shortfall_pct`, plus the month detail — `incidents`
    (confirmed outages that overlapped the month),
    `failed_checks`, `downtime_seconds` (outage time inside the
    month), and `latency` (p50/p95/p99 in ms plus `checks`, how
    many latency readings they are based on, or None). The
    payload also carries `breaches`, the names of the endpoints
    that fell short of their target, worst shortfall first.
    """
    if year is None or month is None:
        now = time.localtime()
        year, month = now.tm_year, now.tm_mon
    report = sla_report(history, endpoints, year, month)
    return sla_report_payload(report, year, month)


# Rolling windows the uptime summary reports, in order: label and
# seconds. The 30-day window is the longest the bounded history
# can still cover for a monitor checking every minute or slower.
UPTIME_WINDOWS = (("24h", 24 * 3600), ("7d", 7 * 24 * 3600),
                  ("30d", 30 * 24 * 3600))


def uptime_snapshot(history, endpoints, now=None):
    """Rolling-window uptime summary per endpoint, as a JSON-ready
    dict: the same figures `GET /api/status` carries, gathered in
    one place.

    Returns {"generated_at": <epoch seconds>, "windows": ["24h",
    "7d", "30d"], "endpoints": [...]} where each endpoint row has
    "name", "sla_target" (the configured target, or None), and
    "windows" — one {"uptime_pct", "downtime_seconds", "checks"}
    per window from `History.window_summary`, so the uptime %,
    the total outage time, and the check count in a window can
    never disagree with each other. The SLA target is compared
    against the 30-day window: "sla_met_30d" is True / False, or
    None when there is no target or no 30-day data, and
    "sla_shortfall_30d_pct" is the target minus the 30-day uptime
    when the endpoint fell short, else None. `now` pins the
    windows; it defaults to the current time.
    """
    ref = time.time() if now is None else now
    out = []
    for ep in endpoints:
        name = ep["name"]
        target = ep.get("sla_target")
        windows = {
            label: history.window_summary(name, seconds, now=ref)
            for label, seconds in UPTIME_WINDOWS
        }
        pct_30d = windows["30d"]["uptime_pct"]
        if target is None or pct_30d is None:
            met, shortfall = None, None
        elif pct_30d >= target:
            met, shortfall = True, None
        else:
            met, shortfall = False, round(target - pct_30d, 1)
        out.append({
            "name": name,
            "sla_target": target,
            "windows": windows,
            "sla_met_30d": met,
            "sla_shortfall_30d_pct": shortfall,
        })
    return {"generated_at": ref,
            "windows": [label for label, _ in UPTIME_WINDOWS],
            "endpoints": out}


def uptime_report_payload(snapshot):
    """The JSON payload for an uptime report: the generation
    time, the windows covered, and one object per endpoint (the
    full snapshot row). Both the live `GET /api/uptime` endpoint
    and `--uptime-format json` build on this, so the two can
    never disagree."""
    return {
        "generated_at": snapshot["generated_at"],
        "windows": snapshot["windows"],
        "endpoints": snapshot["endpoints"],
    }


def render_uptime_report_csv(snapshot):
    """Render an uptime snapshot as CSV, one row per endpoint.

    Columns: generated_at, endpoint, then per window (24h / 7d
    / 30d) the uptime % as a number, the downtime in seconds as
    a number, and the counted checks — then the SLA target, the
    30-day SLA verdict, and the 30-day shortfall in percentage
    points. The figures are the same `uptime_pct`,
    `downtime_seconds`, and `checks` the text report formats,
    from the same shared snapshot, so the export can never
    disagree with it. An empty cell is no data, not zero: a
    window with no counted checks has no uptime % (it still has
    its downtime, since an outage that started before the window
    and never recovered accrues the whole window), and an
    endpoint with no target has no verdict or shortfall.
    """
    out = io.StringIO()
    writer = csv.writer(out)
    header = ["generated_at", "endpoint"]
    for label in snapshot["windows"]:
        header += [f"uptime_{label}_pct",
                   f"downtime_{label}_seconds", f"checks_{label}"]
    header += ["sla_target", "sla_met_30d", "sla_shortfall_30d_pct"]
    writer.writerow(header)
    generated = time.strftime(
        "%Y-%m-%d %H:%M:%S",
        time.localtime(snapshot["generated_at"]))
    for row in snapshot["endpoints"]:
        cells = [generated, row["name"]]
        for label in snapshot["windows"]:
            window = row["windows"][label]
            cells += ["" if window["uptime_pct"] is None
                      else window["uptime_pct"],
                      window["downtime_seconds"],
                      window["checks"]]
        cells += ["" if row["sla_target"] is None
                  else row["sla_target"],
                  "" if row["sla_met_30d"] is None
                  else row["sla_met_30d"],
                  "" if row["sla_shortfall_30d_pct"] is None
                  else row["sla_shortfall_30d_pct"]]
        writer.writerow(cells)
    return out.getvalue()


def render_uptime_report_json(snapshot):
    """Render an uptime snapshot as JSON: the generation time,
    the windows covered, and one object per endpoint — the same
    payload `GET /api/uptime` serves, so the export can never
    disagree with it."""
    return json.dumps(uptime_report_payload(snapshot),
                      indent=2) + "\n"


def render_uptime_report(snapshot):
    """Render an uptime snapshot as plain text.

    Takes the dict `uptime_snapshot` returns, so the text report
    can never disagree with `GET /api/uptime`: the same uptime %,
    downtime, and counted checks per window (24h / 7d / 30d), and
    the same SLA verdict against the 30-day figure. A window with
    no counted checks prints "no data" instead of a percentage —
    no data is not downtime — while its downtime is still shown,
    because an outage that started before the window and never
    recovered accrues the whole window even with no check inside
    it. Downtime is printed with `format_duration`, so "600.0s"
    reads as "10m 0s".
    """
    lines = ["Uptime report (generated "
             + time.strftime("%Y-%m-%d %H:%M:%S",
                             time.localtime(snapshot["generated_at"]))
             + ")"]
    for row in snapshot["endpoints"]:
        lines.append(f"  {row['name']}:")
        for label in snapshot["windows"]:
            window = row["windows"][label]
            if window["uptime_pct"] is None:
                uptime = "no data"
            else:
                uptime = f"{window['uptime_pct']:.1f}% uptime"
            lines.append(
                f"    {label}: {uptime}, "
                f"{format_duration(window['downtime_seconds'])} "
                f"downtime ({window['checks']} "
                f"check{'s' if window['checks'] != 1 else ''})")
        target = row["sla_target"]
        if target is None:
            lines.append("    SLA target: none")
        elif row["sla_met_30d"] is None:
            lines.append(f"    SLA target {target:.1f}%: no 30d data")
        elif row["sla_met_30d"]:
            lines.append(
                f"    SLA target {target:.1f}%: met "
                f"(30d {row['windows']['30d']['uptime_pct']:.1f}%)")
        else:
            lines.append(
                f"    SLA target {target:.1f}%: short by "
                f"{row['sla_shortfall_30d_pct']:.1f}pp "
                f"(30d {row['windows']['30d']['uptime_pct']:.1f}%)")
    return "\n".join(lines) + "\n"


def render_downtime_report(snapshot):
    """Render an uptime snapshot as a downtime-only text report.

    Takes the dict `uptime_snapshot` returns — the same figures
    `GET /api/uptime` serves and `--uptime-report` prints — so
    the downtime export can never disagree with either: per
    endpoint, the total outage time in each window (24h / 7d /
    30d) from `History.downtime_seconds_window`, formatted with
    `format_duration`. An outage that started before a window
    only counts the part inside it, and an ongoing outage
    accrues downtime to the report time. The `Total:` section
    sums the per-endpoint figures per window (two endpoints down
    at once count once each), so an operator can see the
    monitor's whole outage load at a glance. "0s" when an
    endpoint recorded no downtime in a window — no downtime is
    not missing data.
    """
    lines = ["Downtime report (generated "
             + time.strftime("%Y-%m-%d %H:%M:%S",
                             time.localtime(snapshot["generated_at"]))
             + ")"]
    totals = {label: 0.0 for label in snapshot["windows"]}
    for row in snapshot["endpoints"]:
        lines.append(f"  {row['name']}:")
        for label in snapshot["windows"]:
            seconds = row["windows"][label]["downtime_seconds"]
            totals[label] += seconds
            lines.append(f"    {label}: {format_duration(seconds)} "
                         f"downtime")
    lines.append("  Total:")
    for label in snapshot["windows"]:
        lines.append(f"    {label}: {format_duration(totals[label])} "
                     f"downtime")
    return "\n".join(lines) + "\n"


def downtime_snapshot(history, endpoints, now=None):
    """Total downtime per endpoint over the rolling windows, as a
    JSON-ready dict: the same figures `render_downtime_report`
    prints and `GET /api/uptime` serves, gathered in one place.

    Returns {"generated_at": <epoch seconds>, "windows": ["24h",
    "7d", "30d"], "endpoints": [...], "total": {...}} where each
    endpoint row has "name" and "windows" — one
    {"downtime_seconds"} per window from
    `History.downtime_seconds_window`, via the same
    `uptime_snapshot` the text report and `GET /api/uptime`
    build on, so the endpoint and the report can never disagree
    with each other. The "total" section sums the per-endpoint
    figures per window (two endpoints down at once count once
    each), like the text report's `Total:` section — and when
    the caller scopes the endpoints, the totals sum only the
    rows actually served. "0.0" when an endpoint recorded no
    downtime in a window — no downtime is not missing data.
    `now` pins the windows; it defaults to the current time.
    """
    snapshot = uptime_snapshot(history, endpoints, now=now)
    rows = []
    totals = {label: 0.0 for label in snapshot["windows"]}
    for row in snapshot["endpoints"]:
        windows = {}
        for label in snapshot["windows"]:
            seconds = row["windows"][label]["downtime_seconds"]
            totals[label] += seconds
            windows[label] = {"downtime_seconds": seconds}
        rows.append({"name": row["name"], "windows": windows})
    return {"generated_at": snapshot["generated_at"],
            "windows": snapshot["windows"],
            "endpoints": rows,
            "total": totals}


def downtime_report_payload(snapshot):
    """The JSON payload for a downtime report: the generation
    time, the windows covered, one object per endpoint (the full
    snapshot row), and the total across endpoints. Both the live
    `GET /api/downtime` endpoint and `--downtime-format json`
    build on this, so the two can never disagree."""
    return {
        "generated_at": snapshot["generated_at"],
        "windows": snapshot["windows"],
        "endpoints": snapshot["endpoints"],
        "total": snapshot["total"],
    }


def render_downtime_report_csv(snapshot):
    """Render a downtime snapshot as CSV, one row per endpoint
    plus a Total row.

    Columns: generated_at, endpoint, downtime_24h_seconds,
    downtime_7d_seconds, downtime_30d_seconds. The figures are
    the downtime in seconds in each window, as numbers — the
    same `downtime_seconds` the text report formats with
    `format_duration`, from the same shared snapshot, so the
    export can never disagree with it. The Total row sums the
    per-endpoint figures per window, like the text report's
    `Total:` section. \"0.0\" when an endpoint recorded no
    downtime in a window — no downtime is not missing data.
    """
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(["generated_at", "endpoint",
                     "downtime_24h_seconds", "downtime_7d_seconds",
                     "downtime_30d_seconds"])
    generated = time.strftime(
        "%Y-%m-%d %H:%M:%S",
        time.localtime(snapshot["generated_at"]))
    for row in snapshot["endpoints"]:
        writer.writerow([
            generated, row["name"],
            row["windows"]["24h"]["downtime_seconds"],
            row["windows"]["7d"]["downtime_seconds"],
            row["windows"]["30d"]["downtime_seconds"],
        ])
    writer.writerow([
        generated, "Total",
        snapshot["total"]["24h"],
        snapshot["total"]["7d"],
        snapshot["total"]["30d"],
    ])
    return out.getvalue()


def render_downtime_report_json(snapshot):
    """Render a downtime snapshot as JSON: the generation time,
    the windows covered, one object per endpoint, and the total
    across endpoints — the same payload `GET /api/downtime`
    serves, so the export can never disagree with it."""
    return json.dumps(downtime_report_payload(snapshot),
                      indent=2) + "\n"


def cert_expiry_snapshot(history, endpoints, now=None):
    """Certificate expiry per endpoint, soonest first, as a
    JSON-ready dict.

    Returns {"generated_at": <epoch seconds>, "endpoints": [...]}
    where each endpoint row has "name", "expires_at" (epoch, or
    None when no certificate was ever seen), "days_remaining"
    (whole days from `cert_expiry_days`, negative once expired,
    or None), "warn_days" (the endpoint's
    `cert_expiry_warn_days`, 30 by default), and "text" — the same
    `endpoint_cert_expiry_text` the dashboard and the static
    status page read, so the report can never disagree with them
    ("89d", "12d (soon)", "expired", "-"). Rows are sorted
    soonest first: expired first, then the fewest days left;
    endpoints with no certificate seen sort last, in config
    order. `now` pins the countdown; it defaults to the current
    time.
    """
    ref = time.time() if now is None else now
    rows = []
    for ep in endpoints:
        name = ep["name"]
        expires_at = history.cert_expiry(name)
        warn_days = ep.get("cert_expiry_warn_days")
        if warn_days is None:
            # A snapshot-backed history reports its own window;
            # the row carries the window its text was judged
            # against.
            reported = history.cert_expiry_alert_state(name) or {}
            warn_days = reported.get("warn_days")
        if warn_days is None:
            warn_days = DEFAULT_CERT_EXPIRY_WARN_DAYS
        rows.append({
            "name": name,
            "expires_at": expires_at,
            "days_remaining": cert_expiry_days(expires_at, now=ref),
            "warn_days": warn_days,
            "text": endpoint_cert_expiry_text(history, name, ep, now=ref),
        })
    rows.sort(key=lambda row: (row["expires_at"] is None,
                              row["expires_at"]
                              if row["expires_at"] is not None else 0))
    return {"generated_at": ref, "endpoints": rows}


def latency_p95_snapshot(history, endpoints, now=None, window_hours=24,
                         uniform_window_hours=None):
    """p95 latency alert state per endpoint, as a JSON-ready dict.

    Returns {"generated_at": <epoch seconds>,
    "window_hours": <hours the p95 looks back over>,
    "endpoints": [...]}
    where each endpoint row has "name", "p95_ms" (the windowed p95
    over the endpoint's window — its own
    `latency_p95_window_hours` when it sets one, else the
    `window_hours` default, 24 by default — or None when no
    latencies were recorded in the window), "checks" (how many
    latency readings that p95 is based on, 0 when none — so a
    p95 from three checks reads differently from one from
    three thousand),
    "window_hours" (that endpoint's window, so a reader can tell
    a 1-hour p95 from a 24-hour one),
    "threshold_ms" (the endpoint's
    `latency_p95_threshold_ms`, or None), "alert" (True when the
    p95 exceeds the threshold), and "text" — the same
    `endpoint_latency_p95_alert_text` the dashboard and the static
    status page read, so the digest can never disagree with them
    ("ALERT 812.3 > 400 ms", "p95 210.0 / 400 ms",
    "400 ms (no data)", "-"). `uniform_window_hours`, when given,
    overrides every endpoint's window — an explicit per-call
    window (`?window_hours=N` on GET /api/latency-p95, or
    --latency-p95-window-hours for the one-shot report) wins over
    the per-endpoint overrides as well as the default, and the
    top-level "window_hours" is that window. Rows are sorted
    alerting first (worst overage first), then the rest in config
    order, so the endpoints that need attention are at the top.
    `now` pins the window; it defaults to the current time.
    """
    ref = time.time() if now is None else now
    rows = []
    for ep in endpoints:
        row_window = (uniform_window_hours if uniform_window_hours
                      is not None
                      else endpoint_p95_window_hours(ep, window_hours,
                                           history=history))
        state = endpoint_latency_p95_alert(history, ep, now=ref,
                                           window_hours=row_window)
        rows.append({
            "name": ep["name"],
            "p95_ms": state["p95_ms"],
            "checks": state["checks"],
            "window_hours": row_window,
            "threshold_ms": state["threshold_ms"],
            "alert": state["alert"],
            "text": endpoint_latency_p95_alert_text(
                history, ep, now=ref, window_hours=row_window),
        })
    rows.sort(key=lambda row: (
        not row["alert"],
        -(row["p95_ms"] - row["threshold_ms"])
        if row["alert"] else 0))
    top_window = (uniform_window_hours if uniform_window_hours
                  is not None else window_hours)
    return {"generated_at": ref, "window_hours": top_window,
            "endpoints": rows}


def latency_p99_snapshot(history, endpoints, now=None, window_hours=24,
                         uniform_window_hours=None):
    """p99 latency alert state per endpoint, as a JSON-ready dict.

    The p99 twin of `latency_p95_snapshot`: each endpoint row has
    "name", "p99_ms" (the windowed p99 over the endpoint's
    window — its own `latency_p95_window_hours` when it sets
    one, else the `window_hours` default, 24 by default — or
    None when no latencies were recorded in the window),
    "checks" (how many latency readings that p99 is based on,
    0 when none — so a p99 from three checks reads differently
    from one from three thousand),
    "window_hours" (that endpoint's window), "threshold_ms"
    (the endpoint's `latency_p99_threshold_ms`, or None),
    "alert" (True when the p99 exceeds the threshold), and
    "text" — the same `endpoint_latency_p99_alert_text` the
    dashboard and the static status page read, so the digest can
    never disagree with them ("ALERT 2012.3 > 1500 ms",
    "p99 210.0 / 1500 ms", "1500 ms (no data)", "-").
    `uniform_window_hours`, when given, overrides every
    endpoint's window, like the p95 snapshot's. Rows are sorted
    alerting first (worst overage first), then the rest in
    config order. `now` pins the window; it defaults to the
    current time.
    """
    ref = time.time() if now is None else now
    rows = []
    for ep in endpoints:
        row_window = (uniform_window_hours if uniform_window_hours
                      is not None
                      else endpoint_p95_window_hours(ep, window_hours,
                                           history=history))
        state = endpoint_latency_p99_alert(history, ep, now=ref,
                                           window_hours=row_window)
        rows.append({
            "name": ep["name"],
            "p99_ms": state["p99_ms"],
            "checks": state["checks"],
            "window_hours": row_window,
            "threshold_ms": state["threshold_ms"],
            "alert": state["alert"],
            "text": endpoint_latency_p99_alert_text(
                history, ep, now=ref, window_hours=row_window),
        })
    rows.sort(key=lambda row: (
        not row["alert"],
        -(row["p99_ms"] - row["threshold_ms"])
        if row["alert"] else 0))
    top_window = (uniform_window_hours if uniform_window_hours
                  is not None else window_hours)
    return {"generated_at": ref, "window_hours": top_window,
            "endpoints": rows}


def cert_expiry_summary(snapshot):
    """Summary counts for a cert-expiry snapshot: expired,
    expiring soon (inside the endpoint's warning window, not yet
    lapsed), ok, and unknown (no certificate ever seen). The text
    report and the JSON payload both read this, so the counts can
    never disagree."""
    expired = soon = ok = unknown = 0
    generated_at = snapshot["generated_at"]
    for row in snapshot["endpoints"]:
        days = row["days_remaining"]
        if days is None:
            unknown += 1
        elif days < 0:
            expired += 1
        elif cert_expiring_soon(row["expires_at"], row["warn_days"],
                                now=generated_at):
            soon += 1
        else:
            ok += 1
    return {"expired": expired, "expiring_soon": soon, "ok": ok,
            "unknown": unknown}


def render_cert_expiry_report(snapshot):
    """Render a cert-expiry snapshot as plain text.

    One line per endpoint — the same text the dashboard shows
    ("89d", "12d (soon)", "expired", "-"), with the endpoint's
    warning window named — sorted soonest first, so the cert
    that needs attention is at the top. The summary line counts
    expired, expiring soon (inside the warning window, not yet
    lapsed), ok, and unknown (no certificate ever seen), so an
    operator can see the whole cert estate at a glance without
    opening the dashboard. The report reads the last recorded
    check per endpoint: a certificate renewed since the last
    check still shows the old expiry until the next check runs —
    it never probes live.
    """
    lines = ["Certificate expiry report (generated "
             + time.strftime("%Y-%m-%d %H:%M:%S",
                             time.localtime(snapshot["generated_at"]))
             + ")"]
    for row in snapshot["endpoints"]:
        days = row["days_remaining"]
        if days is None:
            lines.append(f"  {row['name']}: - (no certificate seen)")
        else:
            lines.append(f"  {row['name']}: {row['text']} "
                         f"(warn {row['warn_days']}d)")
    counts = cert_expiry_summary(snapshot)
    lines.append(f"  Summary: {counts['expired']} expired, "
                 f"{counts['expiring_soon']} expiring soon, "
                 f"{counts['ok']} ok, {counts['unknown']} unknown")
    return "\n".join(lines) + "\n"


def cert_expiry_report_payload(snapshot):
    """The JSON payload for a cert-expiry report: the generation
    time, one object per endpoint (the full snapshot row), and
    the summary counts. Both the live `GET /api/cert-expiry`
    endpoint and any later `--cert-expiry-format json` export
    build on this, so the two can never disagree."""
    return {
        "generated_at": snapshot["generated_at"],
        "endpoints": snapshot["endpoints"],
        "summary": cert_expiry_summary(snapshot),
    }


def render_cert_expiry_report_csv(snapshot):
    """Render a cert-expiry snapshot as CSV, one row per endpoint.

    Columns: generated_at, endpoint, expires_at, days_remaining,
    warn_days, text. `expires_at` is the certificate's expiry as
    epoch seconds (empty when no certificate was ever seen);
    `days_remaining` is whole days from `cert_expiry_days`,
    negative once expired (empty when no certificate was ever
    seen); `warn_days` is the endpoint's warning window. Rows are
    in the same soonest-first order as the text report, from the
    same shared snapshot, so the export can never disagree with
    it.
    """
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(["generated_at", "endpoint", "expires_at",
                     "days_remaining", "warn_days", "text"])
    generated = time.strftime(
        "%Y-%m-%d %H:%M:%S",
        time.localtime(snapshot["generated_at"]))
    for row in snapshot["endpoints"]:
        expires_at = row["expires_at"]
        days = row["days_remaining"]
        writer.writerow([
            generated, row["name"],
            "" if expires_at is None else expires_at,
            "" if days is None else days,
            row["warn_days"],
            row["text"],
        ])
    return out.getvalue()


def render_cert_expiry_report_json(snapshot):
    """Render a cert-expiry snapshot as JSON: the generation time,
    one object per endpoint (the full snapshot row), and the
    summary counts — the same payload `GET /api/cert-expiry`
    serves, so the export can never disagree with it."""
    return json.dumps(cert_expiry_report_payload(snapshot),
                      indent=2) + "\n"


def latency_p95_summary(snapshot):
    """Summary counts for a latency-p95 snapshot: alerting, within
    threshold, no data (a threshold but no recorded latencies in
    the snapshot's window), and no threshold. The text, CSV, and
    JSON renderers all read this, so the counts can never
    disagree."""
    alerting = within = no_data = no_threshold = 0
    for row in snapshot["endpoints"]:
        if row["threshold_ms"] is None:
            no_threshold += 1
        elif row["alert"]:
            alerting += 1
        elif row["p95_ms"] is None:
            no_data += 1
        else:
            within += 1
    return {"alerting": alerting, "within_threshold": within,
            "no_data": no_data, "no_threshold": no_threshold}


def latency_p99_summary(snapshot):
    """Summary counts for a latency-p99 snapshot: alerting, within
    threshold, no data (a threshold but no recorded latencies in
    the snapshot's window), and no threshold. The digest reads
    this, so its counts can never disagree with the snapshot."""
    alerting = within = no_data = no_threshold = 0
    for row in snapshot["endpoints"]:
        if row["threshold_ms"] is None:
            no_threshold += 1
        elif row["alert"]:
            alerting += 1
        elif row["p99_ms"] is None:
            no_data += 1
        else:
            within += 1
    return {"alerting": alerting, "within_threshold": within,
            "no_data": no_data, "no_threshold": no_threshold}


def _checks_note(row):
    """Sample-size note for a latency figure: how many latency
    readings the percentile is based on, as " (3 checks)" /
    " (1 check)" / " (0 checks)" — the row's or state's own
    `checks`, the same count the CSV, JSON, digest, and gauges
    carry, so no surface can disagree with them. Shared by the
    text-report rows and the dashboard / static-page percentiles
    and alert columns. 0 rather than omitted when no check ran
    in the window: a count of 0 is itself the reading. Rows
    built by hand without `checks` read as 0, like the CSV
    export."""
    checks = row.get("checks", 0)
    return f" ({checks} check{'s' if checks != 1 else ''})"


def render_latency_p95_report(snapshot):
    """Render a latency-p95 snapshot as plain text.

    One line per endpoint — the same text the dashboard's Latency
    p95 alert column shows ("ALERT 812.3 > 400 ms",
    "p95 210.0 / 400 ms", "400 ms (no data)", "-"), with the
    endpoint's threshold named and the sample size appended
    ("(3 checks)" — how many latency readings the p95 is based
    on, the snapshot row's own `checks`, present threshold or
    not and 0 when none ran, so a terminal reader can weight
    the figure like the CSV, JSON, and gauge readers can) —
    alerting first (worst overage
    first), so the endpoint that needs attention is at the top.
    The summary line counts alerting, within threshold, no data
    (a threshold but no recorded latencies in the window),
    and no threshold, so an operator can see the whole latency
    estate at a glance without opening the dashboard. The report
    reads the recorded latencies for the window named on the
    second line (`snapshot["window_hours"]`, 24 hours by
    default): an endpoint with no checks in the window shows no
    data — it never probes live.
    """
    lines = ["Latency p95 report (generated "
             + time.strftime("%Y-%m-%d %H:%M:%S",
                             time.localtime(snapshot["generated_at"]))
             + ")",
             "Window: last "
             + f"{snapshot.get('window_hours', 24):g} hours"]
    counts = latency_p95_summary(snapshot)
    for row in snapshot["endpoints"]:
        threshold = row["threshold_ms"]
        # An endpoint with its own window says so on its line —
        # the header names the default window, so a row judged
        # over a different one must not read as if it were the
        # default.
        window_note = ""
        row_window = row.get("window_hours")
        if row_window is not None \
                and row_window != snapshot.get("window_hours", 24):
            window_note = f" (window {row_window:g}h)"
        if threshold is None:
            lines.append(f"  {row['name']}: - (no threshold)"
                         f"{window_note}{_checks_note(row)}")
        else:
            lines.append(f"  {row['name']}: {row['text']} "
                         f"(threshold {threshold:g} ms)"
                         f"{window_note}{_checks_note(row)}")
    lines.append(f"  Summary: {counts['alerting']} alerting, "
                 f"{counts['within_threshold']} within "
                 f"threshold, {counts['no_data']} no data, "
                 f"{counts['no_threshold']} no threshold")
    return "\n".join(lines) + "\n"


def render_latency_p95_report_csv(snapshot):
    """Render a latency-p95 snapshot as CSV, one row per endpoint.

    Columns: generated_at, endpoint, window_hours, p95_ms,
    checks, threshold_ms, overage_ms, alert, text.
    `window_hours` is the window the snapshot covers (the
    configured default, or the window the report was asked
    for); `p95_ms` is the windowed p95 over that window;
    `checks` is how many latency readings that p95 is based
    on — the snapshot row's own count, the same one the JSON
    export carries, so the two can never disagree — and it is
    0, not empty, when no check ran in the window: unlike the
    p95, a count of 0 is itself the reading. `overage_ms` is
    how far the p95 sits
    above its threshold, rounded to one decimal like the
    dashboard's display, present only while the endpoint is
    alerting (like the SLA export's shortfall, which only exists
    for a breach); missing values (no data, no threshold) are
    empty fields. Rows are in the same alerting-first order as the
    text report, from the same shared snapshot, so the export
    can never disagree with it.
    """
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(["generated_at", "endpoint", "window_hours",
                     "p95_ms", "checks", "threshold_ms",
                     "overage_ms", "alert", "text"])
    generated = time.strftime(
        "%Y-%m-%d %H:%M:%S",
        time.localtime(snapshot["generated_at"]))
    for row in snapshot["endpoints"]:
        p95 = row["p95_ms"]
        threshold = row["threshold_ms"]
        writer.writerow([
            generated, row["name"],
            row.get("window_hours",
                    snapshot.get("window_hours", 24)),
            "" if p95 is None else p95,
            row.get("checks", 0),
            "" if threshold is None else threshold,
            ("" if not row["alert"]
             else round(p95 - threshold, 1)),
            str(row["alert"]).lower(),
            row["text"],
        ])
    return out.getvalue()


def latency_p95_report_payload(snapshot):
    """The JSON payload for a latency-p95 report: the generation
    time, the lookback window in hours, one object per endpoint
    (the full snapshot row), and the summary counts. Both the
    `--latency-p95-format json` export and the live
    `GET /api/latency-p95` endpoint build on this, so the two can
    never disagree."""
    return {
        "generated_at": snapshot["generated_at"],
        "window_hours": snapshot.get("window_hours", 24),
        "endpoints": snapshot["endpoints"],
        "summary": latency_p95_summary(snapshot),
    }


def render_latency_p95_report_json(snapshot):
    """Render a latency-p95 snapshot as JSON: the generation time,
    one object per endpoint (the full snapshot row), and the
    summary counts."""
    return json.dumps(latency_p95_report_payload(snapshot),
                      indent=2) + "\n"


def render_latency_p99_report(snapshot):
    """Render a latency-p99 snapshot as plain text.

    The p99 twin of `render_latency_p95_report`: one line per
    endpoint — the same text the dashboard's Latency p99 alert
    column shows ("ALERT 2012.3 > 1500 ms",
    "p99 210.0 / 1500 ms", "1500 ms (no data)", "-"), with the
    endpoint's threshold named and the sample size appended
    ("(3 checks)" — how many latency readings the p99 is based
    on, the snapshot row's own `checks`, present threshold or
    not and 0 when none ran, so a terminal reader can weight
    the tail figure like the CSV, JSON, and gauge readers
    can) — alerting first (worst overage
    first), so the endpoint that needs attention is at the top.
    The summary line counts alerting, within threshold, no data
    (a threshold but no recorded latencies in the window),
    and no threshold, so an operator can see the whole tail
    latency estate at a glance without opening the dashboard.
    The report reads the recorded latencies for the window named
    on the second line (`snapshot["window_hours"]`, 24 hours by
    default): an endpoint with no checks in the window shows no
    data — it never probes live.
    """
    lines = ["Latency p99 report (generated "
             + time.strftime("%Y-%m-%d %H:%M:%S",
                             time.localtime(snapshot["generated_at"]))
             + ")",
             "Window: last "
             + f"{snapshot.get('window_hours', 24):g} hours"]
    counts = latency_p99_summary(snapshot)
    for row in snapshot["endpoints"]:
        threshold = row["threshold_ms"]
        # An endpoint with its own window says so on its line —
        # the header names the default window, so a row judged
        # over a different one must not read as if it were the
        # default.
        window_note = ""
        row_window = row.get("window_hours")
        if row_window is not None \
                and row_window != snapshot.get("window_hours", 24):
            window_note = f" (window {row_window:g}h)"
        if threshold is None:
            lines.append(f"  {row['name']}: - (no threshold)"
                         f"{window_note}{_checks_note(row)}")
        else:
            lines.append(f"  {row['name']}: {row['text']} "
                         f"(threshold {threshold:g} ms)"
                         f"{window_note}{_checks_note(row)}")
    lines.append(f"  Summary: {counts['alerting']} alerting, "
                 f"{counts['within_threshold']} within "
                 f"threshold, {counts['no_data']} no data, "
                 f"{counts['no_threshold']} no threshold")
    return "\n".join(lines) + "\n"


def render_latency_p99_report_csv(snapshot):
    """Render a latency-p99 snapshot as CSV, one row per endpoint.

    The p99 twin of `render_latency_p95_report_csv`. Columns:
    generated_at, endpoint, window_hours, p99_ms, checks,
    threshold_ms, overage_ms, alert, text. `window_hours` is the
    window the snapshot covers (the configured default, or the
    window the report was asked for); `p99_ms` is the windowed
    p99 over that window; `checks` is how many latency readings
    that p99 is based on — the snapshot row's own count, the
    same one the JSON export carries, so the two can never
    disagree — and it is 0, not empty, when no check ran in
    the window: unlike the p99, a count of 0 is itself the
    reading. `overage_ms` is how far the p99 sits
    above its threshold, rounded to one decimal like the
    dashboard's display, present only while the endpoint is
    alerting (like the SLA export's shortfall, which only exists
    for a breach); missing values (no data, no threshold) are
    empty fields. Rows are in the same alerting-first order as the
    text report, from the same shared snapshot, so the export
    can never disagree with it.
    """
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(["generated_at", "endpoint", "window_hours",
                     "p99_ms", "checks", "threshold_ms",
                     "overage_ms", "alert", "text"])
    generated = time.strftime(
        "%Y-%m-%d %H:%M:%S",
        time.localtime(snapshot["generated_at"]))
    for row in snapshot["endpoints"]:
        p99 = row["p99_ms"]
        threshold = row["threshold_ms"]
        writer.writerow([
            generated, row["name"],
            row.get("window_hours",
                    snapshot.get("window_hours", 24)),
            "" if p99 is None else p99,
            row.get("checks", 0),
            "" if threshold is None else threshold,
            ("" if not row["alert"]
             else round(p99 - threshold, 1)),
            str(row["alert"]).lower(),
            row["text"],
        ])
    return out.getvalue()


def latency_p99_report_payload(snapshot):
    """The JSON payload for a latency-p99 report: the generation
    time, the lookback window in hours, one object per endpoint
    (the full snapshot row), and the summary counts. The p99 twin
    of `latency_p95_report_payload`, so the `--latency-p99-format
    json` export and any later live endpoint built on it can
    never disagree."""
    return {
        "generated_at": snapshot["generated_at"],
        "window_hours": snapshot.get("window_hours", 24),
        "endpoints": snapshot["endpoints"],
        "summary": latency_p99_summary(snapshot),
    }


def render_latency_p99_report_json(snapshot):
    """Render a latency-p99 snapshot as JSON: the generation time,
    one object per endpoint (the full snapshot row), and the
    summary counts."""
    return json.dumps(latency_p99_report_payload(snapshot),
                      indent=2) + "\n"


def incidents_snapshot(history, endpoints, limit=5, name=None, now=None):
    """Recent incidents per endpoint as a JSON-ready dict, built
    from the same `History.recent_incidents()` the dashboard, the
    status API, and the static status page use, so every surface
    reports the same incidents.

    Returns {"generated_at": <epoch seconds>, "endpoints": [...]}
    where each endpoint row has "name", "incidents" — the
    endpoint's recent outages, newest first (at most `limit` per
    endpoint, 5 by default), each {"start", "end", "checks",
    "ongoing", "duration_s"}; an ongoing incident has "end"
    None and its duration runs to `now` (the current time when
    not given) — and "duration_histogram", those same incidents
    bucketed by duration into the 7 log-spaced buckets the
    `--incidents` text report prints, from
    `History.incident_duration_histogram()` with the same
    `limit`, so the histogram can never disagree with the
    incidents listed above it. All 7 buckets are always present
    even at 0, so an endpoint with no incidents gets all zeroes
    instead of an omitted field. With `name` given only that
    endpoint is listed; an unknown name raises ValueError.
    Endpoints with no incidents are listed with an empty list,
    so a consumer can always find every configured endpoint.
    """
    known = {ep["name"] for ep in endpoints}
    if name is not None and name not in known:
        raise ValueError(f"unknown endpoint: {name}")
    selected = ([ep for ep in endpoints if ep["name"] == name]
                if name is not None else endpoints)
    ref = time.time() if now is None else now
    out = []
    for ep in selected:
        out.append({
            "name": ep["name"],
            "incidents": history.recent_incidents(
                ep["name"], limit=limit, now=ref),
            "duration_histogram": history.incident_duration_histogram(
                ep["name"], limit=limit, now=ref),
        })
    return {"generated_at": ref, "endpoints": out}


def _prom_label(value):
    """Escape a label value for Prometheus exposition format."""
    return (str(value).replace("\\", "\\\\").replace('"', '\\"')
            .replace("\n", "\\n"))


def render_metrics(history, endpoints, now=None,
                   latency_p95_window_hours=24):
    """Prometheus text format for every endpoint.

    `now` pins the 24-hour / 7-day windows; it defaults to the
    current time. `latency_p95_window_hours` is the window the
    latency summary covers (24 hours by default — the configured
    default window, so the summary agrees with the dashboard's
    percentiles column and the p95-alert surfaces instead of
    always reading the last 24 hours). Five metric families:

    - ``healthcheck_up`` (gauge): 1 when the endpoint is currently
      UP, 0 when DOWN. An endpoint that was never checked, is
      currently SKIPPED, or is in maintenance has no current
      reading, so it is omitted — no data is not a 0. A failure
      below the flap threshold still shows UP, same as the
      dashboard.
    - ``healthcheck_maintenance`` (gauge): 1 when the endpoint's
      latest recorded round was a maintenance window (the check
      never ran — the same ``maintenance`` flag ``GET /api/status``
      reads as status MAINTENANCE), 0 when the latest round was
      anything else (up, down, skipped, or unconfirmed), so a
      scrape can tell an endpoint deliberately paused for maintenance — whose
      ``healthcheck_up`` series is omitted — from one that is
      skipped or simply has no reading, and a rule can suppress
      or annotate alerts during the window. Omitted when the
      endpoint was never checked — no data is not maintenance,
      and not an all-clear either.
    - ``healthcheck_skipped`` (gauge): 1 when the endpoint's
      latest recorded round was skipped because its
      ``depends_on`` dependency was not UP (the check never ran —
      the same ``skipped`` flag ``GET /api/status`` reads as
      status SKIPPED), 0 when the latest round was anything else
      (up, down, maintenance, or unconfirmed), so a scrape can
      tell an endpoint blocked on a dependency — whose
      ``healthcheck_up`` series is omitted — from one in
      maintenance or simply with no reading, and a rule can
      alert on the dependency instead of paging for every
      dependent behind it. Omitted when the endpoint was never
      checked — no data is not skipped, and not an all-clear
      either.
    - ``healthcheck_unconfirmed`` (gauge): 1 when the endpoint's
      latest recorded round was a failed check below the flap
      threshold (the check ran and failed, but the endpoint is
      not confirmed down yet — the same ``unconfirmed`` flag
      ``GET /api/status`` still reads as status UP), 0 when the
      latest round was anything else (up, confirmed down,
      skipped, or maintenance), so a scrape can tell an endpoint
      accumulating unconfirmed failures — whose
      ``healthcheck_up`` series still reads 1, exactly as for a
      genuinely healthy endpoint — from one that is really up,
      and a rule can warn before the threshold confirms it down.
      Omitted when the endpoint was never checked — no data is
      not unconfirmed, and not an all-clear either.
    - ``healthcheck_down_seconds`` (gauge): seconds the endpoint
      has been down, 0 when it is up. An endpoint that was never
      checked, is currently SKIPPED, or is in maintenance has no
      current reading, so it is omitted — no data is not a 0.
    - ``healthcheck_consecutive_failures`` (gauge): how many
      failed checks in a row the endpoint has right now, from
      ``History.consecutive_failures`` — the same run
      ``down_since`` starts from, so the gauge and the outage
      clock can never disagree. Always present, even at 0: a
      never-checked endpoint is 0, and a success resets the run
      to 0, so the series is safe to alert on (e.g. alert when it
      reaches the endpoint's ``alert_threshold`` — the flap
      threshold by default).
    - ``healthcheck_alert_threshold`` (gauge): the endpoint's
      effective ``alert_threshold`` itself — its own value when
      set, else the flap threshold in effect (3 by default),
      from the same fallback ``GET /api/status`` reads as
      ``alert_threshold``, so the gauge and the API can never
      disagree. Always present, like
      ``healthcheck_consecutive_failures`` beside it — the
      threshold is config, not a reading, so a never-checked
      endpoint still carries it — so a rule can compare the
      failure streak against it (e.g.
      ``healthcheck_consecutive_failures >=
      healthcheck_alert_threshold``) instead of hardcoding a
      copy of each endpoint's config.
    - ``healthcheck_uptime_ratio`` (gauge): share of checks that
      were up, all-time, plus ``_24h``, ``_7d``, and ``_30d``
      variants over the last 24 hours / 7 days / 30 days. Omitted
      when there is no counted data in that window — no data is
      not downtime. The ``_30d`` variant reads the same
      ``uptime_pct_window`` figure `GET /api/uptime` reports as
      ``uptime_30d_pct``, so the gauge and the API can never
      disagree.
    - ``healthcheck_downtime_seconds_24h`` / ``_7d`` / ``_30d``
      (gauges): total outage time in seconds inside the last 24
      hours / 7 days / 30 days. Always present, even at 0, so the
      series is safe to alert on (e.g. alert when the 30-day
      downtime passes a budget). Each reads the same
      ``downtime_seconds_window`` figure `GET /api/status`
      reports as ``downtime_24h_seconds`` / ``downtime_7d_seconds``
      / ``downtime_30d_seconds``, so the gauges and the API can
      never disagree — an outage that started before a window
      only counts the part inside it, and an ongoing outage
      accrues to the request time. A snapshot-backed history
      answers from the downtime aggregates it read back, as
      reported at scrape time.
    - ``healthcheck_latency_ms`` (summary): nearest-rank p50/p95/p99
      in ms over the endpoint's p95 window (its own
      `latency_p95_window_hours` when it sets one, else the
      configured default `latency_p95_window_hours`, 24 hours by
      default), plus ``_sum`` and ``_count``.
      Skipped and maintenance checks never ran and are excluded;
      failed checks count. Omitted when there are no recorded
      latencies in the window.
    - ``healthcheck_latency_p95_alert`` (gauge): 1 when the
      endpoint's windowed p95 exceeds its
      ``latency_p95_threshold_ms``, 0 when it is inside it — from
      the same ``endpoint_latency_p95_alert`` GET /api/status
      reads as ``latency_p95_alert``, over the same window, so
      the gauge and the API can never disagree. Omitted when the
      endpoint has no threshold or no recorded latencies in the
      window — no data is not a breach.
    - ``healthcheck_latency_p95_threshold_ms`` (gauge): the
      endpoint's ``latency_p95_threshold_ms`` itself — the
      threshold the alert gauge above is judged against, from
      the same config value ``GET /api/status`` reads as
      ``latency_p95_threshold_ms``, so the gauge and the API
      can never disagree. Omitted when the endpoint sets no
      threshold — there is no default to report — but present
      whenever one is configured, even with no recorded
      latencies in the window: the threshold is config, not a
      reading, like ``healthcheck_alert_threshold``, so a rule
      can compare the windowed p95 against it (e.g.
      ``healthcheck_latency_ms{quantile="0.95"} >
      healthcheck_latency_p95_threshold_ms``) instead of
      hardcoding a copy of each endpoint's config.
    - ``healthcheck_latency_p95_checks`` (gauge): how many
      latency readings the endpoint's windowed p95 is based
      on — the ``checks`` of the same
      ``endpoint_latency_p95_alert`` state the alert gauge
      above reads, over the same window (the endpoint's own
      ``latency_p95_window_hours`` when it sets one, else the
      configured default), so the gauge, the alert, and the
      latency-p95 snapshot row (``GET /api/latency-p95``, the
      JSON/CSV report, and the digest) can never disagree,
      and a scrape can tell a p95 backed by 10,000 checks
      from one that is just the slowest of three, or require
      a minimum sample size before trusting the p95 alert.
      Always present, threshold or not — unlike the p95 and
      its alert, a count of 0 is itself the reading (no check
      ran in the window, exactly as the snapshot's ``p95_ms``
      is null there), where ``healthcheck_latency_ms_count``
      is simply absent. Skipped and maintenance rounds ran
      no check and are excluded; a failed check ran, so it
      counts, inheriting ``History.latency_summary``'s rules.
    - ``healthcheck_latency_p99_alert`` (gauge): 1 when the
      endpoint's windowed p99 exceeds its
      ``latency_p99_threshold_ms``, 0 when it is inside it — from
      the same ``endpoint_latency_p99_alert`` GET /api/status
      reads as ``latency_p99_alert``, over the same window, so
      the gauge and the API can never disagree. Omitted when the
      endpoint has no threshold or no recorded latencies in the
      window — no data is not a breach.
    - ``healthcheck_latency_p99_threshold_ms`` (gauge): the
      endpoint's ``latency_p99_threshold_ms`` itself — the
      threshold the alert gauge above is judged against, from
      the same config value ``GET /api/status`` reads as
      ``latency_p99_threshold_ms``, so the gauge and the API
      can never disagree. Omitted when the endpoint sets no
      threshold — there is no default to report — but present
      whenever one is configured, even with no recorded
      latencies in the window: the threshold is config, not a
      reading, like ``healthcheck_latency_p95_threshold_ms``,
      so a rule can compare the windowed p99 against it (e.g.
      ``healthcheck_latency_ms{quantile="0.99"} >
      healthcheck_latency_p99_threshold_ms``) instead of
      hardcoding a copy of each endpoint's config.
    - ``healthcheck_latency_p99_checks`` (gauge): how many
      latency readings the endpoint's windowed p99 is based
      on — the ``checks`` of the same
      ``endpoint_latency_p99_alert`` state the alert gauge
      above reads, over the same window (the endpoint's own
      ``latency_p95_window_hours`` when it sets one, else the
      configured default — the p99 is judged over the p95
      window), so the gauge, the alert, and the
      latency-p99 snapshot row (``GET /api/latency-p99``, the
      JSON/CSV report, and the digest) can never disagree,
      and a scrape can tell a p99 backed by 10,000 checks
      from one that is just the slowest of three, or require
      a minimum sample size before trusting the p99 alert —
      the tail needs it most, since at small counts the p99
      is simply the slowest reading. Always present,
      threshold or not — unlike the p99 and its alert, a
      count of 0 is itself the reading (no check ran in the
      window, exactly as the snapshot's ``p99_ms`` is null
      there), where ``healthcheck_latency_ms_count`` is
      simply absent. Skipped and maintenance rounds ran no
      check and are excluded; a failed check ran, so it
      counts, inheriting ``History.latency_summary``'s rules.
    - ``healthcheck_latency_p95_window_hours`` (gauge): the
      window in hours the latency summary and both latency
      alert gauges above are judged over — the endpoint's own
      ``latency_p95_window_hours`` when it sets one, else the
      configured default (24 by default), resolved through the
      same ``endpoint_p95_window_hours`` helper ``GET
      /api/status`` reads as ``latency_p95_window_hours``, so
      the gauge and the API can never disagree. Always present,
      like ``healthcheck_alert_threshold`` — the window is
      config, not a reading, so a never-checked endpoint still
      carries it — so a scrape can see which window is in
      force instead of assuming the default.
    - ``healthcheck_sla_breach`` (gauge): 1 when the endpoint is
      below its ``sla_target`` in the current calendar month, 0
      when it meets it — from the same ``sla_report`` row
      ``GET /api/status`` reads as ``sla_breach`` (the month pinned
      by ``now``, like ``endpoint_sla_breach_text``), so the gauge
      and the API can never disagree. Omitted when the endpoint
      has no target or no counted checks this month — no data is
      not a breach.
    - ``healthcheck_sla_target`` (gauge): the endpoint's
      ``sla_target`` itself, as the configured percentage (99.9,
      not a 0-1 ratio) — the target the breach gauge above is
      judged against, from the same config value
      ``GET /api/status`` reads as ``sla_target``, so the gauge
      and the API can never disagree. Omitted when the endpoint
      sets no target — there is no default to report — but
      present whenever one is configured, even with no counted
      checks this month: the target is config, not a reading,
      like ``healthcheck_latency_p95_threshold_ms``, so a rule
      can compare the month's uptime against it instead of
      hardcoding a copy of each endpoint's config.
    - ``healthcheck_sla_shortfall_pct`` (gauge): how far short
      of its ``sla_target`` the endpoint fell in the current
      calendar month, in percentage points (9.9, not a 0-1
      ratio) — the ``shortfall_pct`` of the same ``sla_report``
      row ``GET /api/status`` reads as ``sla_shortfall_pct``
      (the month pinned by ``now``), so the gauge and the API
      can never disagree, and a rule can alert on the size of
      a breach (``healthcheck_sla_shortfall_pct > 1``), not
      just its existence. Present only while the endpoint is
      breaching: omitted when it meets its target, has no
      target, or has no counted checks this month, exactly as
      the API reports ``null`` there — meeting the target is
      not a 0 shortfall reading, and
      ``healthcheck_sla_breach`` (0 vs omitted) already tells
      met apart from no data.
    - ``healthcheck_sla_uptime_pct`` (gauge): the endpoint's
      uptime percentage in the current calendar month to date
      (90.0, not a 0-1 ratio) — the ``uptime_pct`` of the same
      ``sla_report`` row the breach, target, and shortfall
      gauges above read (the month pinned by ``now``), so the
      gauge and the SLA report can never disagree, and a
      scrape can graph month-to-date uptime directly against
      ``healthcheck_sla_target`` instead of reconstructing it
      from target minus shortfall (which only exists while
      breaching) or from the rolling-window
      ``healthcheck_uptime_ratio`` series, which judge a
      different window than the calendar month the SLA is
      judged on. Present whenever the month holds counted
      checks — breaching, meeting its target, or with no
      target at all, since the month's uptime is a reading
      either way — and omitted only with no counted checks
      this month: no data is not 0% uptime.
    - ``healthcheck_sla_checks`` (gauge): how many counted
      checks the current calendar month's uptime percentage
      is based on — the ``checks`` of the same ``sla_report``
      row the other SLA gauges read (the month pinned by
      ``now``), so the gauge and the SLA report can never
      disagree, and a scrape can tell a thin early-month
      ``healthcheck_sla_uptime_pct`` reading (a handful of
      checks) from a settled one instead of treating both
      alike. Always present, target or not — unlike the
      uptime percentage, a count of 0 is itself the reading
      (no counted checks yet this month, exactly as the
      report's ``checks`` is 0 there, not null), so a rule
      can require a minimum sample size before trusting the
      month's uptime.
    - ``healthcheck_sla_failed_checks`` (gauge): how many of
      the current calendar month's counted checks failed —
      the ``failed_checks`` of the same ``sla_report`` row
      the other SLA gauges read (the month pinned by
      ``now``), so the gauge and the SLA report can never
      disagree, and a scrape can size the month's failures
      directly (and pair it with ``healthcheck_sla_checks``
      for the exact split) instead of back-solving from the
      rounded ``healthcheck_sla_uptime_pct`` and the sample
      size, which loses the exact count once the month is
      large. Always present, target or not — a count of 0
      is itself the reading (no counted check failed yet
      this month, exactly as the report's ``failed_checks``
      is 0 there, not null), so a rule can alert on any
      failure this month without first checking whether
      the series exists.
    - ``healthcheck_sla_incidents`` (gauge): how many
      confirmed outages overlapped the current calendar
      month — the ``incidents`` of the same ``sla_report``
      row the other SLA gauges read (the month pinned by
      ``now``), so the gauge and the SLA report can never
      disagree, and a scrape can tell one long outage from
      many short ones this month instead of only seeing
      their combined failed checks in
      ``healthcheck_sla_failed_checks`` (or the whole
      recorded history in ``healthcheck_incidents_total``,
      which does not reset at the month the SLA is judged
      on). Always present, target or not — a count of 0 is
      itself the reading (no confirmed outage overlapped
      this month yet, exactly as the report's ``incidents``
      is 0 there, not null), so a rule can alert on any
      incident this month without first checking whether
      the series exists. An outage that began last month
      and recovered (or is still open) this month counts,
      because it overlapped the month; consecutive
      confirmed-down checks are one incident, and skipped,
      unconfirmed, and maintenance rounds neither start
      nor end one, inheriting ``sla_report``'s grouping.
    - ``healthcheck_sla_downtime_seconds`` (gauge): how
      much confirmed outage time fell inside the current
      calendar month, in seconds — the
      ``downtime_seconds`` of the same ``sla_report`` row
      the other SLA gauges read (the month pinned by
      ``now``), so the gauge and the SLA report can never
      disagree, and a scrape can size this month's
      downtime directly instead of only counting its
      incidents (``healthcheck_sla_incidents``) or reading
      the rolling-window ``healthcheck_downtime_seconds_*``
      series, which judge different windows than the
      calendar month the SLA is judged on. Always present,
      target or not — 0 is itself the reading (no outage
      time fell inside this month yet, exactly as the
      report's ``downtime_seconds`` is 0.0 there, not
      null), so a rule can alert on any downtime this
      month without first checking whether the series
      exists. An outage that began last month counts only
      its overlap with this month, and one still open
      accrues to the month's end, inheriting
      ``sla_report``'s clipping; skipped, unconfirmed, and
      maintenance rounds neither start nor end an outage.
    - ``healthcheck_sla_latency_p50_ms`` (gauge): the median
      (nearest-rank p50) check latency in ms over the checks
      that ran in the current calendar month — the ``p50``
      of the ``latency`` in the same ``sla_report`` row the
      other SLA gauges read (the month pinned by ``now``),
      so the gauge and the SLA report can never disagree,
      and a scrape can graph month-to-date latency on the
      calendar month the SLA is judged on instead of only
      the rolling-window latency series, which judge
      different windows. Present whenever a check ran this
      month — target or not, and whether the checks passed
      or failed, since a failed check still ran — and
      omitted when none ran (no entries, or only skipped
      and maintenance rounds, exactly as the report's
      ``latency`` is None there): no reading is not a 0ms
      median. Unconfirmed failures ran, so their latency
      counts here even though they do not count toward
      uptime, inheriting ``monthly_detail``'s rules.
    - ``healthcheck_sla_latency_p95_ms`` (gauge): the
      nearest-rank p95 check latency in ms over the checks
      that ran in the current calendar month — the ``p95``
      of the ``latency`` in the same ``sla_report`` row the
      other SLA gauges read (the month pinned by ``now``),
      so the gauge and the SLA report can never disagree,
      and a scrape can graph month-to-date tail latency on
      the calendar month the SLA is judged on instead of
      only the median in ``healthcheck_sla_latency_p50_ms``
      or the rolling-window latency series, which judge
      different windows. Present whenever a check ran this
      month — target or not, and whether the checks passed
      or failed, since a failed check still ran — and
      omitted when none ran (no entries, or only skipped
      and maintenance rounds, exactly as the report's
      ``latency`` is None there): no reading is not a 0ms
      p95. Unconfirmed failures ran, so their latency
      counts here even though they do not count toward
      uptime, inheriting ``monthly_detail``'s rules.
    - ``healthcheck_sla_latency_p99_ms`` (gauge): the
      nearest-rank p99 check latency in ms over the checks
      that ran in the current calendar month — the ``p99``
      of the ``latency`` in the same ``sla_report`` row the
      other SLA gauges read (the month pinned by ``now``),
      so the gauge and the SLA report can never disagree,
      and a scrape can graph month-to-date extreme tail
      latency on the calendar month the SLA is judged on
      instead of only the p95 in
      ``healthcheck_sla_latency_p95_ms`` or the
      rolling-window latency series, which judge different
      windows. Present whenever a check ran this month —
      target or not, and whether the checks passed or
      failed, since a failed check still ran — and omitted
      when none ran (no entries, or only skipped and
      maintenance rounds, exactly as the report's
      ``latency`` is None there): no reading is not a 0ms
      p99. Unconfirmed failures ran, so their latency
      counts here even though they do not count toward
      uptime, inheriting ``monthly_detail``'s rules.
    - ``healthcheck_sla_latency_checks`` (gauge): how many
      latency readings the current calendar month's
      ``healthcheck_sla_latency_p50_ms`` / ``_p95_ms`` /
      ``_p99_ms`` percentiles are based on — the ``checks``
      of the ``latency`` in the same ``sla_report`` row the
      other SLA gauges read (the month pinned by ``now``),
      so the gauge and the SLA report can never disagree,
      and a scrape can tell a p99 backed by 10,000 checks
      from one that is just the slowest of three, or
      require a minimum sample size before trusting the
      month's percentiles. Always present, target or not —
      unlike the percentiles, a count of 0 is itself the
      reading (no check ran this month, exactly as the
      report's ``latency`` is None there). It is not
      ``healthcheck_sla_checks``: that counts only the
      checks that count toward uptime, while this counts
      every check that ran, so unconfirmed failures are in
      this count even though they are not in that one;
      skipped and maintenance rounds ran no check and are
      in neither, inheriting ``monthly_detail``'s rules.
    - ``healthcheck_max_latency_ms`` (gauge): the endpoint's
      ``max_latency_ms`` latency budget itself — the slowest a
      single check may answer before it counts as DOWN, from
      the same config value ``GET /api/status`` reads as
      ``max_latency_ms``, so the gauge and the API can never
      disagree (a snapshot-backed history falls back to the
      budget it read back). Omitted when the endpoint sets no
      budget — there is no default to report — but present
      whenever one is configured, even with no recorded latencies: the
      budget is config, not a reading, like
      ``healthcheck_latency_p95_threshold_ms``, so a rule can
      compare a latency series against it instead of
      hardcoding a copy of each endpoint's config. It is a
      per-check budget, not a windowed percentile: the p95/p99
      threshold gauges beside it judge the window, this one
      judges each check.
    - ``healthcheck_alert_cooldown_seconds`` (gauge): the
      endpoint's ``alert_cooldown_s`` re-page cooldown itself —
      the seconds between pages while an outage stays DOWN,
      from the same config value ``GET /api/status`` reads as
      ``alert_cooldown_s`` (its own, else the config's global
      one, already resolved onto the endpoint), so the gauge
      and the API can never disagree. Omitted when no cooldown
      is configured — there is no default to report, and no
      cooldown means one page per outage — but present whenever
      one is configured, even with no checks recorded: the
      cooldown is config, not a reading, like
      ``healthcheck_max_latency_ms``, so a scrape can see the
      re-page cadence in force instead of hardcoding a copy of
      each endpoint's config. It names the configured spacing
      only, not the countdown to the next page — that is
      ``alert_cooldown_remaining_s`` in the API, a reading that
      moves with the clock.
    - ``healthcheck_check_interval_seconds`` (gauge): the
      endpoint's own ``check_interval_s`` itself — the seconds
      between checks of that endpoint when it runs on its own
      cadence instead of the global ``interval_seconds``, from
      the same config value ``GET /api/status`` reads as
      ``check_interval_s``, so the gauge and the API can never
      disagree. Omitted when the endpoint sets no interval of
      its own — it then uses the global interval, which
      ``render_metrics`` is not given, exactly as the API
      reports ``null`` there — but present whenever one is
      configured, even with no checks recorded: the interval
      is config, not a reading, like
      ``healthcheck_alert_cooldown_seconds``, so a scrape can
      see which endpoints run off-cadence and how often
      instead of hardcoding a copy of each endpoint's config.
      It names the configured spacing only, not when the next
      check is due.
    - ``healthcheck_expect_status`` (gauge): the endpoint's
      ``expect_status`` itself — the exact HTTP status code a
      check must return before it counts as UP, from the same
      config value ``GET /api/status`` reads as
      ``expect_status``, so the gauge and the API can never
      disagree. Omitted when the endpoint sets no expected
      status — it then accepts any 2xx/3xx, so there is no
      single code to report, exactly as the API reports
      ``null`` there (and for TCP endpoints, which have no
      HTTP status at all) — but present whenever one is
      configured, even with no checks recorded: the expected
      code is config, not a reading, like
      ``healthcheck_check_interval_seconds``, so a scrape can
      see which endpoints assert on an exact code (e.g. 204)
      instead of hardcoding a copy of each endpoint's config.
      It names the expected code only, not the code the last
      check actually returned — that is
      ``healthcheck_status_code`` below.
    - ``healthcheck_status_code`` (gauge): the actual HTTP
      status code the most recent check returned, from the
      same history entry ``GET /api/status`` reads as
      ``status_code``, so the gauge and the API can never
      disagree — and a rule can compare it against
      ``healthcheck_expect_status`` above in Prometheus alone.
      Unlike the expected code it is a reading, not config:
      omitted when the latest entry carries no code — never
      checked, a TCP endpoint, a check that never got a
      response (connection error, timeout), or a skipped /
      maintenance round, which never ran — exactly as the API
      reports ``null`` there, since no data is not a status.
      A failed check that did get a response (e.g. 500, or a
      code that mismatched ``expect_status``) still reports
      that code.
    - ``healthcheck_checks_total`` (counter): total checks that ran,
      split by ``result="success"`` / ``"failure"``. Skipped and
      maintenance checks never ran and are not counted; an
      unconfirmed failure counts as a failure, since the check did
      fail. Both series are always present, even at 0.
    - ``healthcheck_incidents_total`` (counter): total recorded
      incidents (runs of consecutive confirmed-down checks) for
      the endpoint, from the same ``History.incidents_total()``
      grouping the incident lists use, so the counter and the
      lists can never disagree. Always present, even at 0; the
      bounded history can truncate a very long past, so it counts
      the incidents still recorded. A snapshot-backed history
      answers from the incident list it read back — exact below
      the payload's cap of 5, omitted at the cap, where the
      total past it is unknown rather than an invented 5.
    - ``healthcheck_retries_total`` (counter): total retries
      spent on the endpoint's recorded checks, from the same
      ``History.retries_total()`` ``GET /api/status`` reads as
      ``retries_total``, so the counter and the API can never
      disagree — a flapping endpoint's blips (first attempt
      failed, retry recovered, check recorded UP) stay visible
      to a scrape and a rule can rate() it to warn on rising
      flakiness before it confirms down. Always present, even
      at 0, like ``healthcheck_checks_total`` beside it: a
      never-checked endpoint is 0, so the series is safe to
      alert on (a snapshot-backed history carries the total it
      read back, and omits the series when its snapshot does
      not report one readably — unknown is never an invented
      0, exactly as the API reports ``null`` there). The
      bounded history can truncate a very long past, so it
      counts the retries still recorded.
    - ``healthcheck_last_checked_timestamp_seconds`` (gauge):
      epoch seconds when the endpoint's most recent recorded
      round ran, from the same history entry ``GET /api/status``
      reads as ``last_checked_at``, so the gauge and the API can
      never disagree — a rule can alert on
      ``time() - healthcheck_last_checked_timestamp_seconds``
      growing past a few check intervals, catching a monitor
      that stopped checking an endpoint while its last reading
      still shows UP. Present for every recorded round,
      skipped and maintenance included, exactly as the API
      reports ``last_checked_at`` for them (the round was
      recorded even though the check itself never ran);
      omitted only when the endpoint was never checked, exactly
      as the API reports ``null`` there — no data is not a
      timestamp, and a 0 would read as checked in 1970.
    - ``healthcheck_retries`` (gauge): retries spent on the
      endpoint's most recent recorded check — 1 when a
      first-attempt failure was retried (whether the retry
      recovered, recording UP, or failed too, recording DOWN),
      0 when the first attempt decided it — from the same
      history entry ``GET /api/status`` reads as ``retries``,
      so the gauge and the API can never disagree, and a
      scrape can see whether the latest check only passed on
      its retry while ``healthcheck_up`` still reads 1. It is
      the latest check only, not the running sum — that is
      ``healthcheck_retries_total`` above. Present for every
      recorded round, skipped and maintenance included (0:
      no check ran, so no retry was spent), exactly as the API
      reports ``retries`` for them; omitted when the
      endpoint was never checked or a snapshot does not report
      retries readably, exactly as the API reports
      ``null`` there — no data is not a clean first attempt.
      Entries recorded before retries existed carry no key and
      read as 0, like everywhere else retries are read.
    - ``healthcheck_retry_on_failure`` (gauge): 1 when a failed
      check of the endpoint is retried once before it counts, 0
      when retries are disabled for it — the endpoint's effective
      ``retry_on_failure`` (its own setting over the config's
      global one over the default on, with
      ``--no-retry-on-failure`` winning, resolved onto the
      endpoint at startup and on reload; a snapshot-backed
      history falls back to the effective setting it read
      back), from the same config value ``GET /api/status``
      reads as ``retry_on_failure``, so the gauge and the API
      can never disagree. Always present, even with no checks
      recorded: it is config, not
      a reading, like ``healthcheck_alert_threshold``, and there
      is a default to report — so a scrape can tell a clean
      ``healthcheck_retries`` 0 (first attempt passed, retries
      armed) from a disabled one (no retry was ever going to
      run) instead of hardcoding a copy of each endpoint's
      config.
    - ``healthcheck_depends_on`` (info-style gauge): 1 with a
      ``depends_on`` label naming the endpoint that must be UP
      for this one to be checked at all — the same config value
      ``GET /api/status`` reads as ``depends_on`` (a
      snapshot-backed history falls back to the dependency it
      read back), so the gauge and the API can never disagree,
      and a scrape seeing
      ``healthcheck_skipped`` 1 can tell which dependency to
      blame (and join against that dependency's own series)
      instead of hardcoding a copy of each endpoint's config.
      Present whenever a dependency is configured, even with no
      checks recorded, since it is config, not a reading;
      omitted when the endpoint declares none, exactly as the
      API reports ``null`` there — there is no dependency to
      name, and an empty label would read as one.
    - ``healthcheck_method`` (info-style gauge): 1 with a
      ``method`` label naming the HTTP method the endpoint is
      checked with (HEAD, POST, ...) — the same config value
      ``GET /api/status`` reads as ``method``, so the gauge
      and the API can never disagree, and a scrape can tell a
      HEAD check (no body ever read) from a GET one instead
      of hardcoding a copy of each endpoint's config.
      Present whenever a method is configured, even with no
      checks recorded, since it is config, not a reading;
      omitted when none is set, exactly as the API reports
      ``null`` there — the endpoint then uses the default
      GET, and TCP endpoints have no method at all, so an
      invented ``method="GET"`` label would claim a setting
      nobody configured (an explicitly configured GET does
      render, as the API reports it).
    - ``healthcheck_headers`` (info-style gauge): 1 per extra
      request header the endpoint's checks send, with a
      ``header`` label naming it — one series per header name,
      sorted — the same names ``GET /api/status`` reads as
      ``headers``, so the gauge and the API can never disagree,
      and a scrape can tell an authenticated check (an
      ``Authorization`` or ``X-Api-Key`` header) from a bare one
      instead of hardcoding a copy of each endpoint's config.
      Only names are ever emitted, never values: a header value
      is often a secret, so it must not reach a scrape any more
      than it reaches the dashboard or the API. Present whenever
      headers are configured, even with no checks recorded,
      since it is config, not a reading; omitted when the
      endpoint sends none, exactly as the API reports ``null``
      there — there is no header to name, and an empty label
      would read as one.
    - ``healthcheck_type`` (info-style gauge): 1 with a ``type``
      label naming how the endpoint is checked — ``http`` or
      ``tcp`` — the same value ``GET /api/status`` reads as
      ``type``, so the gauge and the API can never disagree,
      and a scrape can tell a bare TCP connect from an HTTP
      check (and group or join series by check kind) instead
      of hardcoding a copy of each endpoint's config. Present
      even with no checks recorded, since it is config, not a
      reading; an endpoint that sets no type reads as ``http``,
      exactly as the checker dispatches it. Omitted only for a
      type the checker would reject as unknown, exactly as the
      API reports ``null`` there — an arbitrary config string
      is never echoed into a label. Only the kind is emitted,
      never the URL, host, or port it is checked at.
    - ``healthcheck_maintenance_windows`` (gauge): how many
      recurring maintenance windows the endpoint declares —
      the length of the same ``maintenance_windows`` list
      ``GET /api/status`` reports (a snapshot-backed history
      falls back to the windows it read back), so the gauge and
      the API can never disagree, and a scrape can tell an
      endpoint with a weekly window (where a missing check is planned)
      from one with none instead of hardcoding a copy of each
      endpoint's config; ``healthcheck_maintenance`` alone
      only says whether the latest round fell in a window.
      Always present, even with no checks recorded and even
      when the count is 0, since it is config, not a reading,
      and 0 is the true count exactly as the API reports
      ``[]`` there. Omitted only for a non-list value, which
      config load rejects. Only the count is emitted, never
      the days or times — those say when an endpoint is left
      unchecked, and a scrape does not need them.
    - ``healthcheck_webhook`` (gauge): 1 when the endpoint
      declares its own ``webhook`` URL, so its alerts page
      that channel instead of the global ``webhook_url`` (the
      same routing ``endpoint_webhooks`` builds), 0 when it
      declares none and falls back to the global URL when one
      is configured, or to log lines only when none is — so
      a scrape can tell where an endpoint's alerts are routed
      instead of hardcoding a copy of each endpoint's config.
      Always present, even with no checks recorded and even
      when the value is 0, since it is config, not a reading,
      and 0 is the true routing exactly as an absent
      ``webhook`` key configures it. Omitted only for a value
      config load rejects (not a non-empty http(s) string),
      which is never reported as paging anywhere. Only the
      presence is emitted, never the URL, host, path, or any
      token in it — a webhook URL often carries a secret, so
      it must not reach a scrape any more than it reaches
      the dashboard or the API, neither of which shows it.
    - ``healthcheck_expect_body`` (gauge): 1 when the endpoint
      asserts on its response body — a non-empty
      ``expect_body`` substring or ``expect_body_regex``
      pattern, either of which makes a 200 serving the wrong
      body count as DOWN — 0 when it declares neither and the
      check judges the status alone (TCP endpoints read 0
      too), or only an empty substring/pattern, which every
      body satisfies. Always present, even with no checks
      recorded and even when the value is 0, since it is
      config, not a reading. Omitted only for a declaration
      config load rejects (a non-string value, a regex that
      does not compile, either key on a non-http endpoint, or
      either key beside a HEAD method), which is never
      reported as body-checked. Only the presence is emitted,
      never the substring or the pattern — either can carry
      a token or other secret, so neither must reach a scrape
      any more than it reaches the dashboard or the API.
    - ``healthcheck_down_since_timestamp_seconds`` (gauge):
      epoch seconds when the endpoint's current outage began —
      the first failed check in the current run, unconfirmed
      failures included, from the same ``History.down_since()``
      ``GET /api/status`` reads as ``down_since``, so the gauge
      and the API can never disagree. A scrape can age the
      outage as ``time() -
      healthcheck_down_since_timestamp_seconds`` and alert on
      outages older than a threshold, where
      ``healthcheck_down_seconds`` alone only gives the age at
      scrape time and ``healthcheck_consecutive_failures``
      counts rounds, not time. Present only while an outage is
      in progress; omitted when the endpoint is up, was never
      checked, or its latest round was skipped or in
      maintenance, exactly as the API reports ``null`` there —
      no outage is not a timestamp, and a 0 would read as down
      since 1970.
    - ``healthcheck_cert_expiry_days`` (gauge): whole days until
      the endpoint's TLS certificate expires (negative when
      expired). Omitted for endpoints with no recorded expiry —
      plain http / tcp, never checked, or a check that could not
      read the peer certificate — no data is not an expiry.
    - ``healthcheck_cert_expiry_warning`` (gauge): 1 when the
      endpoint's TLS certificate expires within its
      ``cert_expiry_warn_days`` window (30 by default; an
      already-expired certificate counts), 0 when it is outside
      it — from the same ``cert_expiring_soon`` GET /api/status
      reads as ``cert_expiry_warning``, with the same per-endpoint
      window, so the gauge and the API can never disagree.
      Omitted when no expiry was recorded — no data is not a
      warning (and not an all-clear either).
    - ``healthcheck_cert_expiry_warn_days`` (gauge): the
      endpoint's ``cert_expiry_warn_days`` window itself (30 by
      default) — the threshold the warning gauge above is judged
      against, so a scrape can see (and a rule can compare
      ``healthcheck_cert_expiry_days`` against) the window
      actually in force instead of assuming the default.
      Omitted when no expiry was recorded, same as the days and
      warning gauges beside it — a threshold for a certificate
      the monitor has never read is not a reading.
    - ``healthcheck_cert_expiry_timestamp_seconds`` (gauge):
      epoch seconds when the endpoint's TLS certificate expires
      — from the same ``History.cert_expiry()`` GET /api/status
      reads as ``cert_expires_at``, so the gauge and the API can
      never disagree. A scrape can alert on an absolute expiry
      date (``healthcheck_cert_expiry_timestamp_seconds - time()
      < 7 * 86400``) or show the exact lapse moment, where
      ``healthcheck_cert_expiry_days`` alone only gives whole
      days remaining at scrape time. Omitted when no expiry was
      recorded — plain http / tcp, never checked, or a check
      that could not read the peer certificate — exactly as the
      API reports ``null`` there; no data is not an expiry, and
      a 0 would read as expired in 1970.
    """
    lines = []
    lines.append("# HELP healthcheck_up Whether the endpoint is "
                 "currently up (1) or down (0).")
    lines.append("# TYPE healthcheck_up gauge")
    for ep in endpoints:
        cur = history.current(ep["name"])
        if cur is None or cur.get("skipped", False) \
                or cur.get("maintenance", False):
            continue
        up = 1 if (cur["ok"] or cur.get("unconfirmed", False)) else 0
        lines.append(f'healthcheck_up{{name="{_prom_label(ep["name"])}"}} {up}')
    lines.append("# HELP healthcheck_maintenance Whether the endpoint's "
                 "latest round was a maintenance window (1) or not (0).")
    lines.append("# TYPE healthcheck_maintenance gauge")
    for ep in endpoints:
        cur = history.current(ep["name"])
        if cur is None:
            continue
        lines.append(
            f'healthcheck_maintenance'
            f'{{name="{_prom_label(ep["name"])}"}} '
            f"{1 if cur.get('maintenance', False) else 0}")
    lines.append("# HELP healthcheck_skipped Whether the endpoint's "
                 "latest round was skipped because its dependency "
                 "was not up (1) or not (0).")
    lines.append("# TYPE healthcheck_skipped gauge")
    for ep in endpoints:
        cur = history.current(ep["name"])
        if cur is None:
            continue
        lines.append(
            f'healthcheck_skipped'
            f'{{name="{_prom_label(ep["name"])}"}} '
            f"{1 if cur.get('skipped', False) else 0}")
    lines.append("# HELP healthcheck_unconfirmed Whether the "
                 "endpoint's latest round was a failed check below "
                 "the flap threshold, not yet confirmed down (1) "
                 "or not (0).")
    lines.append("# TYPE healthcheck_unconfirmed gauge")
    for ep in endpoints:
        cur = history.current(ep["name"])
        if cur is None:
            continue
        lines.append(
            f'healthcheck_unconfirmed'
            f'{{name="{_prom_label(ep["name"])}"}} '
            f"{1 if cur.get('unconfirmed', False) else 0}")
    lines.append("# HELP healthcheck_down_seconds Seconds the endpoint "
                 "has been down (0 when up).")
    lines.append("# TYPE healthcheck_down_seconds gauge")
    ref = time.time() if now is None else now
    for ep in endpoints:
        cur = history.current(ep["name"])
        if cur is None or cur.get("skipped", False) \
                or cur.get("maintenance", False):
            continue
        since = history.down_since(ep["name"])
        down = 0 if since is None else max(0, int(ref - since))
        lines.append(
            f'healthcheck_down_seconds{{name="{_prom_label(ep["name"])}"}} '
            f"{down}")
    lines.append("# HELP healthcheck_consecutive_failures Consecutive "
                 "failed checks in a row right now (0 when up or "
                 "never checked).")
    lines.append("# TYPE healthcheck_consecutive_failures gauge")
    for ep in endpoints:
        lines.append(
            f'healthcheck_consecutive_failures'
            f'{{name="{_prom_label(ep["name"])}"}} '
            f"{history.consecutive_failures(ep['name'])}")
    lines.append("# HELP healthcheck_alert_threshold Consecutive "
                 "failed checks at which the endpoint's down alert "
                 "fires (its alert_threshold, the flap threshold "
                 "by default).")
    lines.append("# TYPE healthcheck_alert_threshold gauge")
    for ep in endpoints:
        threshold = ep.get("alert_threshold")
        if threshold is None:
            threshold = DEFAULT_THRESHOLD
        lines.append(
            f'healthcheck_alert_threshold'
            f'{{name="{_prom_label(ep["name"])}"}} {threshold}')
    lines.append("# HELP healthcheck_cert_expiry_days Days until the "
                 "endpoint's TLS certificate expires (negative when "
                 "expired).")
    lines.append("# TYPE healthcheck_cert_expiry_days gauge")
    for ep in endpoints:
        expires_at = history.cert_expiry(ep["name"])
        days = cert_expiry_days(expires_at, now=now)
        if days is None:
            continue
        lines.append(
            f'healthcheck_cert_expiry_days'
            f'{{name="{_prom_label(ep["name"])}"}} {days}')
    lines.append("# HELP healthcheck_cert_expiry_warning Whether the "
                 "endpoint's TLS certificate expires within its "
                 "cert_expiry_warn_days window (1) or outside it (0).")
    lines.append("# TYPE healthcheck_cert_expiry_warning gauge")
    for ep in endpoints:
        expires_at = history.cert_expiry(ep["name"])
        if expires_at is None:
            continue
        warn_days = ep.get("cert_expiry_warn_days")
        if warn_days is None:
            warn_days = DEFAULT_CERT_EXPIRY_WARN_DAYS
        warning = cert_expiring_soon(expires_at, warn_days, now=ref)
        lines.append(
            f'healthcheck_cert_expiry_warning'
            f'{{name="{_prom_label(ep["name"])}"}} '
            f"{1 if warning else 0}")
    lines.append("# HELP healthcheck_cert_expiry_warn_days Days before "
                 "expiry at which the endpoint's TLS certificate "
                 "starts warning (its cert_expiry_warn_days window).")
    lines.append("# TYPE healthcheck_cert_expiry_warn_days gauge")
    for ep in endpoints:
        if history.cert_expiry(ep["name"]) is None:
            continue
        warn_days = ep.get("cert_expiry_warn_days")
        if warn_days is None:
            warn_days = DEFAULT_CERT_EXPIRY_WARN_DAYS
        lines.append(
            f'healthcheck_cert_expiry_warn_days'
            f'{{name="{_prom_label(ep["name"])}"}} {warn_days}')
    lines.append("# HELP healthcheck_uptime_ratio Share of checks that "
                 "were up (all-time).")
    lines.append("# TYPE healthcheck_uptime_ratio gauge")
    for ep in endpoints:
        pct = history.uptime_pct(ep["name"])
        if pct is not None:
            lines.append(
                f'healthcheck_uptime_ratio{{name="{_prom_label(ep["name"])}"}} '
                f"{pct / 100.0}")
    for window, suffix in ((24 * 3600, "24h"), (7 * 24 * 3600, "7d"),
                           (30 * 24 * 3600, "30d")):
        lines.append(f"# HELP healthcheck_uptime_ratio_{suffix} Share of "
                     f"checks that were up over the last {suffix}.")
        lines.append(f"# TYPE healthcheck_uptime_ratio_{suffix} gauge")
        for ep in endpoints:
            pct = history.uptime_pct_window(ep["name"], window, now=now)
            if pct is not None:
                lines.append(
                    f'healthcheck_uptime_ratio_{suffix}'
                    f'{{name="{_prom_label(ep["name"])}"}} {pct / 100.0}')
    for window, suffix in ((24 * 3600, "24h"), (7 * 24 * 3600, "7d"),
                           (30 * 24 * 3600, "30d")):
        lines.append(f"# HELP healthcheck_downtime_seconds_{suffix} "
                     f"Total outage time in seconds over the last "
                     f"{suffix}.")
        lines.append(f"# TYPE healthcheck_downtime_seconds_{suffix} gauge")
        for ep in endpoints:
            downtime = history.downtime_seconds_window(ep["name"], window,
                                                       now=now)
            lines.append(
                f'healthcheck_downtime_seconds_{suffix}'
                f'{{name="{_prom_label(ep["name"])}"}} {downtime}')
    lines.append("# HELP healthcheck_latency_ms Check latency in ms "
                 "over the endpoint's p95 window (the configured "
                 f"default, {latency_p95_window_hours:g} hours, unless "
                 "the endpoint sets its own "
                 "latency_p95_window_hours).")
    lines.append("# TYPE healthcheck_latency_ms summary")
    for ep in endpoints:
        ep_window = endpoint_p95_window_hours(
            ep, latency_p95_window_hours, history=history)
        summary = history.latency_summary(
            ep["name"], seconds=ep_window * 3600, now=now)
        if summary is None:
            continue
        name = _prom_label(ep["name"])
        lines.append(
            f'healthcheck_latency_ms{{quantile="0.5",name="{name}"}} '
            f"{summary['p50']}")
        lines.append(
            f'healthcheck_latency_ms{{quantile="0.95",name="{name}"}} '
            f"{summary['p95']}")
        lines.append(
            f'healthcheck_latency_ms{{quantile="0.99",name="{name}"}} '
            f"{summary['p99']}")
        lines.append(f'healthcheck_latency_ms_sum{{name="{name}"}} '
                     f"{summary['sum']}")
        lines.append(f'healthcheck_latency_ms_count{{name="{name}"}} '
                     f"{summary['count']}")
    lines.append("# HELP healthcheck_latency_p95_alert Whether the "
                 "endpoint's windowed p95 latency exceeds its "
                 "latency_p95_threshold_ms (1) or is inside it (0), "
                 "over the endpoint's p95 window (the configured "
                 f"default, {latency_p95_window_hours:g} hours, unless "
                 "the endpoint sets its own "
                 "latency_p95_window_hours).")
    lines.append("# TYPE healthcheck_latency_p95_alert gauge")
    for ep in endpoints:
        ep_window = endpoint_p95_window_hours(
            ep, latency_p95_window_hours, history=history)
        state = endpoint_latency_p95_alert(
            history, ep, now=now, window_hours=ep_window)
        if state["threshold_ms"] is None or state["p95_ms"] is None:
            continue
        name = _prom_label(ep["name"])
        lines.append(
            f'healthcheck_latency_p95_alert{{name="{name}"}} '
            f"{1 if state['alert'] else 0}")
    lines.append("# HELP healthcheck_latency_p95_threshold_ms "
                 "Windowed p95 latency in ms above which the "
                 "endpoint's latency p95 alert fires (its "
                 "latency_p95_threshold_ms).")
    lines.append("# TYPE healthcheck_latency_p95_threshold_ms gauge")
    for ep in endpoints:
        threshold = ep.get("latency_p95_threshold_ms")
        if threshold is None:
            continue
        lines.append(
            f'healthcheck_latency_p95_threshold_ms'
            f'{{name="{_prom_label(ep["name"])}"}} {threshold}')
    lines.append("# HELP healthcheck_latency_p95_checks Latency "
                 "readings the endpoint's windowed p95 latency is "
                 "based on, over the endpoint's p95 window (the "
                 "configured "
                 f"default, {latency_p95_window_hours:g} hours, unless "
                 "the endpoint sets its own "
                 "latency_p95_window_hours; 0 when none ran).")
    lines.append("# TYPE healthcheck_latency_p95_checks gauge")
    for ep in endpoints:
        ep_window = endpoint_p95_window_hours(
            ep, latency_p95_window_hours, history=history)
        state = endpoint_latency_p95_alert(
            history, ep, now=now, window_hours=ep_window)
        lines.append(
            f'healthcheck_latency_p95_checks'
            f'{{name="{_prom_label(ep["name"])}"}} '
            f"{state['checks']}")
    lines.append("# HELP healthcheck_latency_p99_alert Whether the "
                 "endpoint's windowed p99 latency exceeds its "
                 "latency_p99_threshold_ms (1) or is inside it (0), "
                 "over the endpoint's p95 window (the configured "
                 f"default, {latency_p95_window_hours:g} hours, unless "
                 "the endpoint sets its own "
                 "latency_p95_window_hours).")
    lines.append("# TYPE healthcheck_latency_p99_alert gauge")
    for ep in endpoints:
        ep_window = endpoint_p95_window_hours(
            ep, latency_p95_window_hours, history=history)
        state = endpoint_latency_p99_alert(
            history, ep, now=now, window_hours=ep_window)
        if state["threshold_ms"] is None or state["p99_ms"] is None:
            continue
        name = _prom_label(ep["name"])
        lines.append(
            f'healthcheck_latency_p99_alert{{name="{name}"}} '
            f"{1 if state['alert'] else 0}")
    lines.append("# HELP healthcheck_latency_p99_threshold_ms "
                 "Windowed p99 latency in ms above which the "
                 "endpoint's latency p99 alert fires (its "
                 "latency_p99_threshold_ms).")
    lines.append("# TYPE healthcheck_latency_p99_threshold_ms gauge")
    for ep in endpoints:
        threshold = ep.get("latency_p99_threshold_ms")
        if threshold is None:
            continue
        lines.append(
            f'healthcheck_latency_p99_threshold_ms'
            f'{{name="{_prom_label(ep["name"])}"}} {threshold}')
    lines.append("# HELP healthcheck_latency_p99_checks Latency "
                 "readings the endpoint's windowed p99 latency is "
                 "based on, over the endpoint's p95 window (the "
                 "configured "
                 f"default, {latency_p95_window_hours:g} hours, unless "
                 "the endpoint sets its own "
                 "latency_p95_window_hours; 0 when none ran).")
    lines.append("# TYPE healthcheck_latency_p99_checks gauge")
    for ep in endpoints:
        ep_window = endpoint_p95_window_hours(
            ep, latency_p95_window_hours, history=history)
        state = endpoint_latency_p99_alert(
            history, ep, now=now, window_hours=ep_window)
        lines.append(
            f'healthcheck_latency_p99_checks'
            f'{{name="{_prom_label(ep["name"])}"}} '
            f"{state['checks']}")
    lines.append("# HELP healthcheck_latency_p95_window_hours "
                 "Lookback window in hours the endpoint's latency "
                 "summary and p95/p99 alerts are judged over (its "
                 "latency_p95_window_hours, the configured "
                 "default otherwise).")
    lines.append("# TYPE healthcheck_latency_p95_window_hours gauge")
    for ep in endpoints:
        window = endpoint_p95_window_hours(
            ep, latency_p95_window_hours, history=history)
        lines.append(
            f'healthcheck_latency_p95_window_hours'
            f'{{name="{_prom_label(ep["name"])}"}} {window}')
    lines.append("# HELP healthcheck_sla_breach Whether the "
                 "endpoint is below its sla_target in the current "
                 "calendar month (1) or meets it (0).")
    lines.append("# TYPE healthcheck_sla_breach gauge")
    current = time.localtime(ref)
    sla_rows = {row["name"]: row for row in sla_report(
        history, endpoints, current.tm_year, current.tm_mon)}
    for ep in endpoints:
        met = sla_rows.get(ep["name"], {}).get("met")
        if met is None:
            continue
        name = _prom_label(ep["name"])
        lines.append(
            f'healthcheck_sla_breach{{name="{name}"}} '
            f"{0 if met else 1}")
    lines.append("# HELP healthcheck_sla_target Uptime percentage "
                 "the endpoint must meet in a calendar month (its "
                 "sla_target).")
    lines.append("# TYPE healthcheck_sla_target gauge")
    for ep in endpoints:
        target = ep.get("sla_target")
        if target is None:
            continue
        lines.append(
            f'healthcheck_sla_target'
            f'{{name="{_prom_label(ep["name"])}"}} {target}')
    lines.append("# HELP healthcheck_sla_shortfall_pct Percentage "
                 "points the endpoint's uptime this calendar month "
                 "fell short of its sla_target (present only while "
                 "breaching).")
    lines.append("# TYPE healthcheck_sla_shortfall_pct gauge")
    for ep in endpoints:
        shortfall = sla_rows.get(ep["name"], {}).get("shortfall_pct")
        if shortfall is None:
            continue
        lines.append(
            f'healthcheck_sla_shortfall_pct'
            f'{{name="{_prom_label(ep["name"])}"}} {shortfall}')
    lines.append("# HELP healthcheck_sla_uptime_pct Uptime "
                 "percentage this calendar month to date (the "
                 "figure judged against sla_target).")
    lines.append("# TYPE healthcheck_sla_uptime_pct gauge")
    for ep in endpoints:
        pct = sla_rows.get(ep["name"], {}).get("uptime_pct")
        if pct is None:
            continue
        lines.append(
            f'healthcheck_sla_uptime_pct'
            f'{{name="{_prom_label(ep["name"])}"}} {pct}')
    lines.append("# HELP healthcheck_sla_checks Counted checks "
                 "this calendar month's uptime percentage is "
                 "based on (0 when none yet).")
    lines.append("# TYPE healthcheck_sla_checks gauge")
    for ep in endpoints:
        checks = sla_rows.get(ep["name"], {}).get("checks", 0)
        lines.append(
            f'healthcheck_sla_checks'
            f'{{name="{_prom_label(ep["name"])}"}} {checks}')
    lines.append("# HELP healthcheck_sla_failed_checks Counted "
                 "checks that failed this calendar month "
                 "(0 when none yet).")
    lines.append("# TYPE healthcheck_sla_failed_checks gauge")
    for ep in endpoints:
        failed = sla_rows.get(ep["name"], {}).get(
            "failed_checks", 0)
        lines.append(
            f'healthcheck_sla_failed_checks'
            f'{{name="{_prom_label(ep["name"])}"}} {failed}')
    lines.append("# HELP healthcheck_sla_incidents Confirmed "
                 "outages that overlapped this calendar month "
                 "(0 when none yet).")
    lines.append("# TYPE healthcheck_sla_incidents gauge")
    for ep in endpoints:
        incidents = sla_rows.get(ep["name"], {}).get(
            "incidents", 0)
        lines.append(
            f'healthcheck_sla_incidents'
            f'{{name="{_prom_label(ep["name"])}"}} {incidents}')
    lines.append("# HELP healthcheck_sla_downtime_seconds Confirmed "
                 "outage time in seconds that fell inside this "
                 "calendar month (0 when none yet).")
    lines.append("# TYPE healthcheck_sla_downtime_seconds gauge")
    for ep in endpoints:
        downtime = sla_rows.get(ep["name"], {}).get(
            "downtime_seconds", 0.0)
        lines.append(
            f'healthcheck_sla_downtime_seconds'
            f'{{name="{_prom_label(ep["name"])}"}} {downtime}')
    lines.append("# HELP healthcheck_sla_latency_p50_ms Median "
                 "(p50) check latency in ms over the checks that "
                 "ran this calendar month (absent when none ran).")
    lines.append("# TYPE healthcheck_sla_latency_p50_ms gauge")
    for ep in endpoints:
        latency = sla_rows.get(ep["name"], {}).get("latency") or {}
        p50 = latency.get("p50")
        if p50 is None:
            continue
        lines.append(
            f'healthcheck_sla_latency_p50_ms'
            f'{{name="{_prom_label(ep["name"])}"}} {p50}')
    lines.append("# HELP healthcheck_sla_latency_p95_ms "
                 "Nearest-rank p95 check latency in ms over the "
                 "checks that ran this calendar month (absent "
                 "when none ran).")
    lines.append("# TYPE healthcheck_sla_latency_p95_ms gauge")
    for ep in endpoints:
        latency = sla_rows.get(ep["name"], {}).get("latency") or {}
        p95 = latency.get("p95")
        if p95 is None:
            continue
        lines.append(
            f'healthcheck_sla_latency_p95_ms'
            f'{{name="{_prom_label(ep["name"])}"}} {p95}')
    lines.append("# HELP healthcheck_sla_latency_p99_ms "
                 "Nearest-rank p99 check latency in ms over the "
                 "checks that ran this calendar month (absent "
                 "when none ran).")
    lines.append("# TYPE healthcheck_sla_latency_p99_ms gauge")
    for ep in endpoints:
        latency = sla_rows.get(ep["name"], {}).get("latency") or {}
        p99 = latency.get("p99")
        if p99 is None:
            continue
        lines.append(
            f'healthcheck_sla_latency_p99_ms'
            f'{{name="{_prom_label(ep["name"])}"}} {p99}')
    lines.append("# HELP healthcheck_sla_latency_checks Latency "
                 "readings this calendar month's SLA latency "
                 "percentiles are based on (0 when none ran).")
    lines.append("# TYPE healthcheck_sla_latency_checks gauge")
    for ep in endpoints:
        latency = sla_rows.get(ep["name"], {}).get("latency") or {}
        checks = latency.get("checks", 0)
        lines.append(
            f'healthcheck_sla_latency_checks'
            f'{{name="{_prom_label(ep["name"])}"}} {checks}')
    lines.append("# HELP healthcheck_max_latency_ms Latency budget "
                 "in ms a single check may not exceed before it "
                 "counts as down (its max_latency_ms).")
    lines.append("# TYPE healthcheck_max_latency_ms gauge")
    for ep in endpoints:
        budget = ep.get("max_latency_ms")
        if budget is None:
            reported = history.check_state(ep["name"]) or {}
            budget = reported.get("max_latency_ms")
        if budget is None:
            continue
        lines.append(
            f'healthcheck_max_latency_ms'
            f'{{name="{_prom_label(ep["name"])}"}} {budget}')
    lines.append("# HELP healthcheck_alert_cooldown_seconds Seconds "
                 "between pages while the endpoint stays down (its "
                 "alert_cooldown_s).")
    lines.append("# TYPE healthcheck_alert_cooldown_seconds gauge")
    for ep in endpoints:
        cooldown = ep.get("alert_cooldown_s")
        if cooldown is None:
            continue
        lines.append(
            f'healthcheck_alert_cooldown_seconds'
            f'{{name="{_prom_label(ep["name"])}"}} {cooldown}')
    lines.append("# HELP healthcheck_check_interval_seconds Seconds "
                 "between checks of the endpoint on its own cadence "
                 "(its check_interval_s).")
    lines.append("# TYPE healthcheck_check_interval_seconds gauge")
    for ep in endpoints:
        interval = ep.get("check_interval_s")
        if interval is None:
            reported = history.check_state(ep["name"]) or {}
            interval = reported.get("check_interval_s")
        if interval is None:
            continue
        lines.append(
            f'healthcheck_check_interval_seconds'
            f'{{name="{_prom_label(ep["name"])}"}} {interval}')
    lines.append("# HELP healthcheck_expect_status Exact HTTP status "
                 "code the endpoint must return (its expect_status).")
    lines.append("# TYPE healthcheck_expect_status gauge")
    for ep in endpoints:
        expect_status = ep.get("expect_status")
        if expect_status is None:
            continue
        lines.append(
            f'healthcheck_expect_status'
            f'{{name="{_prom_label(ep["name"])}"}} {expect_status}')
    lines.append("# HELP healthcheck_status_code HTTP status code "
                 "the most recent check actually returned.")
    lines.append("# TYPE healthcheck_status_code gauge")
    for ep in endpoints:
        cur = history.current(ep["name"])
        status_code = cur.get("status_code") if cur is not None \
            else None
        if status_code is None:
            continue
        lines.append(
            f'healthcheck_status_code'
            f'{{name="{_prom_label(ep["name"])}"}} {status_code}')
    lines.append("# HELP healthcheck_checks_total Total checks that ran, "
                 "by result.")
    lines.append("# TYPE healthcheck_checks_total counter")
    for ep in endpoints:
        counts = history.check_counts(ep["name"])
        name = _prom_label(ep["name"])
        lines.append(f'healthcheck_checks_total{{name="{name}",'
                     f'result="success"}} {counts["success"]}')
        lines.append(f'healthcheck_checks_total{{name="{name}",'
                     f'result="failure"}} {counts["failure"]}')
    lines.append("# HELP healthcheck_incidents_total Total recorded "
                 "incidents (runs of consecutive confirmed-down checks).")
    lines.append("# TYPE healthcheck_incidents_total counter")
    for ep in endpoints:
        total = history.incidents_total(ep["name"])
        if total is None:
            # A snapshot whose incident list hit the payload's
            # cap of 5: the total past it is unknown, omitted,
            # not an invented 5.
            continue
        name = _prom_label(ep["name"])
        lines.append(f'healthcheck_incidents_total{{name="{name}"}} '
                     f"{total}")
    lines.append("# HELP healthcheck_retries_total Total retries "
                 "spent on the endpoint's recorded checks.")
    lines.append("# TYPE healthcheck_retries_total counter")
    for ep in endpoints:
        total = history.retries_total(ep["name"])
        if total is None:
            # A snapshot that does not report a total readably:
            # unknown is omitted, not 0.
            continue
        name = _prom_label(ep["name"])
        lines.append(f'healthcheck_retries_total{{name="{name}"}} '
                     f"{total}")
    lines.append("# HELP healthcheck_last_checked_timestamp_seconds "
                 "Epoch seconds when the most recent recorded "
                 "check round ran.")
    lines.append("# TYPE healthcheck_last_checked_timestamp_seconds "
                 "gauge")
    for ep in endpoints:
        cur = history.current(ep["name"])
        if cur is None:
            continue
        lines.append(
            f'healthcheck_last_checked_timestamp_seconds'
            f'{{name="{_prom_label(ep["name"])}"}} '
            f'{cur["checked_at"]}')
    lines.append("# HELP healthcheck_retries Retries spent on "
                 "the most recent recorded check (1 when a "
                 "first-attempt failure was retried, 0 when the "
                 "first attempt decided it).")
    lines.append("# TYPE healthcheck_retries gauge")
    for ep in endpoints:
        cur = history.current(ep["name"])
        if cur is None or cur.get("retries", 0) is None:
            # Never checked, or a snapshot that does not report
            # retries readably: unknown is omitted, not 0.
            continue
        lines.append(
            f'healthcheck_retries'
            f'{{name="{_prom_label(ep["name"])}"}} '
            f"{cur.get('retries', 0)}")
    lines.append("# HELP healthcheck_retry_on_failure Whether a "
                 "failed check is retried once before it counts "
                 "(1) or retries are disabled for the endpoint "
                 "(0).")
    lines.append("# TYPE healthcheck_retry_on_failure gauge")
    for ep in endpoints:
        retry_on_failure = ep.get("retry_on_failure")
        if retry_on_failure is None:
            reported = history.check_policy_state(ep["name"]) or {}
            retry_on_failure = reported.get("retry_on_failure", True)
        lines.append(
            f'healthcheck_retry_on_failure'
            f'{{name="{_prom_label(ep["name"])}"}} '
            f"{1 if retry_on_failure else 0}")
    lines.append("# HELP healthcheck_depends_on The endpoint "
                 "this one depends on, named in the depends_on "
                 "label (1 when a dependency is configured).")
    lines.append("# TYPE healthcheck_depends_on gauge")
    for ep in endpoints:
        depends_on = ep.get("depends_on")
        if not depends_on:
            reported = history.check_policy_state(ep["name"]) or {}
            depends_on = reported.get("depends_on")
        if not depends_on:
            continue
        lines.append(
            f'healthcheck_depends_on'
            f'{{name="{_prom_label(ep["name"])}",'
            f'depends_on="{_prom_label(depends_on)}"}} 1')
    lines.append("# HELP healthcheck_method The HTTP method "
                 "the endpoint is checked with, named in the "
                 "method label (1 when a method is "
                 "configured).")
    lines.append("# TYPE healthcheck_method gauge")
    for ep in endpoints:
        method = ep.get("method")
        if not method:
            continue
        lines.append(
            f'healthcheck_method'
            f'{{name="{_prom_label(ep["name"])}",'
            f'method="{_prom_label(method)}"}} 1')
    lines.append("# HELP healthcheck_headers An extra request "
                 "header the endpoint's checks send, named in "
                 "the header label (1 per configured header; "
                 "names only, never values).")
    lines.append("# TYPE healthcheck_headers gauge")
    for ep in endpoints:
        headers = ep.get("headers")
        if not headers:
            continue
        for header in sorted(headers):
            lines.append(
                f'healthcheck_headers'
                f'{{name="{_prom_label(ep["name"])}",'
                f'header="{_prom_label(header)}"}} 1')
    lines.append("# HELP healthcheck_type How the endpoint is "
                 "checked, named in the type label (http or tcp; "
                 "1 when the type is a known check kind).")
    lines.append("# TYPE healthcheck_type gauge")
    for ep in endpoints:
        kind = endpoint_type(ep, history=history)
        if kind is None:
            continue
        lines.append(
            f'healthcheck_type'
            f'{{name="{_prom_label(ep["name"])}",'
            f'type="{_prom_label(kind)}"}} 1')
    lines.append("# HELP healthcheck_maintenance_windows How many "
                 "recurring maintenance windows the endpoint "
                 "declares (count only, never the days or "
                 "times).")
    lines.append("# TYPE healthcheck_maintenance_windows gauge")
    for ep in endpoints:
        count = endpoint_maintenance_window_count(
            ep, history=history)
        if count is None:
            continue
        lines.append(
            f'healthcheck_maintenance_windows'
            f'{{name="{_prom_label(ep["name"])}"}} {count}')
    lines.append("# HELP healthcheck_webhook Whether the endpoint "
                 "declares its own webhook URL (1) or falls back "
                 "to the global webhook / log lines (0); "
                 "presence only, never the URL.")
    lines.append("# TYPE healthcheck_webhook gauge")
    for ep in endpoints:
        own = endpoint_has_own_webhook(ep)
        if own is None:
            continue
        lines.append(
            f'healthcheck_webhook'
            f'{{name="{_prom_label(ep["name"])}"}} {own}')
    lines.append("# HELP healthcheck_expect_body Whether the "
                 "endpoint asserts on its response body with "
                 "expect_body / expect_body_regex (1) or judges "
                 "the status alone (0); presence only, never "
                 "the substring or pattern.")
    lines.append("# TYPE healthcheck_expect_body gauge")
    for ep in endpoints:
        asserted = endpoint_has_body_assertion(ep)
        if asserted is None:
            continue
        lines.append(
            f'healthcheck_expect_body'
            f'{{name="{_prom_label(ep["name"])}"}} {asserted}')
    lines.append("# HELP healthcheck_down_since_timestamp_seconds "
                 "Epoch seconds when the endpoint's current "
                 "outage began (first failed check in the "
                 "current run; omitted when not down).")
    lines.append("# TYPE healthcheck_down_since_timestamp_seconds "
                 "gauge")
    for ep in endpoints:
        since = history.down_since(ep["name"])
        if since is None:
            continue
        lines.append(
            f'healthcheck_down_since_timestamp_seconds'
            f'{{name="{_prom_label(ep["name"])}"}} {since}')
    lines.append("# HELP healthcheck_cert_expiry_timestamp_seconds "
                 "Epoch seconds when the endpoint's TLS "
                 "certificate expires (omitted when no expiry "
                 "was recorded).")
    lines.append("# TYPE healthcheck_cert_expiry_timestamp_seconds "
                 "gauge")
    for ep in endpoints:
        expires_at = history.cert_expiry(ep["name"])
        if expires_at is None:
            continue
        lines.append(
            f'healthcheck_cert_expiry_timestamp_seconds'
            f'{{name="{_prom_label(ep["name"])}"}} {expires_at}')
    return "\n".join(lines) + "\n"


def render_recent_incidents(history, endpoints, now=None):
    """Recent incidents section for the live dashboard, or "".

    One subsection per endpoint with recorded outages, newest first
    (at most 5 per endpoint), from the same History.recent_incidents()
    the JSON API and the static status page use, so the three surfaces
    can never disagree. An ongoing incident shows "ongoing" instead
    of an end time, with its duration running to `now`. Each
    subsection also carries the endpoint's duration histogram — the
    same 7 log-spaced buckets the --incidents text report prints,
    from History.incident_duration_histogram() with the same limit
    of 5, so the histogram can never disagree with the incidents
    listed above it. Endpoints with no incidents are omitted; with
    none at all the section is empty, so a quiet monitor's dashboard
    is unchanged.
    """
    sections = []
    for ep in endpoints:
        name = ep["name"]
        incidents = history.recent_incidents(name, now=now)
        if not incidents:
            continue
        items = []
        for incident in incidents:
            start = time.strftime("%Y-%m-%d %H:%M:%S",
                                  time.localtime(incident["start"]))
            if incident["ongoing"]:
                end = "ongoing"
            else:
                end = time.strftime("%Y-%m-%d %H:%M:%S",
                                    time.localtime(incident["end"]))
            items.append(
                f"<li>{start} – {end} "
                f"({format_duration(incident['duration_s'])}, "
                f"{incident['checks']} failed check"
                f"{'s' if incident['checks'] != 1 else ''})</li>")
        histogram = history.incident_duration_histogram(
            name, limit=5, now=now)
        buckets = ", ".join(
            f"{html.escape(bucket['label'])}: {bucket['count']}"
            for bucket in histogram)
        sections.append(
            f"<h3>{html.escape(name)}</h3><ul>{''.join(items)}</ul>"
            f"<p>Duration histogram: {buckets}</p>")
    if not sections:
        return ""
    return "<h2>Recent incidents</h2>\n" + "\n".join(sections)


def render_dashboard(history, endpoints, now=None,
                     status_page_sources=None, sla_alerts=None,
                     cert_alerts=None, alert_records=None,
                     latency_p95_alerts=None,
                     latency_p99_alerts=None,
                     latency_p95_window_hours=24):
    """Render the dashboard HTML.

    When `status_page_sources` is given and non-empty, a "Status
    page sources" section lists the merged sources (label plus the
    history path or remote URL), so the dashboard shows what the
    static status page would merge in. With no sources the section
    is omitted and the page is unchanged. The Down since column
    shows how long a DOWN endpoint's outage has lasted ("12m 34s",
    "-" otherwise), counted from the first failed check in the
    current run of failures. The Cert expires column shows whole
    days until the endpoint's TLS certificate expires ("89d",
    "12d (soon)" inside its warning window, "expired" once it
    has lapsed, "-" when no certificate was ever seen — plain
    http / tcp, never checked, or a check that could not read the
    peer certificate). The Alert at column next to Fail streak is
    the endpoint's `alert_threshold` — its own value when set,
    else the flap threshold (3 by default): the streak has to
    reach that number before the outage pages, so the two columns
    together say how close the endpoint is to paging. The Cooldown
    column next to it is the endpoint's `alert_cooldown_s` — the
    seconds between pages while its outage continues ("300 s", "-"
    when it never re-pages and alerts exactly once per outage).
    While the endpoint is DOWN and a re-page is pending, the time
    until it pages again is appended ("300 s (re-alert in 4m
    12s)", "300 s (re-alert due)" once the cooldown has elapsed
    and the next check will page); a recovery clears the record,
    so a recovered endpoint shows just the configured cooldown.
    A snapshot-backed history's reported threshold, cooldown and
    paged time read back, so its Alert at / Cooldown cells render
    like a local endpoint's, countdown included.
    When `cert_alerts` carries a record for the
    endpoint's current certificate, the time its expiry alert
    fired is appended ("5d (soon) alerted 06:12"). The Latency p95
    alert column shows the alert state ("ALERT 812.3 > 500 ms",
    with the time its breach alert fired appended when
    `latency_p95_alerts` carries a record for the current
    crossing), and "p95 210.0 / 500 ms" or "-" otherwise — the
    p95 is measured over `latency_p95_window_hours` (24 by
    default), the configured default window. The SLA breach column
    shows "BREACH -X.Xpp" for an endpoint below its `sla_target`
    in the current calendar month (with the time its breach alert
    fired, when `sla_alerts` carries a record for it), and "-"
    otherwise — no target, no data, or meeting the target. Below
    the table, a "Recent incidents" section lists each endpoint's
    recent outages (newest first, at most 5, from the same
    History.recent_incidents() the API and the static status page
    use) — an ongoing incident shows "ongoing" instead of an end
    time, with its duration running to now — plus each endpoint's
    duration histogram over those same incidents (the same 7
    log-spaced buckets the --incidents text report prints, from
    History.incident_duration_histogram() with the same limit of
    5). With no incidents recorded anywhere the section is omitted.
    The Uptime 30d column comes from the same `uptime_snapshot`
    the API and the text report use, so the dashboard can never
    disagree with them about a window. The Downtime 30d column
    right after it is the total outage time inside the last 30
    days ("1h 23m", "-" when the endpoint recorded no downtime in
    the window), from the same `endpoint_downtime_text` the static
    status page reads, so the two pages can never disagree. The
    The Latency p50 / p95 / p99 column is the nearest-rank
    percentiles over `latency_p95_window_hours` (24 by default),
    the configured default window — the same window the p95-alert
    surfaces and `GET /metrics` read, so the column can never
    disagree with them — ending in the sample size ("12.0 / 45.0
    / 90.0 ms (3 checks)"), "-" when no check ran in the window.
    The Latency p95 alert column right after
    the p50 / p95 / p99 column is the endpoint's p95 latency-alert
    state ("ALERT
    812.3 > 500 ms (3 checks)" when the windowed p95 crosses its
    `latency_p95_threshold_ms`, "p95 210.0 / 500 ms (3 checks)"
    when it is inside it, "500 ms (no data) (0 checks)", "-"
    when it has no threshold — the count is the readings behind
    the figure, as in the text reports), from the same
    `endpoint_latency_p95_alert_text` the API's
    `latency_p95_alert` field reads, so the two can never
    disagree. The Latency p99 alert column right after it is the
    endpoint's p99 latency-alert state ("ALERT 2012.3 > 1500 ms
    (3 checks)" when the windowed p99 crosses its
    `latency_p99_threshold_ms`, "p99 210.0 / 1500 ms (3 checks)"
    when it is inside it, "-" when it has no threshold), from
    the same `endpoint_latency_p99_alert_text`
    the API's `latency_p99_alert` field reads, over the same
    window as the p95 — so the two alert columns can never
    disagree about the window.
    """
    uptime_snap = {row["name"]: row for row in uptime_snapshot(
        history, endpoints, now=now)["endpoints"]}
    rows = []
    for ep in endpoints:
        name = ep["name"]
        cur = history.current(name)
        uptime = history.uptime_pct(name)
        up_24h = history.uptime_pct_window(name, 24 * 3600, now=now)
        up_7d = history.uptime_pct_window(name, 7 * 24 * 3600, now=now)
        up_30d = uptime_snap[name]["windows"]["30d"]["uptime_pct"]
        # Depends on / Maintenance, right after Cert expires, from
        # the same shared helpers the static status page reads, so
        # the two pages can never disagree. A dependency is the
        # name from `depends_on` ("-" when it has none); the
        # windows are the endpoint's declared maintenance windows
        # ("-" when it declares none).
        depends_on = endpoint_depends_on_text(ep, history=history)
        windows = endpoint_maintenance_text(ep, history=history)
        if cur is None:
            status, latency, last = "UNKNOWN", "-", "-"
        elif cur.get("maintenance", False):
            status = "MAINTENANCE"
            latency = "-"
            last = time.strftime("%H:%M:%S", time.localtime(cur["checked_at"]))
        elif cur.get("skipped", False):
            status = "SKIPPED"
            latency = "-"
            last = time.strftime("%H:%M:%S", time.localtime(cur["checked_at"]))
        else:
            # A failure below the flap threshold has not confirmed
            # the endpoint down yet: it still shows UP.
            status = "UP" if (cur["ok"] or cur.get("unconfirmed", False)) \
                else "DOWN"
            latency = f"{cur['latency_ms']:.1f} ms"
            last = time.strftime("%H:%M:%S", time.localtime(cur["checked_at"]))
        up = f"{uptime:.1f}%" if uptime is not None else "-"
        day = f"{up_24h:.1f}%" if up_24h is not None else "-"
        week = f"{up_7d:.1f}%" if up_7d is not None else "-"
        month = f"{up_30d:.1f}%" if up_30d is not None else "-"
        pct_text = latency_percentiles_text(
            history, name, now=now,
            window_hours=endpoint_p95_window_hours(
                ep, latency_p95_window_hours, history=history))
        p95_alert_text = endpoint_latency_p95_alert_text(
            history, ep, now=now, latency_p95_alerts=latency_p95_alerts,
            window_hours=endpoint_p95_window_hours(
                ep, latency_p95_window_hours, history=history),
            sample_size=True)
        p99_alert_text = endpoint_latency_p99_alert_text(
            history, ep, now=now, latency_p99_alerts=latency_p99_alerts,
            window_hours=endpoint_p95_window_hours(
                ep, latency_p95_window_hours, history=history),
            sample_size=True)
        budget_text = endpoint_latency_budget_text(
            ep, history=history)
        interval_text = endpoint_check_interval_text(
            ep, history=history)
        retries_text = endpoint_retries_text(
            cur, ep=ep, history=history)
        # A breaching check still records its latency, so a slow
        # endpoint shows both numbers side by side: how slow it was
        # and what it was allowed to be.
        cls = ("up" if status == "UP" else "down" if status == "DOWN"
               else "skipped" if status == "SKIPPED"
               else "maintenance" if status == "MAINTENANCE" else "")
        method_text = endpoint_method_text(ep, history=history)
        headers_text = endpoint_headers_text(ep, history=history)
        http_status = endpoint_http_status_text(
            ep, cur, history=history)
        # SLA breach this month: the shortfall, and when the breach
        # alert fired — from the same helper the static status page
        # reads, so the dashboard and the page can never disagree.
        sla_text = endpoint_sla_breach_text(
            history, endpoints, name, now=now, sla_alerts=sla_alerts)
        # How long the current outage has lasted: the first failed
        # check in the current run (unconfirmed failures included,
        # so the clock starts when it first failed, not when the
        # flap threshold confirmed it). "-" when not down.
        ref = time.time() if now is None else now
        since = history.down_since(name)
        down_text = (format_duration(ref - since)
                     if status == "DOWN" and since is not None else "-")
        # How many failed checks in a row right now — the same run
        # `down_since` starts, so the streak and the outage clock
        # can never disagree. 0 when the endpoint is up or was
        # never checked; a still-UP endpoint with 1 or 2 is that
        # many failures away from the flap threshold confirming it.
        # The Alert at column next to it is the endpoint's own
        # `alert_threshold` (the flap threshold, 3 by default, when
        # it sets none): the streak has to reach that number before
        # the outage pages, so the two columns together say how
        # close the endpoint is to paging.
        streak_text = str(history.consecutive_failures(name))
        # Alert at / Cooldown, from the same helpers the static
        # status page reads, so the two pages can never disagree:
        # the endpoint's own threshold / cooldown when set, else
        # the ones a snapshot-backed history read back, and while
        # DOWN with a page behind it the re-alert countdown, the
        # paged time from the live records or the reported state.
        alert_text = endpoint_alert_at_text(history, ep)
        cooldown_text = endpoint_cooldown_text(
            history, ep, status, now=ref,
            alert_records=alert_records)
        # When the endpoint's TLS certificate expires — whole days
        # left, "expired" once it has lapsed, "(soon)" inside the
        # endpoint's warning window — from the same helper the
        # static status page reads, so the two can never disagree.
        # The alert record is passed so the time the expiry alert
        # fired is appended when one went out for the current
        # certificate; a record for a different (renewed)
        # certificate does not count.
        cert_text = endpoint_cert_expiry_text(
            history, name, ep, now=ref,
            cert_alert=(cert_alerts or {}).get(name) or None)
        # Downtime in the last 30 days, right after Uptime 30d —
        # the same `endpoint_downtime_text` the static status page
        # reads, so the two pages can never disagree: total outage
        # time inside the window ("1h 23m", "-" when the endpoint
        # recorded no downtime there), from the same
        # `History.downtime_seconds_window` the API reports as
        # `downtime_30d_seconds`.
        downtime_text = endpoint_downtime_text(history, name, now=now)
        rows.append(
            f"<tr><td>{html.escape(name)}</td>"
            f"<td class=\"{cls}\">{status}</td>"
            f"<td>{html.escape(down_text)}</td>"
            f"<td>{html.escape(streak_text)}</td>"
            f"<td>{html.escape(alert_text)}</td>"
            f"<td>{html.escape(cooldown_text)}</td>"
            f"<td>{html.escape(method_text)}</td>"
            f"<td>{html.escape(headers_text)}</td>"
            f"<td>{html.escape(http_status)}</td>"
            f"<td>{html.escape(cert_text)}</td>"
            f"<td>{html.escape(depends_on)}</td>"
            f"<td>{html.escape(windows)}</td>"
            f"<td>{up}</td><td>{day}</td><td>{week}</td><td>{month}</td><td>{downtime_text}</td><td>{latency}</td>"
            f"<td>{budget_text}</td>"
            f"<td>{interval_text}</td>"
            f"<td>{retries_text}</td>"
            f"<td>{pct_text}</td>"
            f"<td>{html.escape(p95_alert_text)}</td>"
            f"<td>{html.escape(p99_alert_text)}</td>"
            f"<td>{latency_sparkline(history, name)}</td>"
            f"<td>{html.escape(endpoint_last_error_text(history, name))}</td>"
            f"<td>{html.escape(sla_text)}</td>"
            f"<td>{last}</td></tr>"
        )
    body = "\n".join(rows) or "<tr><td colspan=\"28\">No endpoints configured.</td></tr>"
    if status_page_sources:
        items = "".join(
            f"<li>{html.escape(src['label'])} — "
            f"{html.escape(src.get('path') or src.get('url') or '')}</li>"
            for src in status_page_sources)
        sources_html = (f"<h2>Status page sources</h2>\n<ul>{items}</ul>\n")
    else:
        sources_html = ""
    incidents_html = render_recent_incidents(history, endpoints, now=now)
    return f"""<!doctype html>
<html><head><meta charset="utf-8"><title>healthcheck</title>
<style>body{{font-family:sans-serif;max-width:720px;margin:2em auto}}table{{border-collapse:collapse;width:100%}}th,td{{border:1px solid #ccc;padding:6px 10px;text-align:left}}.up{{color:green;font-weight:bold}}.down{{color:red;font-weight:bold}}.skipped{{color:#b8860b;font-weight:bold}}.maintenance{{color:#6a5acd;font-weight:bold}}</style>
</head><body><h1>healthcheck</h1>
<table><tr><th>Endpoint</th><th>Status</th><th>Down since</th><th>Fail streak</th><th>Alert at</th><th>Cooldown</th><th>Method</th><th>Headers</th><th>HTTP status</th><th>Cert expires</th><th>Depends on</th><th>Maintenance</th><th>Uptime</th><th>Uptime 24h</th><th>Uptime 7d</th><th>Uptime 30d</th><th>Downtime 30d</th><th>Latency</th><th>Latency budget</th><th>Check every</th><th>Retries</th><th>Latency p50 / p95 / p99</th><th>Latency p95 alert</th><th>Latency p99 alert</th><th>Latency history</th><th>Last error</th><th>SLA breach</th><th>Last check</th></tr>
{body}</table>
{incidents_html}{sources_html}<p>Rendered {time.strftime('%Y-%m-%d %H:%M:%S')} — reload to update.</p></body></html>"""


def healthz_payload(started_at, endpoints, now=None):
    """Liveness payload for GET /healthz.

    `started_at` is the epoch second the dashboard server started;
    `endpoints` is the live endpoint list. The payload says the
    monitor process itself is alive and serving HTTP — it is
    answered whatever the monitored endpoints' state, even while
    every one of them is DOWN, so a supervisor, a load balancer,
    or a second monitor can probe the monitor itself. `uptime_seconds`
    is the time from `started_at` to `now` (the request time when
    omitted), never negative — a clock that steps backwards still
    reports 0, not a negative uptime.
    """
    ref = now if now is not None else time.time()
    return {
        "status": "ok",
        "version": __version__,
        "started_at": started_at,
        "uptime_seconds": max(0.0, ref - started_at),
        "endpoints": len(endpoints),
    }


def _earliest_recorded_check(history):
    """Epoch second of the earliest recorded check, or None.

    Shared by the one-shot ``--healthz`` and ``--readyz`` payloads:
    the persisted history carries no monitor start time, so both
    take the earliest recorded check as the start — a lower bound
    on when the monitor actually started, since the bounded
    history can truncate an older past.
    """
    earliest = None
    for name in history.names():
        for entry in history.recent(name, history.maxlen):
            checked_at = entry.get("checked_at")
            if checked_at is None:
                continue
            if earliest is None or checked_at < earliest:
                earliest = checked_at
    return earliest


def healthz_payload_from_history(history, endpoints, now=None):
    """One-shot liveness payload from persisted history.

    The same payload `GET /healthz` serves, built from a history
    file instead of a live monitor — for the ``--healthz`` flag, so
    a deploy script or CI can print the liveness payload (status,
    version, endpoint count) without starting the monitor or
    scraping the dashboard. The persisted history carries no start
    time, so `started_at` is the earliest recorded check (a lower
    bound on when the monitor actually started; see
    `_earliest_recorded_check`), and `uptime_seconds` is measured
    from there. With no recorded checks at all, `started_at` is
    `now` and the uptime is 0. Like the live endpoint, the status
    is "ok" whatever the monitored endpoints' state — even a DOWN
    or stale history is still "ok", because liveness is about the
    monitor, not the endpoints or how recently they were checked
    (that is `--readyz`'s question). Everything comes from the
    shared `healthz_payload` the route serves, so the flag and the
    endpoint can never disagree about the same history.
    """
    ref = now if now is not None else time.time()
    earliest = _earliest_recorded_check(history)
    started_at = earliest if earliest is not None else ref
    return healthz_payload(started_at, endpoints, now=ref)


def _resolve_interval_seconds(value):
    """The global check interval in seconds.

    `value` is a plain number of seconds, or the shared
    {"seconds": ...} dict the checker loop keeps in sync across
    SIGHUP reloads (see cli.run_forever) — the server reads it
    per request, so a config change applies without a restart.
    None means no configured interval: the 30-second default.
    """
    if isinstance(value, dict):
        return value.get("seconds", 30)
    if value is None:
        return 30
    return value


# How many missed check intervals make /readyz stale: a loop that
# has produced no check within this many times the longest
# effective check interval is treated as wedged.
READYZ_STALENESS_MULTIPLIER = 3


def readyz_payload(started_at, endpoints, history, now=None,
                   interval_seconds=30):
    """Readiness payload for GET /readyz.

    `started_at` is the epoch second the monitor started;
    `endpoints` is the live endpoint list; `history` is the
    recorded check history; `interval_seconds` is the global
    check interval (a plain number, or the shared {"seconds": ...}
    dict the checker loop keeps in sync across SIGHUP reloads).
    The monitor is ready once it has completed at least one check
    cycle since it started — every configured endpoint has a check
    recorded at or after `started_at` — and stays ready only while
    checks keep completing: a loop that wedges after its first
    cycle goes not-ready once no check has completed within
    `READYZ_STALENESS_MULTIPLIER` times the longest effective
    check interval (an endpoint's own `check_interval_s` when it
    has one, else the global `interval_seconds`), so a supervisor
    can tell a monitor whose checker loop stopped running from one
    that is actually checking. Readiness is about the monitor, not
    the monitored endpoints: an endpoint that is DOWN still counts
    as checked, so a failing service never makes the monitor itself
    look unready. A check recorded before `started_at` does not
    count — history loaded from disk at startup is stale, and a
    restarted monitor whose loop never runs again must not report
    ready on old data. A skipped check counts: the loop reached
    that endpoint and deliberately did not probe it (a dependency
    was down), so the loop is running — and a maintenance check
    counts the same way, so an endpoint in a long maintenance
    window does not make the monitor look wedged. With no
    endpoints configured the monitor is never ready — there is
    nothing to check. `pending_endpoints` names the endpoints
    still waiting for their first check this run, so a supervisor
    can see what is stuck; `reason` is None when ready.
    `last_check_at` is the newest recorded check since start
    (None when none), `staleness_seconds` how long ago that was
    (None when none), and `staleness_threshold_seconds` the window
    a check must fall inside — three times the longest effective
    check interval (None with no endpoints).
    """
    ref = now if now is not None else time.time()
    names = [ep["name"] for ep in endpoints]
    checked = []
    pending = []
    last_check_at = None
    for name in names:
        current = history.current(name)
        if current is not None and current["checked_at"] >= started_at:
            checked.append(name)
            if (last_check_at is None
                    or current["checked_at"] > last_check_at):
                last_check_at = current["checked_at"]
        else:
            pending.append(name)
    if names:
        global_interval = _resolve_interval_seconds(interval_seconds)
        longest_interval = max(
            ep.get("check_interval_s") if ep.get("check_interval_s")
            is not None else global_interval
            for ep in endpoints)
        staleness_threshold = (READYZ_STALENESS_MULTIPLIER
                               * longest_interval)
    else:
        staleness_threshold = None
    if last_check_at is None:
        staleness_seconds = None
    else:
        staleness_seconds = max(0.0, ref - last_check_at)
    if not names:
        status = "not_ready"
        reason = "no endpoints configured"
    elif pending:
        status = "not_ready"
        if not checked:
            reason = "no checks recorded yet"
        else:
            reason = ("waiting for first check of: "
                      + ", ".join(pending))
    elif staleness_seconds > staleness_threshold:
        status = "not_ready"
        reason = ("checks are stale: last check "
                  f"{staleness_seconds:.0f}s ago "
                  "(threshold "
                  f"{staleness_threshold:.0f}s)")
    else:
        status = "ready"
        reason = None
    return {
        "status": status,
        "version": __version__,
        "started_at": started_at,
        "uptime_seconds": max(0.0, ref - started_at),
        "endpoints": len(names),
        "checked_endpoints": len(checked),
        "pending_endpoints": pending,
        "last_check_at": last_check_at,
        "staleness_seconds": staleness_seconds,
        "staleness_threshold_seconds": staleness_threshold,
        "reason": reason,
    }


def readyz_payload_from_history(history, endpoints, interval_seconds=30,
                                now=None):
    """One-shot readiness payload from persisted history.

    The same payload `GET /readyz` serves, judged from a history
    file instead of a live monitor — for the `--readyz` flag, so a
    deploy script or CI can probe readiness without starting the
    monitor. The persisted history carries no start time, so
    `started_at` is the earliest recorded check: a lower bound on
    when the monitor actually started (the bounded history can
    truncate an older past, so it is not the true start — every
    recorded check is at or after it, so every recorded check
    counts, and an endpoint with no recorded check is pending).
    With no recorded checks at all, `started_at` is `now` and the
    payload reports not-ready, like a live monitor that has never
    checked anything. Everything else — the staleness window, the
    pending list, the reason — comes from the shared
    `readyz_payload`, so the flag and the endpoint can never
    disagree about the same history.
    """
    ref = now if now is not None else time.time()
    earliest = _earliest_recorded_check(history)
    started_at = earliest if earliest is not None else ref
    return readyz_payload(started_at, endpoints, history, now=ref,
                          interval_seconds=interval_seconds)


def make_handler(history, endpoints, status_page_sources=None,
                 sla_alerts=None, cert_alerts=None, alert_records=None,
                 latency_p95_alerts=None, latency_p99_alerts=None,
                 latency_p95_window=None, started_at=None,
                 interval_seconds=30):
    if started_at is None:
        # The handler class is built when the server starts (see
        # serve), so this is the server's start time unless the
        # caller passes one explicitly — a test, for example.
        started_at = time.time()
    class Handler(BaseHTTPRequestHandler):
        def _scoped_endpoints(self, query):
            """The endpoints a `?endpoint=NAME` query scopes to.

            Every endpoint when the parameter is absent, just the
            named one when it is present — so a scoped payload is
            built by the same shared snapshot over just that
            endpoint and its row (and any summary, total, or
            breaches list) covers only the row served. An unknown
            name sends a 400 with a JSON error — the path is
            right, the input is not, and never an empty payload a
            typo could pass a gate with — and returns None, so
            the caller just returns. Shared by every `/api/*`
            report, `GET /readyz`, `GET /metrics`, and the
            dashboard `GET /` that takes
            `?endpoint=NAME`, so they can never disagree about
            the rule.
            """
            name = query.get("endpoint", [None])[0]
            if name is None:
                return endpoints
            scoped = [ep for ep in endpoints if ep["name"] == name]
            if scoped:
                return scoped
            error = json.dumps(
                {"error": f"unknown endpoint {name!r}"}
            ).encode("utf-8")
            self.send_response(400)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(error)))
            self.end_headers()
            self.wfile.write(error)
            return None

        def do_GET(self):
            parsed = urlsplit(self.path)
            if self.path == "/healthz":
                payload = json.dumps(
                    healthz_payload(started_at, endpoints)
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return
            if parsed.path == "/readyz":
                # 200 when the checker loop has completed at
                # least one cycle since the monitor started and
                # checks are still completing — a loop that wedges
                # after its first cycle goes 503 once no check has
                # completed within three times the longest check
                # interval — and 503 while it has not, so a load
                # balancer or supervisor must not send traffic to
                # (or trust) a monitor that has not checked
                # anything yet, or has stopped checking.
                # ?endpoint=NAME judges only that endpoint — its
                # pending state, its newest check, and a staleness
                # window of three times its own check interval —
                # the live twin of `--readyz --endpoint NAME`,
                # built by the same shared `readyz_payload` over
                # just the named endpoint (via the shared
                # `_scoped_endpoints`), so another endpoint's
                # pending first check or fresh check can neither
                # fail nor mask the scoped gate. An unknown name
                # is a 400, not a 404 and never a payload for
                # nothing a typo could pass a gate with — the
                # same rule as the `/api/*` reports.
                scoped = self._scoped_endpoints(
                    parse_qs(parsed.query))
                if scoped is None:
                    return
                payload = readyz_payload(
                    started_at, scoped, history,
                    interval_seconds=interval_seconds)
                body = json.dumps(payload).encode("utf-8")
                self.send_response(
                    200 if payload["status"] == "ready" else 503)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if parsed.path == "/api/status":
                # ?endpoint=NAME filters to one endpoint — the
                # live twin of `--status --endpoint NAME`, built
                # by the same shared `status_snapshot` over just
                # the named endpoint, so the row served is the
                # same row the unfiltered payload carries (status
                # page sources and the live alert records still
                # pass through). An unknown name is a 400, not a
                # 404 and never an empty payload: the path is
                # right, the input is not — the same rule as
                # GET /api/incidents.
                query = parse_qs(parsed.query)
                scoped = self._scoped_endpoints(query)
                if scoped is None:
                    return
                payload = json.dumps(
                    status_snapshot(history, scoped,
                                    status_page_sources=status_page_sources,
                                    sla_alerts=sla_alerts,
                                    cert_alerts=cert_alerts,
                                    alert_records=alert_records,
                                    latency_p95_alerts=latency_p95_alerts,
                                    latency_p99_alerts=latency_p99_alerts,
                                    latency_p95_window_hours=
                                    _resolve_p95_window(
                                        latency_p95_window))
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return
            if parsed.path == "/api/sla":
                # ?month=YYYY-MM names the month; without it the
                # current month is served. A bad month is a 400,
                # not a 404: the path is right, the input is not.
                # ?endpoint=NAME filters to one endpoint, via the
                # shared `_scoped_endpoints` every other /api/*
                # report uses (an unknown name is the same 400);
                # the shared `sla_snapshot` then builds over just
                # that endpoint, so the breaches list names only
                # the row served.
                query = parse_qs(parsed.query)
                scoped = self._scoped_endpoints(query)
                if scoped is None:
                    return
                month_param = query.get("month", [None])[0]
                if month_param is None:
                    now = time.localtime()
                    year, month = now.tm_year, now.tm_mon
                else:
                    try:
                        year, month = parse_month(month_param)
                    except ValueError as exc:
                        error = json.dumps(
                            {"error": str(exc)}).encode("utf-8")
                        self.send_response(400)
                        self.send_header("Content-Type",
                                         "application/json")
                        self.send_header("Content-Length",
                                         str(len(error)))
                        self.end_headers()
                        self.wfile.write(error)
                        return
                payload = json.dumps(
                    sla_snapshot(history, scoped, year, month)
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return
            if parsed.path == "/api/latency-p95":
                # ?endpoint=NAME filters to one endpoint. An unknown
                # name is a 400, not a 404: the path is right, the
                # input is not — the same rule as GET /api/incidents.
                # ?window_hours=N looks back N hours instead of the
                # configured default window (24 unless
                # `latency_p95_window_hours` or
                # --latency-p95-default-window-hours says
                # otherwise) — and instead of an endpoint's own
                # `latency_p95_window_hours` override, which an
                # explicit per-call window wins over too; a bad
                # window is a 400 the same way,
                # like ?limit=N on GET /api/incidents.
                query = parse_qs(parsed.query)
                scoped = self._scoped_endpoints(query)
                if scoped is None:
                    return
                window_param = query.get("window_hours", [None])[0]
                if window_param is None:
                    window_hours = _resolve_p95_window(
                        latency_p95_window)
                    uniform_window = None
                else:
                    try:
                        window_hours = float(window_param)
                        if (not math.isfinite(window_hours)
                                or window_hours <= 0):
                            raise ValueError(
                                "window_hours must be a positive "
                                "number of hours")
                    except ValueError:
                        error = json.dumps(
                            {"error":
                             f"invalid window_hours "
                             f"{window_param!r}: must be a positive "
                             "number of hours"}).encode("utf-8")
                        self.send_response(400)
                        self.send_header("Content-Type",
                                         "application/json")
                        self.send_header("Content-Length",
                                         str(len(error)))
                        self.end_headers()
                        self.wfile.write(error)
                        return
                    # An explicit per-call window wins over the
                    # per-endpoint overrides as well as the
                    # default, so the endpoint answers exactly
                    # the window it was asked for.
                    uniform_window = window_hours
                payload = json.dumps(
                    latency_p95_report_payload(
                        latency_p95_snapshot(
                            history, scoped,
                            window_hours=window_hours,
                            uniform_window_hours=uniform_window))
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return
            if parsed.path == "/api/latency-p99":
                # The p99 twin of GET /api/latency-p95: the same
                # windowed report as JSON — the same payload as
                # `--latency-p99-report --latency-p99-format json`,
                # from the same shared `latency_p99_snapshot` the
                # dashboard and the digest read, so the endpoint
                # and the report can never disagree. ?endpoint=NAME
                # filters to one endpoint (an unknown name is a
                # 400, like the p95 endpoint's), and
                # ?window_hours=N looks back N hours instead of
                # the configured default window — the same window
                # the p95 is judged over, so the two endpoints can
                # never disagree about the window either — with an
                # explicit per-call window winning over a
                # per-endpoint override too; a bad window is a 400
                # the same way.
                query = parse_qs(parsed.query)
                scoped = self._scoped_endpoints(query)
                if scoped is None:
                    return
                window_param = query.get("window_hours", [None])[0]
                if window_param is None:
                    window_hours = _resolve_p95_window(
                        latency_p95_window)
                    uniform_window = None
                else:
                    try:
                        window_hours = float(window_param)
                        if (not math.isfinite(window_hours)
                                or window_hours <= 0):
                            raise ValueError(
                                "window_hours must be a positive "
                                "number of hours")
                    except ValueError:
                        error = json.dumps(
                            {"error":
                             f"invalid window_hours "
                             f"{window_param!r}: must be a positive "
                             "number of hours"}).encode("utf-8")
                        self.send_response(400)
                        self.send_header("Content-Type",
                                         "application/json")
                        self.send_header("Content-Length",
                                         str(len(error)))
                        self.end_headers()
                        self.wfile.write(error)
                        return
                    # An explicit per-call window wins over the
                    # per-endpoint overrides as well as the
                    # default, so the endpoint answers exactly
                    # the window it was asked for.
                    uniform_window = window_hours
                payload = json.dumps(
                    latency_p99_report_payload(
                        latency_p99_snapshot(
                            history, scoped,
                            window_hours=window_hours,
                            uniform_window_hours=uniform_window))
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return
            if parsed.path == "/api/uptime":
                # The rolling-window uptime summary as JSON, via
                # the shared `uptime_report_payload` the JSON
                # export reads too, so the endpoint, the report,
                # and the export can never disagree.
                # ?endpoint=NAME filters to one endpoint (an
                # unknown name is a 400, like GET /api/downtime
                # and GET /api/cert-expiry); the snapshot then
                # covers only the row served.
                query = parse_qs(parsed.query)
                scoped = self._scoped_endpoints(query)
                if scoped is None:
                    return
                payload = json.dumps(
                    uptime_report_payload(
                        uptime_snapshot(history, scoped))
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return
            if parsed.path == "/api/downtime":
                # The downtime twin of GET /api/uptime: the same
                # rolling-window downtime figures as JSON — the
                # same payload `--downtime-report` prints as text,
                # from the same shared `downtime_snapshot` the
                # report builds on, via the shared
                # `downtime_report_payload` the JSON export reads
                # too, so the endpoint, the report, and the export
                # can never disagree. ?endpoint=NAME filters to
                # one endpoint (an unknown name is a 400, like
                # GET /api/incidents); the totals then sum only
                # the rows actually served.
                query = parse_qs(parsed.query)
                scoped = self._scoped_endpoints(query)
                if scoped is None:
                    return
                payload = json.dumps(
                    downtime_report_payload(
                        downtime_snapshot(history, scoped))
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return
            if parsed.path == "/api/cert-expiry":
                # The cert-expiry twin of GET /api/downtime: the
                # same certificate-expiry figures as JSON — the
                # same payload `--cert-expiry-report` prints as
                # text, from the same shared
                # `cert_expiry_snapshot` the report builds on, so
                # the endpoint and the report can never disagree.
                # ?endpoint=NAME filters to one endpoint (an
                # unknown name is a 400, like GET /api/incidents);
                # the summary then counts only the rows served.
                # No window: a cert expiry is the last recorded
                # check per endpoint, never a live probe.
                query = parse_qs(parsed.query)
                scoped = self._scoped_endpoints(query)
                if scoped is None:
                    return
                payload = json.dumps(
                    cert_expiry_report_payload(
                        cert_expiry_snapshot(history, scoped))
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return
            if parsed.path == "/api/incidents":
                # ?endpoint=NAME filters to one endpoint and
                # ?limit=N caps the incidents per endpoint (5 by
                # default). A bad endpoint or limit is a 400, not
                # a 404: the path is right, the input is not.
                query = parse_qs(parsed.query)
                name = query.get("endpoint", [None])[0]
                limit_param = query.get("limit", [None])[0]
                if limit_param is None:
                    limit = 5
                else:
                    try:
                        limit = int(limit_param)
                        if limit < 1:
                            raise ValueError(
                                "limit must be at least 1")
                    except ValueError:
                        error = json.dumps(
                            {"error": f"invalid limit {limit_param!r}: "
                             "must be a positive integer"}).encode("utf-8")
                        self.send_response(400)
                        self.send_header("Content-Type",
                                         "application/json")
                        self.send_header("Content-Length",
                                         str(len(error)))
                        self.end_headers()
                        self.wfile.write(error)
                        return
                try:
                    snapshot = incidents_snapshot(
                        history, endpoints, limit=limit, name=name)
                except ValueError as exc:
                    error = json.dumps(
                        {"error": str(exc)}).encode("utf-8")
                    self.send_response(400)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(error)))
                    self.end_headers()
                    self.wfile.write(error)
                    return
                payload = json.dumps(snapshot).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return
            if parsed.path == "/metrics":
                # ?endpoint=NAME scopes the scrape to one
                # endpoint, via the shared `_scoped_endpoints`
                # every other scoped surface uses (an unknown
                # name is the same 400 with a JSON error), so a
                # per-service Prometheus job can scrape just its
                # own series without ingesting the whole estate.
                scoped = self._scoped_endpoints(
                    parse_qs(parsed.query))
                if scoped is None:
                    return
                payload = render_metrics(
                    history, scoped,
                    latency_p95_window_hours=_resolve_p95_window(
                        latency_p95_window)).encode("utf-8")
                self.send_response(200)
                self.send_header(
                    "Content-Type",
                    "text/plain; version=0.0.4; charset=utf-8")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return
            if parsed.path != "/":
                self.send_response(404)
                self.end_headers()
                return
            # ?endpoint=NAME filters the dashboard to one
            # endpoint — table row and recent incidents alike —
            # via the shared `_scoped_endpoints` every other
            # scoped surface uses (an unknown name is the same
            # 400 with a JSON error), handed to the shared
            # `render_dashboard`, so the row served is the same
            # row the unfiltered dashboard carries and no other
            # endpoint's row or incidents leak in. The status
            # page sources section still lists what the static
            # page merges, like the sources list a scoped
            # GET /api/status keeps.
            scoped = self._scoped_endpoints(
                parse_qs(parsed.query))
            if scoped is None:
                return
            page = render_dashboard(
                history, scoped,
                status_page_sources=status_page_sources,
                sla_alerts=sla_alerts,
                cert_alerts=cert_alerts,
                alert_records=alert_records,
                latency_p95_alerts=latency_p95_alerts,
                latency_p99_alerts=latency_p99_alerts,
                latency_p95_window_hours=_resolve_p95_window(
                    latency_p95_window)).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(page)))
            self.end_headers()
            self.wfile.write(page)

        def log_message(self, *args):
            pass  # dashboard access is not logged; check results are

    return Handler


def serve(history, endpoints, host="127.0.0.1", port=8080,
          status_page_sources=None, sla_alerts=None, cert_alerts=None,
          alert_records=None, latency_p95_alerts=None,
          latency_p99_alerts=None,
          latency_p95_window=None, started_at=None,
          interval_seconds=30):
    """Serve the dashboard forever (Ctrl-C to stop).

    `status_page_sources` is the merged list of status page sources
    (config file plus CLI flags) the dashboard and GET /api/status
    report; pass the shared live list from `run_forever` so a
    SIGHUP reload updates what is shown. `sla_alerts` is the shared
    dict of breach-alert records from the checker loop, so the
    dashboard and GET /api/status show when each breach was alerted.
    `cert_alerts` is the shared dict of cert-expiry-alert records
    from the checker loop, so the dashboard and GET /api/status
    show when each expiry alert fired. `alert_records` is the
    shared dict of down-alert records from the checker loop, so
    the dashboard and GET /api/status show when each endpoint
    last paged and how long until it pages again.
    `latency_p95_alerts` is the shared dict of p95-breach-alert
    records from the checker loop, so the dashboard and GET
    /api/status show when each p95 alert fired.
    `latency_p99_alerts` is the shared dict of p99-breach-alert
    records from the checker loop, so the dashboard and GET
    /api/status show when each p99 alert fired.
    `latency_p95_window` is the shared {"hours": ...} dict the
    checker loop keeps in sync with the configured default p95
    window (see cli.run_forever), so the dashboard, GET
    /api/status, and GET /api/latency-p95 (its default) follow a
    SIGHUP reload without a restart; a plain number works too,
    and None means the 24-hour default. `started_at` is the epoch
    second the monitor started, reported by GET /healthz as the
    server's start time; None means now, when the server starts.
    `interval_seconds` is the global check interval — a plain
    number, or the shared {"seconds": ...} dict the checker loop
    keeps in sync across SIGHUP reloads (see cli.run_forever) —
    so GET /readyz judges staleness against the interval in
    effect; None means the 30-second default.
    """
    if started_at is None:
        started_at = time.time()
    server = ThreadingHTTPServer(
        (host, port),
        make_handler(history, endpoints,
                     status_page_sources=status_page_sources,
                     sla_alerts=sla_alerts,
                     cert_alerts=cert_alerts,
                     alert_records=alert_records,
                     latency_p95_alerts=latency_p95_alerts,
                     latency_p99_alerts=latency_p99_alerts,
                     latency_p95_window=latency_p95_window,
                     started_at=started_at,
                     interval_seconds=interval_seconds))
    server.serve_forever()
