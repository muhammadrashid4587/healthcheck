"""Static status page: render the monitor's state as one self-contained
HTML file that can be hosted anywhere with no server.

`render_status_page` builds the same view as the live dashboard —
current status per endpoint, how long the current outage has
lasted, uptime all-time / 24h / 7d / 30d, total downtime in the
last 30 days ("1h 23m", "-" with no recorded downtime — from the
same `endpoint_downtime_text` the API's `downtime_30d_seconds`
is built on, so the page can never disagree with it; a remote
source shows "-" since its snapshot carries no per-check records,
while a file source shows its recorded downtime, like a local
one), most recent
latency, the Latency budget, Check every, and Retries columns
after Latency, latency p50 / p95 / p99 over the last 24 hours, an
inline latency sparkline, a Latency p95 alert column right after
the percentiles, a Last error column after the sparkline
(the error string of the most recent failed check that actually
ran, "-" when the endpoint never failed — from the same
`endpoint_last_error_text` the dashboard reads, so the two pages
can never disagree; a remote source renders the error its
snapshot reports, like a local endpoint's), and the Alert at / Cooldown
columns next to the Fail streak, plus the Method, Headers, HTTP
status and Cert expires columns after the Cooldown column — plus a
recent-incidents list
per endpoint, derived from the persisted check history, and each
endpoint's per-incident duration histogram over those same
incidents, plus an SLA breach column after the Last error column
("BREACH -X.Xpp" when the endpoint is below its `sla_target` in
the page's calendar month, "-" otherwise — from the same
`endpoint_sla_breach_text` the dashboard reads, so the two pages
can never disagree; a static snapshot carries no alert records,
so no "alerted" time is appended for a local source, while a
remote source's reported breach renders like a local endpoint's,
alerted time included). The Method column is the HTTP method the endpoint is
checked with ("-" when it uses the default GET, and for TCP
endpoints); Headers lists the names of the extra request headers
the check sends, never the values ("-" when it sends none); HTTP
status is "expected 204, got 200" when the endpoint asserts on a
code, the bare actual code when it does not, "-" when no status
was ever returned; Cert expires is whole days until the TLS
certificate expires ("89d", "12d (soon)" inside the warning
window, "expired" once it has lapsed, "-" when no certificate was
ever seen). All four come from the same helpers the dashboard
reads — `endpoint_method_text`, `endpoint_headers_text`,
`endpoint_http_status_text`, `endpoint_cert_expiry_text` — so the
two pages can never disagree. Right after Cert expires, before
Uptime, the Depends on and Maintenance columns: Depends on is the
name from `depends_on` ("-" when the endpoint has no dependency)
and Maintenance is the endpoint's declared windows ("Sat
02:00–04:00", several joined with "; ", "-" when it declares none),
from the same `endpoint_depends_on_text` and
`endpoint_maintenance_text` the dashboard reads, so the two pages
can never disagree; a remote source's cells render from the
dependency and windows its snapshot reports, like a local
endpoint's ("-" for an older snapshot that carries no policy
fields, or a malformed one), while a file source's endpoints
carry no config, so they show "-" for both. A static snapshot carries no alert
records, so unlike the live dashboard the page does not append
the time a cert-expiry alert fired for a local source; a remote
source's snapshot reports the expiry, warning window and
alerted time itself, so its Cert expires cell appends the time
like the live dashboard's ("-" for an older snapshot that
carries no cert fields, or a malformed one; a snapshot without
the alerted-at field shows the days bare). A remote source's
Method / Headers cells render from the method and header names
its snapshot reports, like a local endpoint's, and its HTTP
status cell shows the expected and actual codes it reports
("expected 204, got 204"); a file source still shows real HTTP
status and Cert expires from its recorded checks, but "-" for
Method and Headers, since a history file carries no endpoint
config. The Latency p50 / p95 / p99 column is the
nearest-rank percentiles over the last 24 hours of recorded
latencies, ending in the sample size ("12.0 / 45.0 / 90.0 ms
(3 checks)"), from the same `latency_percentiles_text` the
dashboard reads, so the two pages can never disagree — "-"
when the endpoint has no recorded latencies in the window; a
remote source's figures end in the count its snapshot carries
beside the percentiles, and stay bare when an older snapshot
carries none. The
Latency p95 alert column sits right after the percentiles, from
the same `endpoint_latency_p95_alert_text` the dashboard reads,
so the two pages can never disagree — "ALERT 812.3 > 400 ms"
when the windowed p95 crosses the endpoint's
`latency_p95_threshold_ms`, "p95 210.0 / 400 ms" when it is
inside it, "400 ms (no data)" when it has a threshold but no
recorded latencies in the window, "-" when it has no threshold.
A static snapshot carries no alert records, so no "alerted" time
is appended, unlike the live dashboard; a remote source's alert
columns render from the threshold / alert / checks its snapshot
reports, like a local endpoint's ("-" for an older snapshot that
carries none), while a file source's endpoints carry no config,
so they show "-". The Down since column is the same figure the dashboard
shows, from the same `History.down_since()` — the duration from
the first failed check in the current run of failures (unconfirmed
failures included) to the page's generated time, "-" when the
endpoint is not DOWN. The Alert at column is the endpoint's own
`alert_threshold` (the flap threshold in effect when it sets none)
and the Cooldown column is its `alert_cooldown_s` ("-" when it
never re-pages); a static snapshot carries no alert records, so
for a local source, unlike the live dashboard, it cannot show the
time until the next re-page while an endpoint is DOWN — it shows
the configured cooldown, the same value the dashboard shows for a
recovered endpoint. A remote source's snapshot reports its outage
start, fail streak, threshold, cooldown and paged time itself, so
its Down since / Fail streak / Alert at / Cooldown cells render
like a local endpoint's, countdown included ("-" / 0 / the default
threshold for an older snapshot that carries no down-alert fields,
or a malformed one; a snapshot without the paged-time field shows
the cooldown bare). The output
has no external references (no scripts, stylesheets, images or links
to other hosts), so the file works from any static host or straight
off disk. It is a snapshot: regenerate it to update it.

`write_status_page` writes the page atomically, like history
persistence does, so a reader never sees a half-written file.
"""

from __future__ import annotations

import html
import os
import time

from .server import (endpoint_alert_at_text, endpoint_cert_expiry_text,
                     endpoint_check_interval_text, endpoint_cooldown_text,
                     endpoint_depends_on_text, endpoint_downtime_text,
                     endpoint_headers_text,
                     endpoint_http_status_text,
                     endpoint_last_error_text,
                     endpoint_latency_budget_text,
                     endpoint_latency_p95_alert_text,
                     endpoint_latency_p99_alert_text,
                     endpoint_maintenance_text, endpoint_method_text,
                     endpoint_p95_window_hours,
                     endpoint_retries_text, endpoint_sla_breach_text,
                     format_duration, latency_percentiles_text,
                     latency_sparkline)

# How many recent incidents to list per endpoint.
DEFAULT_INCIDENT_LIMIT = 5


def recent_incidents(history, name, limit=DEFAULT_INCIDENT_LIMIT,
                     now=None):
    """Recent outage incidents for an endpoint, newest first.

    Consecutive confirmed-down checks form one incident: it starts
    at the first down check and ends at the first passing check
    after it (the recovery). An incident still in progress at the
    end of the recorded history has `end` None and `ongoing` True.
    Skips, unconfirmed failures and maintenance rounds are not
    outages and neither start nor end an incident — a skip in the
    middle of a run of downs does not split it, and a recovery must
    be a real passing check.

    The grouping lives on History so the dashboard API can report
    the same incidents; this is a thin wrapper over it. `now` is
    the reference time an ongoing incident's duration runs to —
    the status page passes its generated time, so the list and
    the histogram over it share one reference time.
    """
    return history.recent_incidents(name, limit=limit, now=now)


def endpoint_status(history, name):
    """Current status string for an endpoint, same as the dashboard:
    UP / DOWN / SKIPPED / MAINTENANCE / UNKNOWN. A failure below the
    flap threshold still shows UP — the outage is not confirmed."""
    cur = history.current(name)
    if cur is None:
        return "UNKNOWN"
    if cur.get("maintenance", False):
        return "MAINTENANCE"
    if cur.get("skipped", False):
        return "SKIPPED"
    return "UP" if (cur["ok"] or cur.get("unconfirmed", False)) else "DOWN"


def _fmt_time(epoch):
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(epoch))


def _fmt_duration(seconds):
    if seconds < 60:
        return f"{seconds:.0f}s"
    if seconds < 3600:
        return f"{seconds / 60:.1f}m"
    return f"{seconds / 3600:.1f}h"


def _render_source(history, endpoints, generated, label=None,
                   latency_p95_window_hours=24):
    """Render one source's banner, endpoint table and incidents.

    A source is one healthcheck instance's history: the same status,
    uptime and incident-grouping rules apply to every source, so a
    second source's endpoints are judged exactly like the local
    ones. `label` names the source in the page; None means the page
    has a single source, so no heading is added and the output is
    the same as before extra sources existed.
    `latency_p95_window_hours` is the window the Latency p50 / p95 /
    p99 column and the Latency p95 alert column read (24 by default
    — the configured default, so the page agrees with the dashboard).
    """
    rows = []
    incident_sections = []
    down_count = 0
    for ep in endpoints:
        name = ep["name"]
        status = endpoint_status(history, name)
        if status == "DOWN":
            down_count += 1
        uptime = history.uptime_pct(name)
        up_24h = history.uptime_pct_window(name, 24 * 3600, now=generated)
        up_7d = history.uptime_pct_window(name, 7 * 24 * 3600, now=generated)
        # The 30-day figure comes from the same
        # `uptime_pct_window` the API reports as `uptime_30d_pct`
        # (and the same math `window_summary` uses for a local
        # history), rather than `window_summary` itself: a remote
        # source carries no per-check records, so `window_summary`
        # would report no data for it while the remote's own
        # reported 30-day figure is available here.
        up_30d = history.uptime_pct_window(name, 30 * 24 * 3600,
                                           now=generated)
        cur = history.current(name)
        if cur is None or cur.get("maintenance", False) \
                or cur.get("skipped", False):
            latency, last = "-", "-"
        else:
            latency = f"{cur['latency_ms']:.1f} ms"
            last = _fmt_time(cur["checked_at"])
        if cur is not None and cur.get("skipped", False):
            status_detail = f" — {html.escape(cur.get('error') or '')}"
        else:
            status_detail = ""
        # How long the current outage has lasted, exactly as the
        # dashboard shows it: from the first failed check in the
        # current run (unconfirmed failures included) to the
        # page's generated time, from the same
        # `History.down_since()` the dashboard reads, so the two
        # can never disagree. "-" when the endpoint is not DOWN —
        # a still-UP endpoint with 1 or 2 failures shows its
        # streak in the next column instead.
        since = history.down_since(name)
        down_text = (format_duration(generated - since)
                     if status == "DOWN" and since is not None else "-")
        up = f"{uptime:.1f}%" if uptime is not None else "-"
        day = f"{up_24h:.1f}%" if up_24h is not None else "-"
        week = f"{up_7d:.1f}%" if up_7d is not None else "-"
        month = f"{up_30d:.1f}%" if up_30d is not None else "-"
        cls = ("up" if status == "UP" else "down" if status == "DOWN"
               else "skipped" if status == "SKIPPED"
               else "maintenance" if status == "MAINTENANCE" else "")
        # Alert at / Cooldown, next to the Fail streak, exactly as
        # the dashboard shows them — from the same helpers, so the
        # two pages can never disagree: the endpoint's own
        # `alert_threshold` (the flap threshold, 3 by default, when
        # it sets none — the CLI resolves the configured flap
        # threshold onto the endpoint before the page is written,
        # so a plain render falls back to the default), so the
        # streak next to it says how close the endpoint is to
        # paging; and its `alert_cooldown_s` ("300 s", "-" when it
        # never re-pages and alerts exactly once per outage). A
        # static snapshot has no alert records, so for a local
        # source there is no live re-alert countdown to append
        # while the endpoint is DOWN — the configured cooldown is
        # what the page shows, the same value the dashboard shows
        # once the endpoint has recovered; a remote source's
        # snapshot reports its threshold, cooldown and paged
        # time, and those read back, so its cells render like a
        # local endpoint's, countdown included.
        alert_at = endpoint_alert_at_text(history, ep)
        cooldown_text = endpoint_cooldown_text(
            history, ep, status, now=generated)
        # Method / Headers / HTTP status / Cert expires, right
        # after the Cooldown column, exactly as the dashboard
        # shows them — from the same helpers the dashboard reads,
        # so the two pages can never disagree. Method is "-" when
        # the endpoint uses the default GET (and for TCP
        # endpoints, which have no method); Headers lists only
        # the header names, never the values ("-" when it sends
        # none); HTTP status is "-" when no status was ever
        # returned; Cert expires is "-" when no certificate was
        # ever seen (plain http / tcp, never-checked, or a check
        # that could not read the peer certificate). A static
        # snapshot carries no cert-alert records, so no "alerted"
        # time is appended for a local source, unlike the live
        # dashboard; a remote source's snapshot reports the
        # expiry, warning window and alerted time itself, and
        # they read back, so its cell appends the time too. A
        # remote source's snapshot also reports its method,
        # header names and expected status, and those read back,
        # so its Method / Headers cells render like a local
        # endpoint's and its HTTP status cell shows the expected
        # and actual codes ("expected 204, got 204"); a file
        # source still shows its recorded
        # HTTP status and cert expiry, but "-" for Method and
        # Headers, since a history file carries no config.
        method_text = endpoint_method_text(ep, history=history)
        headers_text = endpoint_headers_text(ep, history=history)
        http_status = endpoint_http_status_text(
            ep, cur, history=history)
        cert_text = endpoint_cert_expiry_text(history, name, ep,
                                              now=generated)
        # Latency p50 / p95 / p99 over the endpoint's window,
        # ending in the sample size ("12.0 / 45.0 / 90.0 ms (3
        # checks)"), from the same helper the dashboard reads,
        # so the two pages can never disagree — "-" when the
        # endpoint has no recorded latencies in the window
        # (never checked, only skips / maintenance); a remote
        # source's figures end in the count its snapshot carries
        # beside the percentiles, bare when it carries none.
        p95_window = endpoint_p95_window_hours(
            ep, latency_p95_window_hours, history=history)
        pct_text = latency_percentiles_text(
            history, name, now=generated,
            window_hours=p95_window)
        # Latency p95 alert, right after the percentiles and before
        # the sparkline, in the same order as the dashboard — from
        # the same `endpoint_latency_p95_alert_text` the dashboard
        # reads, so the two pages can never disagree. "ALERT 812.3
        # > 400 ms (3 checks)" when the windowed p95 crosses the
        # endpoint's `latency_p95_threshold_ms`, "p95 210.0 / 400
        # ms (3 checks)" when it is inside it, "400 ms (no data)
        # (0 checks)" when it has a threshold but no recorded
        # latencies in the window, "-" when it has no threshold —
        # the count is the readings behind the figure, as on the
        # dashboard. A static snapshot carries no alert records,
        # so no "alerted" time is appended, unlike the live
        # dashboard. A remote source renders the threshold /
        # alert / checks its snapshot reports, like a local
        # endpoint ("-" for an older snapshot without them); a
        # file source's recorded latencies still cannot supply
        # a threshold, so it shows "-".
        p95_alert_text = endpoint_latency_p95_alert_text(
            history, ep, now=generated,
            window_hours=p95_window, sample_size=True)
        # Latency p99 alert, right after the p95 alert and before
        # the sparkline, in the same order as the dashboard — from
        # the same `endpoint_latency_p99_alert_text` the dashboard
        # reads, so the two pages can never disagree. "ALERT
        # 2012.3 > 1500 ms (3 checks)" when the windowed p99
        # crosses the endpoint's `latency_p99_threshold_ms`,
        # "p99 210.0 / 1500 ms (3 checks)" when it is inside it,
        # "1500 ms (no data) (0 checks)" when it has a threshold
        # but no recorded latencies in the window, "-" when it
        # has no threshold. The p99 is judged
        # over the same window as the p95, so the two columns can
        # never disagree about the window. A static snapshot
        # carries no alert records, so no "alerted" time is
        # appended, unlike the live dashboard. A remote source
        # renders its snapshot's reported p99 state, exactly as
        # the p95 column does; a file source shows "-".
        p99_alert_text = endpoint_latency_p99_alert_text(
            history, ep, now=generated,
            window_hours=p95_window, sample_size=True)
        # Latency budget / Check every / Retries, right after
        # Latency and before the percentiles, in the same order
        # as the dashboard — from the same helpers the dashboard
        # reads, so the two pages can never disagree. The budget
        # is the endpoint's `max_latency_ms` ("-" when it has
        # none); Check every is its `check_interval_s` ("-" when
        # it uses the global interval); Retries is the retries
        # spent on the most recent recorded check ("-" when never
        # checked). A remote source's snapshot reports its
        # interval, budget and retries, and those read back, so
        # its cells render like a local endpoint's; a file
        # source still shows its recorded retries but "-" for
        # budget and interval, since a history file carries no
        # endpoint config.
        budget_text = endpoint_latency_budget_text(
            ep, history=history)
        interval_text = endpoint_check_interval_text(
            ep, history=history)
        retries_text = endpoint_retries_text(
            cur, ep=ep, history=history)
        # Last error, right after the latency sparkline and before
        # Last check, exactly as the dashboard shows it — from the
        # same helper the dashboard reads, so the two pages can
        # never disagree. The error string of the most recent
        # failed check that actually ran ("-" when the endpoint
        # never failed); it stays after a later success, so a
        # recovered endpoint still shows why it last failed. A
        # remote source renders the error its snapshot reports,
        # like a local endpoint's ("-" for an older snapshot
        # that carries none, or a malformed one); a file source
        # shows its recorded failure, like a local one.
        last_error_text = endpoint_last_error_text(history, name)
        # Depends on / Maintenance, right after Cert expires and
        # before Uptime, exactly as the dashboard shows them — from
        # the same helpers the dashboard reads, so the two pages
        # can never disagree. Depends on is the name from
        # `depends_on` ("-" when the endpoint has no dependency);
        # Maintenance is the endpoint's declared windows ("Sat
        # 02:00–04:00", several joined with "; ", "-" when it
        # declares none). A remote source's snapshot reports its
        # dependency and windows, and those read back, so its
        # cells render like a local endpoint's; a file source
        # shows "-" for both, since a history file carries no
        # endpoint config.
        depends_text = endpoint_depends_on_text(ep, history=history)
        maintenance_text = endpoint_maintenance_text(
            ep, history=history)
        # Downtime in the last 30 days, right after Uptime 30d —
        # the outage time inside the same window the 30d uptime
        # covers, from the same helper the API's
        # `downtime_30d_seconds` is built on, so the page can never
        # disagree with it: "1h 23m", "-" when the endpoint
        # recorded no downtime in the window (never down, or never
        # checked). A remote source's snapshot carries no per-check
        # records, so it always shows "-"; a file source shows its
        # recorded downtime, like a local one.
        downtime_text = endpoint_downtime_text(history, name,
                                               now=generated)
        # SLA breach, right after Last error and before Last
        # check, exactly as the dashboard shows it — from the
        # same helper the dashboard reads, so the two pages can
        # never disagree. "BREACH -X.Xpp" when the endpoint is
        # below its `sla_target` in the page's calendar month
        # ("-" when it has no target, no data in the month, or
        # meets the target). A static snapshot carries no alert
        # records, so no "alerted" time is appended for a local
        # source, unlike the live dashboard; a remote source's
        # snapshot reports its target, breach, shortfall and
        # alerted time, and those read back, so its cell renders
        # like a local endpoint's, alerted time included.
        sla_text = endpoint_sla_breach_text(history, endpoints, name,
                                            now=generated)
        rows.append(
            f"<tr><td>{html.escape(name)}</td>"
            f"<td class=\"{cls}\">{status}{status_detail}</td>"
            f"<td>{down_text}</td>"
            f"<td>{history.consecutive_failures(name)}</td>"
            f"<td>{alert_at}</td>"
            f"<td>{cooldown_text}</td>"
            f"<td>{html.escape(method_text)}</td>"
            f"<td>{html.escape(headers_text)}</td>"
            f"<td>{html.escape(http_status)}</td>"
            f"<td>{html.escape(cert_text)}</td>"
            f"<td>{html.escape(depends_text)}</td>"
            f"<td>{html.escape(maintenance_text)}</td>"
            f"<td>{up}</td><td>{day}</td><td>{week}</td><td>{month}</td><td>{downtime_text}</td><td>{latency}</td>"
            f"<td>{html.escape(budget_text)}</td>"
            f"<td>{html.escape(interval_text)}</td>"
            f"<td>{html.escape(retries_text)}</td>"
            f"<td>{html.escape(pct_text)}</td>"
            f"<td>{html.escape(p95_alert_text)}</td>"
            f"<td>{html.escape(p99_alert_text)}</td>"
            f"<td>{latency_sparkline(history, name)}</td>"
            f"<td>{html.escape(last_error_text)}</td>"
            f"<td>{html.escape(sla_text)}</td><td>{last}</td></tr>"
        )
        incidents = recent_incidents(history, name, now=generated)
        if incidents:
            items = []
            for incident in incidents:
                start = _fmt_time(incident["start"])
                if incident["ongoing"]:
                    end = "ongoing"
                else:
                    end = _fmt_time(incident["end"])
                items.append(
                    f"<li>{start} – {end} "
                    f"({_fmt_duration(incident['duration_s'])}, "
                    f"{incident['checks']} failed check"
                    f"{'s' if incident['checks'] != 1 else ''})</li>")
            # The endpoint's duration histogram over exactly these
            # incidents — the same 7 log-spaced buckets the
            # --incidents text report prints and the dashboard
            # shows, from History.incident_duration_histogram()
            # with the same limit, so the histogram can never
            # disagree with the incidents listed above it.
            histogram = history.incident_duration_histogram(
                name, limit=DEFAULT_INCIDENT_LIMIT, now=generated)
            buckets = ", ".join(
                f"{html.escape(bucket['label'])}: {bucket['count']}"
                for bucket in histogram)
            incident_sections.append(
                f"<h3>{html.escape(name)}</h3><ul>{''.join(items)}</ul>"
                f"<p>Duration histogram: {buckets}</p>")
    body = "\n".join(rows) or \
        "<tr><td colspan=\"28\">No endpoints configured.</td></tr>"
    if down_count:
        banner = (f"<p class=\"banner down\">{down_count} endpoint"
                  f"{'s' if down_count != 1 else ''} down</p>")
    else:
        banner = "<p class=\"banner up\">All systems operational</p>"
    incidents_html = ("\n".join(incident_sections)
                      if incident_sections
                      else "<p>No incidents recorded.</p>")
    table = (
        "<table><tr><th>Endpoint</th><th>Status</th><th>Down since</th>"
        "<th>Fail streak</th>"
        "<th>Alert at</th><th>Cooldown</th>"
        "<th>Method</th><th>Headers</th><th>HTTP status</th>"
        "<th>Cert expires</th><th>Depends on</th><th>Maintenance</th><th>Uptime</th>"
        "<th>Uptime 24h</th><th>Uptime 7d</th><th>Uptime 30d</th><th>Downtime 30d</th><th>Latency</th>"
        "<th>Latency budget</th><th>Check every</th><th>Retries</th>"
        "<th>Latency p50 / p95 / p99</th>"
        "<th>Latency p95 alert</th>"
        "<th>Latency p99 alert</th>"
        "<th>Latency history</th><th>Last error</th>"
        "<th>SLA breach</th>"
        "<th>Last check</th></tr>\n"
        f"{body}</table>")
    if label is None:
        return (f"{banner}\n{table}\n<h2>Recent incidents</h2>\n"
                f"{incidents_html}")
    return (f"<h2>{html.escape(label)}</h2>\n{banner}\n{table}\n"
            f"<h3>Recent incidents</h3>\n{incidents_html}")


def render_status_page(history, endpoints, now=None, extra_sources=None,
                       latency_p95_window_hours=24):
    """Render the whole status page as one self-contained HTML string.

    `now` is epoch seconds and defaults to the current time; pass it
    in tests to pin the generated timestamp. `extra_sources` is a
    list of `(label, history, endpoints)` tuples — a second (or
    further) healthcheck instance's persisted history, merged into
    the same page under its own labelled section, with its endpoints
    attributed to that source. With no extra sources the page is
    exactly the single-source page as before.
    `latency_p95_window_hours` is the window the Latency p50 / p95 /
    p99 column and the Latency p95 alert column read (24 by default
    — the configured default, so the page agrees with the dashboard).
    """
    generated = time.time() if now is None else now
    if not extra_sources:
        sections = _render_source(history, endpoints, generated,
                                  latency_p95_window_hours=
                                  latency_p95_window_hours)
    else:
        parts = [_render_source(history, endpoints, generated,
                                label="local",
                                latency_p95_window_hours=
                                latency_p95_window_hours)]
        for label, src_history, src_endpoints in extra_sources:
            parts.append(_render_source(src_history, src_endpoints,
                                        generated, label=label,
                                        latency_p95_window_hours=
                                        latency_p95_window_hours))
        sections = "\n".join(parts)
    return f"""<!doctype html>
<html><head><meta charset="utf-8"><title>healthcheck status</title>
<style>body{{font-family:sans-serif;max-width:720px;margin:2em auto}}table{{border-collapse:collapse;width:100%}}th,td{{border:1px solid #ccc;padding:6px 10px;text-align:left}}.up{{color:green;font-weight:bold}}.down{{color:red;font-weight:bold}}.skipped{{color:#b8860b;font-weight:bold}}.maintenance{{color:#6a5acd;font-weight:bold}}.banner{{font-size:1.2em}}</style>
</head><body><h1>Status</h1>
{sections}
<p>Generated {_fmt_time(generated)} — static snapshot; regenerate to update.</p></body></html>"""


def write_status_page(history, endpoints, path, now=None,
                      extra_sources=None, latency_p95_window_hours=24):
    """Render the status page and write it atomically to `path`.

    Writes to a temp file in the same directory, fsyncs, then
    renames, so a reader never sees a half-written page. Returns
    the path written. `extra_sources` is passed through to
    `render_status_page` — see there. `latency_p95_window_hours`
    is the window the Latency p50 / p95 / p99 column and the
    Latency p95 alert column read, passed through the same way.
    """
    page = render_status_page(history, endpoints, now=now,
                              extra_sources=extra_sources,
                              latency_p95_window_hours=
                              latency_p95_window_hours)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(page)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)
    return path
