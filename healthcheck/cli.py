"""healthcheck CLI: check endpoints on a schedule, serve the dashboard.

Alerts are log lines, plus an optional webhook: when an endpoint changes
state, a JSON payload is POSTed to the configured webhook URL (see
`webhook_url` in the config, or --webhook-url). An `alert_digest`
block in the config batches confirmed changes into a periodic
digest instead of (or in addition to) one webhook per change — see
healthcheck.digest. No SMS: a digest configured with `email_to`
renders a MIME message and delivers it over SMTP when `smtp_host`
is set (or the HEALTHCHECK_SMTP_* env vars); with no SMTP host the
rendered message is logged instead, so an operator can pipe it to
sendmail.
Run it under whatever supervisor you already use and watch the logs.
"""

from __future__ import annotations

import argparse
import ipaddress
import dataclasses
import json
import logging
import math
import re
import signal
import threading
import time
from urllib.parse import urlsplit

from . import __version__
from .alerts import (CertExpiryAlerter, LatencyP95Alerter,
                     LatencyP99Alerter, SlaBreachAlerter,
                     WebhookAlerter)
from .checker import (check_endpoint_with_retry, maintenance_result,
                      normalize_headers, normalize_http_method,
                      skipped_result)
from .digest import DigestAlerter, validate_digest_config
from .flap import DEFAULT_THRESHOLD, FlapDetector, validate_threshold
from .incidents import (incidents_report, render_incidents_report,
                        render_incidents_report_csv,
                        render_incidents_report_json)
from .maintenance import (active_window, summarize_window,
                          validate_maintenance_windows)
from .remote import fetch_remote_status
from .server import (cert_expiry_snapshot, downtime_snapshot,
                     healthz_payload_from_history,
                     latency_p95_snapshot,
                     latency_p99_snapshot,
                     readyz_payload_from_history,
                     render_cert_expiry_report,
                     render_cert_expiry_report_csv,
                     render_cert_expiry_report_json,
                     render_downtime_report, render_downtime_report_csv,
                     render_downtime_report_json,
                     render_latency_p95_report,
                     render_latency_p95_report_csv,
                     render_latency_p95_report_json,
                     render_latency_p99_report,
                     render_latency_p99_report_csv,
                     render_latency_p99_report_json,
                     render_uptime_report,
                     render_uptime_report_csv,
                     render_uptime_report_json,
                     serve, sla_snapshot, status_payload_from_history,
                     uptime_snapshot)
from .sla import (breaches, monthly_detail, monthly_uptime, parse_month,
                  render_sla_report, render_sla_report_csv,
                  render_sla_report_json, sla_report, validate_sla_targets)
from .statuspage import write_status_page
from .store import History

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("healthcheck")


def load_config(path):
    with open(path, encoding="utf-8") as fh:
        cfg = json.load(fh)
    endpoints = cfg.get("endpoints", [])
    for ep in endpoints:
        if "name" not in ep or "type" not in ep:
            raise ValueError(f"endpoint missing name/type: {ep!r}")
        if ep["type"] == "http" and "url" not in ep:
            raise ValueError(f"http endpoint missing url: {ep!r}")
        if ep["type"] == "tcp" and ("host" not in ep or "port" not in ep):
            raise ValueError(f"tcp endpoint missing host/port: {ep!r}")
    validate_dependencies(endpoints)
    validate_body_assertions(endpoints)
    validate_expect_status(endpoints)
    validate_http_methods(endpoints)
    validate_request_headers(endpoints)
    validate_latency_budgets(endpoints)
    validate_latency_p95_thresholds(endpoints)
    validate_latency_p99_thresholds(endpoints)
    validate_latency_p95_window_overrides(endpoints)
    validate_cert_expiry_warnings(endpoints)
    validate_interval_seconds(cfg)
    validate_history(cfg)
    validate_tcp_ports(endpoints)
    validate_tcp_hosts(endpoints)
    validate_http_urls(endpoints)
    validate_endpoint_timeouts(endpoints)
    validate_check_intervals(endpoints)
    validate_retry_settings(cfg, endpoints)
    validate_maintenance_windows(endpoints)
    validate_sla_targets(endpoints)
    validate_endpoint_webhooks(endpoints)
    validate_alert_thresholds(endpoints)
    validate_alert_cooldowns(cfg)
    validate_status_page_sources(cfg)
    if "flap_threshold" in cfg:
        validate_threshold(cfg["flap_threshold"])
    if "latency_p95_window_hours" in cfg:
        validate_latency_p95_window_hours(cfg["latency_p95_window_hours"])
    if "alert_digest" in cfg:
        validate_digest_config(cfg["alert_digest"])
    return cfg


def reload_config(path, args, current_cfg):
    """Load the config file again, returning the new config.

    A bad edit must never take the monitor down: if the file is
    missing, unreadable, or fails validation, a warning is logged
    and the current config is returned unchanged (identity — the
    caller checks `is` to tell a reload from a no-op).
    """
    try:
        return load_config(path)
    except (OSError, ValueError) as exc:
        log.warning("config reload from %s failed (%s); keeping the "
                    "current config", path, exc)
        return current_cfg


def install_reload_handler(reload_requested):
    """Install a SIGHUP handler that flags a config reload.

    The handler only sets an event; the checker loop applies the
    reload before its next round, so a reload never interrupts a
    check in progress. Signals can only be installed from the main
    thread, and SIGHUP does not exist on Windows — where either
    applies, this logs a warning and returns False instead of
    crashing, and the monitor runs without hot-reload.
    """
    def handler(signum, frame):
        reload_requested.set()
        log.info("SIGHUP received; config reloads before the next "
                 "check round")

    try:
        signal.signal(signal.SIGHUP, handler)
    except (AttributeError, OSError, ValueError) as exc:
        log.warning("could not install SIGHUP handler (%s); config "
                    "reload unavailable", exc)
        return False
    return True


def validate_status_page_sources(cfg):
    """Normalize the `status_page_sources` config key.

    Each entry is {"label": ..., "path": ...} for another instance's
    persisted history file, or {"label": ..., "url": ...} for a
    remote instance's GET /api/status. A bad entry — not an object,
    no usable label, both or neither of path/url, a non-http(s) url,
    an unknown key, a duplicate label — is logged as a warning and
    skipped, never fatal: a bad second source must never take the
    monitor down, the same rule as a bad edit on a SIGHUP reload.
    Returns the normalized list, and stores it back in cfg so
    callers and reloads see the same shape.
    """
    raw = cfg.get("status_page_sources", [])
    if not isinstance(raw, list):
        log.warning("status_page_sources must be a list, not %s; "
                    "ignoring it", type(raw).__name__)
        cfg["status_page_sources"] = []
        return []
    sources, seen = [], set()
    for entry in raw:
        if not isinstance(entry, dict):
            log.warning("status_page_sources entry %r is not an "
                        "object; skipping it", entry)
            continue
        label = entry.get("label")
        if not isinstance(label, str) or not label.strip():
            log.warning("status_page_sources entry %r has no label; "
                        "skipping it", entry)
            continue
        label = label.strip()
        if label in seen:
            log.warning("status_page_sources label %r is duplicated; "
                        "keeping the first entry", label)
            continue
        keys = set(entry)
        if keys - {"label", "path", "url"}:
            log.warning("status_page_sources entry for %r has unknown "
                        "keys %s; skipping it", label,
                        sorted(keys - {"label", "path", "url"}))
            continue
        path, url = entry.get("path"), entry.get("url")
        if (path is None) == (url is None):
            log.warning("status_page_sources entry for %r needs exactly "
                        "one of path/url; skipping it", label)
            continue
        if path is not None:
            if not isinstance(path, str) or not path.strip():
                log.warning("status_page_sources entry for %r has a "
                            "bad path %r; skipping it", label, path)
                continue
            source = {"label": label, "path": path.strip()}
        else:
            if (not isinstance(url, str) or not url.strip()
                    or not url.strip().startswith(("http://", "https://"))):
                log.warning("status_page_sources entry for %r has a "
                            "bad url %r; skipping it", label, url)
                continue
            source = {"label": label, "url": url.strip()}
        seen.add(label)
        sources.append(source)
    cfg["status_page_sources"] = sources
    return sources


def merged_status_page_sources(cfg, args):
    """Config-file status page sources merged with --status-page-source.

    The config list comes first; a CLI flag with the same label as a
    config entry replaces it (the flag wins), and a new label is
    appended. Returns a list of {"label", "path"|"url"} dicts.
    Raises ValueError on a bad CLI spec — the caller reports it.
    `cfg` is expected to be a loaded config (see
    `validate_status_page_sources`); a hand-built config without
    the key simply contributes nothing.
    """
    merged = {src["label"]: dict(src)
              for src in cfg.get("status_page_sources", [])}
    for spec in getattr(args, "status_page_source", None) or []:
        label, src = parse_status_page_source(spec)
        if src.startswith(("http://", "https://")):
            merged[label] = {"label": label, "url": src}
        else:
            merged[label] = {"label": label, "path": src}
    return list(merged.values())


def load_status_page_source(label, src, cfg):
    """Load one status-page source as (label, history, endpoints).

    A remote (http(s)) source is scraped via fetch_remote_status;
    anything else is read as a persisted history file. A missing,
    corrupt, or unreachable source logs a warning and renders
    empty instead of taking the page down.
    """
    if src.startswith(("http://", "https://")):
        # A remote instance: scrape its GET /api/status.
        # Unreachable or bad data logs a warning and renders
        # empty, like a missing history file — a bad second
        # source must never take down the page.
        src_history = fetch_remote_status(src)
        if src_history is None:
            src_history = History(maxlen=cfg.get("history", 100))
        src_endpoints = [{"name": name}
                         for name in src_history.names()]
        log.info("status page source %r fetched from %s "
                 "(%d endpoints)", label, src, len(src_endpoints))
    else:
        # A missing or corrupt second history logs a warning and
        # renders empty, like the primary one — a bad second
        # source must never take down the whole page.
        src_history = load_history(src, maxlen=cfg.get("history", 100))
        src_endpoints = [{"name": name}
                         for name in src_history.names()]
        log.info("status page source %r loaded from %s "
                 "(%d endpoints)", label, src, len(src_endpoints))
    return label, src_history, src_endpoints


def validate_endpoint_webhooks(endpoints):
    """Reject bad per-endpoint `webhook` entries at config load.

    An endpoint may name its own webhook URL, so its alerts go to a
    different channel than the global `webhook_url` (see
    endpoint_webhooks). A bad value is rejected here rather than
    failing every alert — the monitor refuses to start with a
    webhook it can never deliver to. Raises ValueError with a
    clear message.
    """
    for ep in endpoints:
        url = ep.get("webhook")
        if url is None:
            continue
        if (not isinstance(url, str) or not url
                or not url.startswith(("http://", "https://"))):
            raise ValueError(
                f"endpoint {ep['name']!r}: webhook must be an "
                f"http(s) URL, not {url!r}")


def validate_alert_thresholds(endpoints):
    """Reject bad `alert_threshold` entries at config load.

    An endpoint may declare how many consecutive failures must
    pile up before its outage pages (default: the flap threshold
    — see `endpoint_alert_threshold`). Any endpoint type can set
    one, and the value must be a positive integer (a count of
    checks, not a bool, not a float, not a string). Raises
    ValueError with a clear message; the monitor refuses to start
    rather than run with a threshold it can never reach.
    """
    for ep in endpoints:
        value = ep.get("alert_threshold")
        if value is None:
            continue
        if (isinstance(value, bool) or not isinstance(value, int)
                or value < 1):
            raise ValueError(
                f"endpoint {ep['name']!r}: alert_threshold must be a "
                f"positive integer, not {value!r}")


def endpoint_alert_threshold(ep, flap_threshold_value):
    """Consecutive failures before `ep`'s outage pages: its own
    `alert_threshold` when set, else the flap threshold in effect.

    The flap threshold still decides up/down state — an endpoint
    flips to DOWN once it is reached — but the alert waits until
    the run reaches this threshold, so a noisy endpoint can page
    later than it flips (or, with a lower value, at confirmation,
    like before)."""
    value = ep.get("alert_threshold")
    if value is not None:
        return value
    return flap_threshold_value


def parse_alert_threshold(spec):
    """Parse a --alert-threshold NAME=N spec.

    The name is an endpoint in the config; the threshold is how
    many consecutive failures must pile up before that endpoint's
    outage pages (see `endpoint_alert_threshold`). A spec without
    '=', an empty name, or a threshold that is not a positive
    integer is rejected. Raises ValueError with a clear message.
    """
    if "=" not in spec:
        raise ValueError(
            f"--alert-threshold needs NAME=N, got {spec!r}")
    name, threshold = spec.split("=", 1)
    name = name.strip()
    threshold = threshold.strip()
    if not name or not threshold:
        raise ValueError(
            f"--alert-threshold needs a non-empty name and threshold, "
            f"got {spec!r}")
    try:
        value = int(threshold)
    except ValueError:
        raise ValueError(
            f"--alert-threshold threshold must be a positive integer, "
            f"got {threshold!r}") from None
    if str(value) != threshold or value < 1:
        raise ValueError(
            f"--alert-threshold threshold must be a positive integer, "
            f"got {threshold!r}")
    return name, value


def apply_alert_threshold_overrides(cfg, args):
    """Apply --alert-threshold flags to the config's endpoints.

    Each flag sets (or replaces) the endpoint's `alert_threshold` —
    the flag wins over the config file, like --flap-threshold and
    --webhook-url do for their settings. A flag naming an endpoint
    that is not in the config is rejected, so a typo does not
    silently do nothing. `args` may be a namespace without the
    attribute (tests build their own) — then there is nothing to
    apply. Raises ValueError with a clear message.
    """
    specs = getattr(args, "alert_threshold", None) or []
    if not specs:
        return
    by_name = {ep["name"]: ep for ep in cfg.get("endpoints", [])}
    for spec in specs:
        name, value = parse_alert_threshold(spec)
        if name not in by_name:
            raise ValueError(
                f"--alert-threshold names unknown endpoint {name!r}")
        by_name[name]["alert_threshold"] = value


def resolve_alert_thresholds(cfg, args):
    """Fill in every endpoint's effective `alert_threshold`.

    An endpoint without one pages at the flap threshold in effect
    (the --flap-threshold flag, the config file's flap_threshold,
    or the default 3), so the dashboard and GET /api/status can
    read the number straight off the endpoint instead of
    re-deriving the default — and a SIGHUP reload that changes
    the flap threshold re-resolves it the same way. Runs after
    the --alert-threshold flags are applied, so a flag still wins
    over the default for its endpoint.
    """
    default = flap_threshold(cfg, args)
    for ep in cfg.get("endpoints", []):
        if ep.get("alert_threshold") is None:
            ep["alert_threshold"] = default


def validate_alert_cooldowns(cfg):
    """Reject bad `alert_cooldown_s` entries at config load.

    An endpoint may declare how long must pass between pages for
    the same outage (see `endpoint_alert_cooldown`): while it
    stays down it pages again once that many seconds have passed
    since its last down alert. The value may also be set globally
    in the config (`alert_cooldown_s` at the top level) as the
    default for endpoints without their own. Either value must be
    a finite positive number of seconds (an integer or a float,
    not a bool, not a string). An endpoint without one never
    re-pages —
    it alerts exactly once per outage, like before. Raises
    ValueError with a clear message; the monitor refuses to start
    rather than run with a cooldown it can never wait out.
    """
    global_value = cfg.get("alert_cooldown_s")
    if global_value is not None and (
            isinstance(global_value, bool)
            or not isinstance(global_value, (int, float))
            or not math.isfinite(global_value)
            or global_value <= 0):
        raise ValueError(
            f"alert_cooldown_s must be a positive number of "
            f"seconds, not {global_value!r}")
    for ep in cfg.get("endpoints", []):
        value = ep.get("alert_cooldown_s")
        if value is None:
            continue
        if (isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(value)
                or value <= 0):
            raise ValueError(
                f"endpoint {ep['name']!r}: alert_cooldown_s must be "
                f"a positive number of seconds, not {value!r}")


def endpoint_alert_cooldown(cfg, ep):
    """Seconds between pages for `ep`'s ongoing outage: its own
    `alert_cooldown_s` when set, else the config file's global
    `alert_cooldown_s`, else None — no re-paging, one alert per
    outage, like before."""
    value = ep.get("alert_cooldown_s")
    if value is not None:
        return value
    return cfg.get("alert_cooldown_s")


def parse_alert_cooldown(spec):
    """Parse a --alert-cooldown NAME=SECONDS spec.

    The name is an endpoint in the config; the cooldown is how
    many seconds must pass between pages for that endpoint's
    ongoing outage (see `endpoint_alert_cooldown`). A spec without
    '=', an empty name, or a cooldown that is not a finite
    positive number is rejected. Raises ValueError with a clear
    message.
    """
    if "=" not in spec:
        raise ValueError(
            f"--alert-cooldown needs NAME=SECONDS, got {spec!r}")
    name, cooldown = spec.split("=", 1)
    name = name.strip()
    cooldown = cooldown.strip()
    if not name or not cooldown:
        raise ValueError(
            f"--alert-cooldown needs a non-empty name and cooldown, "
            f"got {spec!r}")
    try:
        value = float(cooldown)
    except ValueError:
        raise ValueError(
            f"--alert-cooldown cooldown must be a number, got "
            f"{cooldown!r}") from None
    if value <= 0 or not math.isfinite(value):
        raise ValueError(
            f"--alert-cooldown cooldown must be a finite positive "
            f"number of seconds, got {cooldown!r}")
    return name, value


def apply_alert_cooldown_overrides(cfg, args):
    """Apply --alert-cooldown flags to the config's endpoints.

    Each flag sets (or replaces) the endpoint's `alert_cooldown_s`
    — the flag wins over the config file, like --alert-threshold
    does for its setting. A flag naming an endpoint that is not
    in the config is rejected, so a typo does not silently do
    nothing. `args` may be a namespace without the attribute
    (tests build their own) — then there is nothing to apply.
    Raises ValueError with a clear message.
    """
    specs = getattr(args, "alert_cooldown", None) or []
    if not specs:
        return
    by_name = {ep["name"]: ep for ep in cfg.get("endpoints", [])}
    for spec in specs:
        name, value = parse_alert_cooldown(spec)
        if name not in by_name:
            raise ValueError(
                f"--alert-cooldown names unknown endpoint {name!r}")
        by_name[name]["alert_cooldown_s"] = value


def resolve_alert_cooldowns(cfg, args):
    """Fill in every endpoint's effective `alert_cooldown_s`.

    An endpoint without one takes the config file's global
    `alert_cooldown_s` when set, else None — no re-paging — so the
    dashboard and GET /api/status can read the number straight
    off the endpoint instead of re-deriving the default, and a
    SIGHUP reload that changes the global re-resolves it the same
    way. Runs after the --alert-cooldown flags are applied, so a
    flag still wins over the global for its endpoint.
    """
    for ep in cfg.get("endpoints", []):
        if ep.get("alert_cooldown_s") is None:
            ep["alert_cooldown_s"] = cfg.get("alert_cooldown_s")


def validate_interval_seconds(cfg):
    """Reject a bad global `interval_seconds` at config load.

    The global interval is how many seconds pass between check
    rounds for every endpoint without its own `check_interval_s`
    (default 30 when absent). When present it must be a finite
    positive number (an integer or a float, not a bool, not a
    string, not null) — Python's json parses the `Infinity`/`NaN`
    literals, Infinity passes a positive check while NaN passes
    every comparison, so either would load verbatim as an
    interval the scheduler could never sleep until. Raises
    ValueError with a clear message; the monitor refuses to
    start (and a SIGHUP reload keeps the running config)
    rather than run with an interval it can never schedule.
    """
    if "interval_seconds" not in cfg:
        return
    value = cfg["interval_seconds"]
    if (isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(value)
            or value <= 0):
        raise ValueError(
            f"interval_seconds must be a finite positive number "
            f"of seconds, not {value!r}")


def validate_history(cfg):
    """Reject a bad global `history` at config load.

    `history` is how many checks are kept per endpoint (default
    100 when absent); it becomes the `maxlen` of each endpoint's
    deque. When present it must be a positive integer (not a
    bool, not a float, not a string, not null) — `null` would
    hand the deque `maxlen=None`, silently unbounded instead of
    the default 100, zero would discard every check as it is
    recorded, `true` would keep exactly one, and a float
    (including the `Infinity`/`NaN` literals Python's json
    parses), a string or a negative would only fail later, when
    the first check is recorded, as a bare TypeError/ValueError
    from deque. Raises ValueError with a clear message; the
    monitor refuses to start (and a SIGHUP reload keeps the
    running config) rather than run with a history bound it
    cannot keep.
    """
    if "history" not in cfg:
        return
    value = cfg["history"]
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(
            f"history must be a positive integer number of "
            f"checks kept per endpoint, not {value!r}")


def validate_tcp_ports(endpoints):
    """Reject a bad tcp endpoint `port` at config load.

    A tcp endpoint's `port` is handed to
    `socket.create_connection` on every check, and only its
    presence was checked before. A malformed port — zero,
    negative, above 65535, a float (including the
    `Infinity`/`NaN` literals Python's json parses), a string,
    a bool or null — therefore loaded verbatim and surfaced
    only as a failed connect on every round: the endpoint sat
    DOWN and paged forever for what is really a config typo,
    indistinguishable from the service actually being down.
    The port must be an integer between 1 and 65535. Raises
    ValueError with a clear message; the monitor refuses to
    start (and a SIGHUP reload keeps the running config)
    rather than check a port that cannot exist.
    """
    for ep in endpoints:
        if ep.get("type") != "tcp":
            continue
        value = ep.get("port")
        if (isinstance(value, bool)
                or not isinstance(value, int)
                or not 1 <= value <= 65535):
            raise ValueError(
                f"endpoint {ep['name']!r}: port must be an "
                f"integer between 1 and 65535, not {value!r}")


def validate_tcp_hosts(endpoints):
    """Reject a bad tcp endpoint `host` at config load.

    A tcp endpoint's `host` is handed to
    `socket.create_connection` on every check, and only its
    presence was checked before. A malformed host — empty or
    whitespace-padded, a URL or `host:port` pasted where a bare
    host belongs, a bracketed IPv6 literal, a number, a bool
    or null — therefore loaded verbatim and surfaced only as a
    failed connect on every round: the endpoint sat DOWN and
    paged forever for what is really a config typo,
    indistinguishable from the service actually being down.
    The host must be a bare hostname or IP address: a non-empty
    string with no whitespace, scheme, path or port, whose
    labels are hostname labels (a trailing dot is fine), a
    valid IPv4 address when it is all numbers and dots, or a
    valid unbracketed IPv6 address when it contains a colon.
    This is syntax only — no DNS lookup at load, so a name that
    merely does not resolve yet still loads and reports DOWN.
    Raises ValueError with a clear message; the monitor refuses
    to start (and a SIGHUP reload keeps the running config)
    rather than check a host that cannot exist.
    """
    for ep in endpoints:
        if ep.get("type") != "tcp":
            continue
        value = ep.get("host")
        if not _valid_tcp_host(value):
            raise ValueError(
                f"endpoint {ep['name']!r}: host must be a "
                f"non-empty hostname or IP address (no scheme, "
                f"port, path or whitespace), not {value!r}")


def _valid_tcp_host(value):
    if not isinstance(value, str) or not value:
        return False
    if value != value.strip():
        return False
    if any(c.isspace() or ord(c) < 32 or ord(c) == 127
           for c in value):
        return False
    if any(c in value for c in "/\\?#@[]*"):
        return False
    if ":" in value:
        # A colon means an IPv6 literal (host:port is the typo
        # this rejects); a zone id (`fe80::1%eth0`) is allowed.
        addr, _, zone = value.partition("%")
        if "%" in value and (not zone or "%" in zone):
            return False
        try:
            ipaddress.IPv6Address(addr)
        except ValueError:
            return False
        return True
    if "%" in value:
        return False
    name = value[:-1] if value.endswith(".") else value
    if not name or len(name) > 253:
        return False
    labels = name.split(".")
    if all(label.isdigit() for label in labels):
        # All numbers and dots claims to be an IPv4 address;
        # `999.1.1.1` is a typo, not a hostname to resolve.
        try:
            ipaddress.IPv4Address(name)
        except ValueError:
            return False
        return True
    for label in labels:
        if not 1 <= len(label) <= 63:
            return False
        if label.startswith("-") or label.endswith("-"):
            return False
        if not all(c.isalnum() or c in "-_" for c in label):
            return False
    return True


def validate_http_urls(endpoints):
    """Reject a bad http endpoint `url` at config load.

    An http endpoint's `url` is handed to urllib on every
    check, and only its presence was checked before. A
    malformed URL — a bare host with no scheme, a non-http
    scheme, no host, a non-numeric or out-of-range port,
    whitespace or control characters, a number, a bool or
    null — therefore loaded verbatim and surfaced only as a
    failed request on every round: the endpoint sat DOWN and
    paged forever for what is really a config typo,
    indistinguishable from the service actually being down.
    The URL must be an absolute http:// or https:// URL with
    a valid hostname or IP address (the same syntax rules as
    a tcp endpoint's `host`, with an IPv6 literal bracketed
    as URLs require) and, when a port is given, an integer
    port between 1 and 65535. This is syntax only — no DNS
    lookup or request at load, so a name that merely does
    not resolve yet still loads and reports DOWN. Raises
    ValueError with a clear message; the monitor refuses to
    start (and a SIGHUP reload keeps the running config)
    rather than check a URL that cannot exist.
    """
    for ep in endpoints:
        if ep.get("type") != "http":
            continue
        value = ep.get("url")
        if not _valid_http_url(value):
            raise ValueError(
                f"endpoint {ep['name']!r}: url must be a valid "
                f"http:// or https:// URL with a host and, "
                f"when given, a port between 1 and 65535 (no "
                f"whitespace or control characters), "
                f"not {value!r}")


def _valid_http_url(value):
    if not isinstance(value, str) or not value:
        return False
    # urlsplit silently strips tabs/newlines, so whitespace
    # and control characters must be refused up front rather
    # than parsed away; a backslash is not a URL separator.
    if any(c.isspace() or ord(c) < 32 or ord(c) == 127
           for c in value):
        return False
    if "\\" in value:
        return False
    # Every percent sign must start a percent-encoding.
    if re.search(r"%(?![0-9A-Fa-f]{2})", value):
        return False
    try:
        parsed = urlsplit(value)
    except ValueError:
        return False
    if parsed.scheme not in ("http", "https"):
        return False
    if value[:len(parsed.scheme) + 3].lower() != (
            parsed.scheme + "://"):
        return False
    netloc = parsed.netloc
    if not netloc or netloc.count("@") > 1:
        return False
    userinfo, at, hostport = netloc.rpartition("@")
    if at and not userinfo:
        return False
    if not at:
        hostport = netloc
    # The port, when present, is the text after the colon
    # following the host (after the closing bracket for an
    # IPv6 literal); an unbracketed host carries at most one
    # colon, so `example.com:80:90` and a bare `::1` fail.
    if hostport.startswith("["):
        closing = hostport.find("]")
        if closing < 0:
            return False
        rest = hostport[closing + 1:]
        if rest and not rest.startswith(":"):
            return False
        port_text = rest[1:] if rest else None
    elif hostport.count(":") > 1:
        return False
    elif ":" in hostport:
        port_text = hostport.rpartition(":")[2]
    else:
        port_text = None
    if port_text is not None and (
            not port_text.isdigit()
            or not 1 <= int(port_text) <= 65535):
        return False
    try:
        host = parsed.hostname
    except ValueError:
        return False
    if not host:
        return False
    # An IPv6 zone id is percent-encoded in a URL
    # (`[fe80::1%25eth0]`); decode it back to the bare form
    # the tcp host rules expect.
    if ":" in host:
        host = host.replace("%25", "%", 1)
    return _valid_tcp_host(host)


def validate_endpoint_timeouts(endpoints):
    """Reject a bad per-endpoint `timeout` at config load.

    An endpoint may set its own `timeout` in seconds (either
    type, as shown in the example config): it bounds that
    endpoint's HTTP request / TCP connect instead of the fixed
    5-second default. The key was shown in the example config
    but never read before, so every check used 5 seconds
    whatever the operator configured. When present the value
    must be a finite positive number (an integer or a float,
    not a bool, not a string, not null) — Python's json parses
    the `Infinity`/`NaN` literals, Infinity would let a hung
    endpoint stall its check round forever while NaN passes
    every comparison, and zero/negative would fail every check
    instantly. Raises ValueError with a clear message; the
    monitor refuses to start (and a SIGHUP reload keeps the
    running config) rather than run with a timeout it cannot
    honour.
    """
    for ep in endpoints:
        if "timeout" not in ep:
            continue
        value = ep["timeout"]
        if (isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(value)
                or value <= 0):
            raise ValueError(
                f"endpoint {ep['name']!r}: timeout must be a "
                f"finite positive number of seconds, "
                f"not {value!r}")


def endpoint_timeout(ep, default=5.0):
    """Seconds one endpoint's check may take: its own `timeout`
    when set, else `default` (the fixed 5 seconds)."""
    value = ep.get("timeout")
    if value is not None:
        return value
    return default


def validate_check_intervals(endpoints):
    """Reject bad `check_interval_s` entries at config load.

    An endpoint may define its own check interval in seconds: it
    is checked on its own cadence instead of the global
    `interval_seconds`. Any endpoint type can set one, and the
    value must be a finite positive number (an integer or a
    float, not a bool, not a string). Raises ValueError with a
    clear message;
    the monitor refuses to start rather than run with an interval
    it can never schedule.
    """
    for ep in endpoints:
        value = ep.get("check_interval_s")
        if value is None:
            continue
        if (isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(value)
                or value <= 0):
            raise ValueError(
                f"endpoint {ep['name']!r}: check_interval_s must be a "
                f"positive number of seconds, not {value!r}")


def validate_retry_settings(cfg, endpoints):
    """Reject bad `retry_on_failure` entries at config load.

    Retries are on by default: a failed check is immediately retried
    once, and only a second consecutive failure counts as DOWN. The
    setting can be disabled globally (`retry_on_failure` in the
    config) or per endpoint (the endpoint's own `retry_on_failure`
    wins over the global one). Either value must be a bool, not a
    string or a number — a truthy-looking "false" must not silently
    enable retries. Raises ValueError with a clear message; the
    monitor refuses to start rather than run with a retry setting
    it cannot judge.
    """
    global_value = cfg.get("retry_on_failure")
    if global_value is not None and not isinstance(global_value, bool):
        raise ValueError(
            f"retry_on_failure must be true or false, not "
            f"{global_value!r}")
    for ep in endpoints:
        value = ep.get("retry_on_failure")
        if value is not None and not isinstance(value, bool):
            raise ValueError(
                f"endpoint {ep['name']!r}: retry_on_failure must be "
                f"true or false, not {value!r}")


def retry_enabled(cfg, ep, args=None):
    """Whether a failed check of `ep` is retried once before it counts.

    Default on. The --no-retry-on-failure flag disables retries for
    every endpoint; otherwise a per-endpoint `retry_on_failure`
    wins over the global `retry_on_failure` in the config, which
    defaults to True when absent.
    """
    if getattr(args, "no_retry_on_failure", False):
        return False
    value = ep.get("retry_on_failure")
    if value is not None:
        return value
    return cfg.get("retry_on_failure", True)


def resolve_retry_settings(cfg, args):
    """Fill in every endpoint's effective `retry_on_failure`.

    The effective setting folds in the --no-retry-on-failure flag
    and the config's global `retry_on_failure`, neither of which
    `render_metrics` / `status_snapshot` are given, so resolve it
    onto each endpoint (via `retry_enabled`, the same rule the
    checker loop applies) and the gauge and API can read it
    straight off the endpoint. A SIGHUP reload re-resolves the
    same way, so a global change lands without a restart.
    """
    for ep in cfg.get("endpoints", []):
        ep["retry_on_failure"] = retry_enabled(cfg, ep, args)


def endpoint_interval(cfg, ep):
    """Seconds between checks of one endpoint: its own
    `check_interval_s` when set, else the global `interval_seconds`
    (default 30)."""
    value = ep.get("check_interval_s")
    if value is not None:
        return value
    return cfg.get("interval_seconds", 30)


def parse_check_interval(spec):
    """Parse a --check-interval NAME=SECONDS spec.

    The name is an endpoint in the config; the interval is how many
    seconds pass between that endpoint's checks. A spec without '=',
    an empty name, or an interval that is not a finite positive
    number is rejected. Raises ValueError with a clear message.
    """
    if "=" not in spec:
        raise ValueError(
            f"--check-interval needs NAME=SECONDS, got {spec!r}")
    name, interval = spec.split("=", 1)
    name = name.strip()
    interval = interval.strip()
    if not name or not interval:
        raise ValueError(
            f"--check-interval needs a non-empty name and interval, "
            f"got {spec!r}")
    try:
        value = float(interval)
    except ValueError:
        raise ValueError(
            f"--check-interval interval must be a number, got "
            f"{interval!r}") from None
    if value <= 0 or not math.isfinite(value):
        raise ValueError(
            f"--check-interval interval must be a finite positive "
            f"number of seconds, got {interval!r}")
    return name, value


def apply_check_interval_overrides(cfg, args):
    """Apply --check-interval flags to the config's endpoints.

    Each flag sets (or replaces) the endpoint's `check_interval_s` —
    the flag wins over the config file, like --flap-threshold and
    --webhook-url do for their settings. A flag naming an endpoint
    that is not in the config is rejected, so a typo does not
    silently do nothing. `args` may be a namespace without the
    attribute (tests build their own) — then there is nothing to
    apply. Raises ValueError with a clear message.
    """
    specs = getattr(args, "check_interval", None) or []
    if not specs:
        return
    by_name = {ep["name"]: ep for ep in cfg.get("endpoints", [])}
    for spec in specs:
        name, value = parse_check_interval(spec)
        if name not in by_name:
            raise ValueError(
                f"--check-interval names unknown endpoint {name!r}")
        by_name[name]["check_interval_s"] = value


def validate_expect_status(endpoints):
    """Reject bad `expect_status` entries at config load.

    An endpoint may assert on the exact HTTP status it expects
    (e.g. 204 for a no-content health endpoint). Only http
    endpoints can set it, and the value must be an integer HTTP
    status code (100-599). Raises ValueError with a clear message;
    the monitor refuses to start rather than run with a check it
    can never pass.
    """
    for ep in endpoints:
        value = ep.get("expect_status")
        if value is None:
            continue
        if ep["type"] != "http":
            raise ValueError(
                f"endpoint {ep['name']!r}: expect_status only applies "
                f"to http endpoints")
        if (isinstance(value, bool) or not isinstance(value, int)
                or not 100 <= value <= 599):
            raise ValueError(
                f"endpoint {ep['name']!r}: expect_status must be an "
                f"HTTP status code (100-599), not {value!r}")


def validate_http_methods(endpoints):
    """Reject bad `method` entries at config load.

    An http endpoint may ask to be checked with a method other
    than GET (e.g. HEAD for a headers-only check, POST for a
    health endpoint that only answers to POST). Only http
    endpoints can set it, and the value must be one of
    ALLOWED_HTTP_METHODS (case-insensitive — it is normalized to
    upper case, so the dashboard and the API always show the same
    spelling). A HEAD check carries no response body, so body
    assertions (`expect_body` / `expect_body_regex`) cannot apply
    to it and are rejected together. Raises ValueError with a
    clear message; the monitor refuses to start rather than run
    with a check it can never pass.
    """
    for ep in endpoints:
        value = ep.get("method")
        if value is None:
            continue
        if ep["type"] != "http":
            raise ValueError(
                f"endpoint {ep['name']!r}: method only applies to "
                f"http endpoints")
        try:
            ep["method"] = normalize_http_method(value)
        except ValueError as exc:
            raise ValueError(
                f"endpoint {ep['name']!r}: {exc}") from exc
        if ep["method"] == "HEAD" and (
                ep.get("expect_body") is not None
                or ep.get("expect_body_regex") is not None):
            raise ValueError(
                f"endpoint {ep['name']!r}: a HEAD check has no "
                f"response body, so expect_body / expect_body_regex "
                f"cannot apply to it")


def validate_request_headers(endpoints):
    """Reject bad `headers` entries at config load.

    An http endpoint may send extra request headers with the check
    (e.g. an Authorization token for a health endpoint behind
    auth). Only http endpoints can set them, and the value must be
    an object of string names to string values — a header value is
    often a secret, so it is sent verbatim and never shown on the
    dashboard or in the API, only the names are. Raises ValueError
    with a clear message; the monitor refuses to start rather
    than run with a check it can never pass.
    """
    for ep in endpoints:
        value = ep.get("headers")
        if value is None:
            continue
        if ep["type"] != "http":
            raise ValueError(
                f"endpoint {ep['name']!r}: headers only apply to "
                f"http endpoints")
        try:
            normalize_headers(value)
        except ValueError as exc:
            raise ValueError(
                f"endpoint {ep['name']!r}: {exc}") from exc


def validate_latency_budgets(endpoints):
    """Reject bad `max_latency_ms` entries at config load.

    An endpoint may declare a latency budget in milliseconds: a
    check that answers slower than the budget is DOWN, like any
    other failed check. Any endpoint type can set one, and the
    value must be a finite positive number (an integer or a
    float, not a bool, not a string). Raises ValueError with a
    clear message; the monitor refuses to start rather than run
    with a budget it can never judge.
    """
    for ep in endpoints:
        value = ep.get("max_latency_ms")
        if value is None:
            continue
        if (isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(value)
                or value <= 0):
            raise ValueError(
                f"endpoint {ep['name']!r}: max_latency_ms must be a "
                f"positive number of milliseconds, not {value!r}")


def validate_latency_p95_thresholds(endpoints):
    """Reject bad `latency_p95_threshold_ms` entries at config load.

    An endpoint may declare a p95 latency threshold in
    milliseconds: when the windowed p95 over the last 24 hours
    crosses it, the endpoint is in a latency-alert state (advisory
    only — the endpoint stays UP, like a cert-expiry warning).
    Any endpoint type can set one, and the value must be a
    finite positive number (an integer or a float, not a bool,
    not a string). Raises ValueError with a clear message; the
    monitor refuses to start rather than run with a threshold it
    can never judge.
    """
    for ep in endpoints:
        value = ep.get("latency_p95_threshold_ms")
        if value is None:
            continue
        if (isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(value)
                or value <= 0):
            raise ValueError(
                f"endpoint {ep['name']!r}: latency_p95_threshold_ms "
                f"must be a positive number of milliseconds, "
                f"not {value!r}")


def validate_latency_p99_thresholds(endpoints):
    """Reject bad `latency_p99_threshold_ms` entries at config load.

    An endpoint may declare a p99 latency threshold in
    milliseconds: when the windowed p99 over the endpoint's
    window crosses it, the endpoint is in a latency-alert state
    (advisory only — the endpoint stays UP, like a cert-expiry
    warning or the p95 alert). Any endpoint type can set one,
    and the value must be a finite positive number (an integer
    or a float, not a bool, not a string). Raises ValueError
    with a clear message; the monitor refuses to start rather
    than run with a threshold it can never judge.
    """
    for ep in endpoints:
        value = ep.get("latency_p99_threshold_ms")
        if value is None:
            continue
        if (isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(value)
                or value <= 0):
            raise ValueError(
                f"endpoint {ep['name']!r}: latency_p99_threshold_ms "
                f"must be a positive number of milliseconds, "
                f"not {value!r}")


def validate_latency_p95_window_hours(value):
    """Validate a `latency_p95_window_hours` value: a positive
    number of hours (an integer or a float, not a bool, not a
    string, finite). Fractions are allowed — 0.5 is the last half
    hour. Returns the value; raises ValueError with a clear
    message otherwise, so the monitor refuses to start rather
    than judge p95 alerts over a window it cannot measure.
    """
    if (isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(value)
            or value <= 0):
        raise ValueError(
            "latency_p95_window_hours must be a positive number "
            f"of hours, not {value!r}")
    return value


def validate_latency_p95_window_overrides(endpoints):
    """Reject bad per-endpoint `latency_p95_window_hours` at load.

    An endpoint may set its own lookback window for the p95
    latency surfaces (the dashboard's percentiles and Latency p95
    alert columns, GET /api/status, the digest, the live breach
    alerts, GET /metrics, and the static status page) — a slow
    endpoint that only matters over the last hour can watch the
    last hour while the rest of the estate watches the last day.
    The value follows the same rules as the top-level window: a
    positive number of hours (fractions allowed), not a bool, not
    a string, finite. Raises ValueError naming the endpoint; the
    monitor refuses to start rather than judge one endpoint's
    p95 over a window it cannot measure.
    """
    for ep in endpoints:
        value = ep.get("latency_p95_window_hours")
        if value is None:
            continue
        try:
            validate_latency_p95_window_hours(value)
        except ValueError:
            raise ValueError(
                f"endpoint {ep['name']!r}: latency_p95_window_hours "
                f"must be a positive number of hours, "
                f"not {value!r}") from None


def validate_cert_expiry_warnings(endpoints):
    """Reject bad `cert_expiry_warn_days` entries at config load.

    An http endpoint may declare how many days before its TLS
    certificate expires the monitor should warn (default 30,
    `DEFAULT_CERT_EXPIRY_WARN_DAYS`): the value must be a finite
    positive number (an integer or a float, not a bool, not a
    string).
    TCP endpoints have no certificate, so the key is rejected
    there. Raises ValueError with a clear message; the monitor
    refuses to start rather than run with a warning window it can
    never judge.
    """
    for ep in endpoints:
        value = ep.get("cert_expiry_warn_days")
        if value is None:
            continue
        if ep["type"] != "http":
            raise ValueError(
                f"endpoint {ep['name']!r}: cert_expiry_warn_days only "
                f"applies to http endpoints")
        if (isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(value)
                or value <= 0):
            raise ValueError(
                f"endpoint {ep['name']!r}: cert_expiry_warn_days must "
                f"be a positive number of days, not {value!r}")


def parse_max_latency(spec):
    """Parse a --max-latency NAME=MS spec.

    The name is an endpoint in the config; the budget is the
    maximum latency in milliseconds that endpoint may answer
    within before the check counts as failed. A spec without '=',
    an empty name, or a budget that is not a finite positive
    number is rejected. Raises ValueError with a clear message.
    """
    if "=" not in spec:
        raise ValueError(
            f"--max-latency needs NAME=MS, got {spec!r}")
    name, budget = spec.split("=", 1)
    name = name.strip()
    budget = budget.strip()
    if not name or not budget:
        raise ValueError(
            f"--max-latency needs a non-empty name and budget, "
            f"got {spec!r}")
    try:
        value = float(budget)
    except ValueError:
        raise ValueError(
            f"--max-latency budget must be a number, got "
            f"{budget!r}") from None
    if value <= 0 or not math.isfinite(value):
        raise ValueError(
            f"--max-latency budget must be a finite positive "
            f"number of milliseconds, got {budget!r}")
    return name, value


def apply_max_latency_overrides(cfg, args):
    """Apply --max-latency flags to the config's endpoints.

    Each flag sets (or replaces) the endpoint's `max_latency_ms` —
    the flag wins over the config file, like --flap-threshold and
    --webhook-url do for their settings. A flag naming an endpoint
    that is not in the config is rejected, so a typo does not
    silently do nothing. `args` may be a namespace without the
    attribute (tests build their own) — then there is nothing to
    apply. Raises ValueError with a clear message.
    """
    specs = getattr(args, "max_latency", None) or []
    if not specs:
        return
    by_name = {ep["name"]: ep for ep in cfg.get("endpoints", [])}
    for spec in specs:
        name, value = parse_max_latency(spec)
        if name not in by_name:
            raise ValueError(
                f"--max-latency names unknown endpoint {name!r}")
        by_name[name]["max_latency_ms"] = value


def parse_latency_p95_threshold(spec):
    """Parse a --latency-p95-threshold NAME=MS spec.

    The name is an endpoint in the config; the threshold is the
    p95 latency in milliseconds (over the last 24 hours) above
    which the endpoint is in a latency-alert state. A spec
    without '=', an empty name, or a threshold that is not a
    finite positive number is rejected. Raises ValueError with
    a clear message.
    """
    if "=" not in spec:
        raise ValueError(
            f"--latency-p95-threshold needs NAME=MS, got {spec!r}")
    name, threshold = spec.split("=", 1)
    name = name.strip()
    threshold = threshold.strip()
    if not name or not threshold:
        raise ValueError(
            f"--latency-p95-threshold needs a non-empty name and "
            f"threshold, got {spec!r}")
    try:
        value = float(threshold)
    except ValueError:
        raise ValueError(
            f"--latency-p95-threshold threshold must be a number, "
            f"got {threshold!r}") from None
    if value <= 0 or not math.isfinite(value):
        raise ValueError(
            f"--latency-p95-threshold threshold must be a finite "
            f"positive number of milliseconds, got {threshold!r}")
    return name, value


def apply_latency_p95_threshold_overrides(cfg, args):
    """Apply --latency-p95-threshold flags to the config's endpoints.

    Each flag sets (or replaces) the endpoint's
    `latency_p95_threshold_ms` — the flag wins over the config
    file, like --max-latency does for its setting. A flag naming
    an endpoint that is not in the config is rejected, so a typo
    does not silently do nothing. `args` may be a namespace
    without the attribute (tests build their own) — then there
    is nothing to apply. Raises ValueError with a clear message.
    """
    specs = getattr(args, "latency_p95_threshold", None) or []
    if not specs:
        return
    by_name = {ep["name"]: ep for ep in cfg.get("endpoints", [])}
    for spec in specs:
        name, value = parse_latency_p95_threshold(spec)
        if name not in by_name:
            raise ValueError(
                f"--latency-p95-threshold names unknown endpoint "
                f"{name!r}")
        by_name[name]["latency_p95_threshold_ms"] = value


def parse_latency_p99_threshold(spec):
    """Parse a --latency-p99-threshold NAME=MS spec.

    The name is an endpoint in the config; the threshold is the
    p99 latency in milliseconds (over the endpoint's window)
    above which the endpoint is in a latency-alert state. A spec
    without '=', an empty name, or a threshold that is not a
    finite positive number is rejected. Raises ValueError with
    a clear message.
    """
    if "=" not in spec:
        raise ValueError(
            f"--latency-p99-threshold needs NAME=MS, got {spec!r}")
    name, threshold = spec.split("=", 1)
    name = name.strip()
    threshold = threshold.strip()
    if not name or not threshold:
        raise ValueError(
            f"--latency-p99-threshold needs a non-empty name and "
            f"threshold, got {spec!r}")
    try:
        value = float(threshold)
    except ValueError:
        raise ValueError(
            f"--latency-p99-threshold threshold must be a number, "
            f"got {threshold!r}") from None
    if value <= 0 or not math.isfinite(value):
        raise ValueError(
            f"--latency-p99-threshold threshold must be a finite "
            f"positive number of milliseconds, got {threshold!r}")
    return name, value


def apply_latency_p99_threshold_overrides(cfg, args):
    """Apply --latency-p99-threshold flags to the config's endpoints.

    Each flag sets (or replaces) the endpoint's
    `latency_p99_threshold_ms` — the flag wins over the config
    file, like --latency-p95-threshold does for its setting. A
    flag naming an endpoint that is not in the config is
    rejected, so a typo does not silently do nothing. `args` may
    be a namespace without the attribute (tests build their own)
    — then there is nothing to apply. Raises ValueError with a
    clear message.
    """
    specs = getattr(args, "latency_p99_threshold", None) or []
    if not specs:
        return
    by_name = {ep["name"]: ep for ep in cfg.get("endpoints", [])}
    for spec in specs:
        name, value = parse_latency_p99_threshold(spec)
        if name not in by_name:
            raise ValueError(
                f"--latency-p99-threshold names unknown endpoint "
                f"{name!r}")
        by_name[name]["latency_p99_threshold_ms"] = value


def parse_latency_p95_window(spec):
    """Parse a --latency-p95-window NAME=HOURS spec.

    The name is an endpoint in the config; the window is the
    lookback in hours that endpoint's p95 latency surfaces are
    judged over. A spec without '=', an empty name, or a window
    that is not a positive number is rejected. Raises ValueError
    with a clear message.
    """
    if "=" not in spec:
        raise ValueError(
            f"--latency-p95-window needs NAME=HOURS, got {spec!r}")
    name, hours = spec.split("=", 1)
    name = name.strip()
    hours = hours.strip()
    if not name or not hours:
        raise ValueError(
            f"--latency-p95-window needs a non-empty name and "
            f"window, got {spec!r}")
    try:
        value = float(hours)
    except ValueError:
        raise ValueError(
            f"--latency-p95-window window must be a number, got "
            f"{hours!r}") from None
    if value <= 0 or not math.isfinite(value):
        raise ValueError(
            f"--latency-p95-window window must be a positive "
            f"number of hours, got {hours!r}")
    return name, value


def apply_latency_p95_window_overrides(cfg, args):
    """Apply --latency-p95-window flags to the config's endpoints.

    Each flag sets (or replaces) the endpoint's
    `latency_p95_window_hours` — the flag wins over the config
    file, like --latency-p95-threshold does for its setting. A
    flag naming an endpoint that is not in the config is
    rejected, so a typo does not silently do nothing. `args` may
    be a namespace without the attribute (tests build their own)
    — then there is nothing to apply. Raises ValueError with a
    clear message.
    """
    specs = getattr(args, "latency_p95_window", None) or []
    if not specs:
        return
    by_name = {ep["name"]: ep for ep in cfg.get("endpoints", [])}
    for spec in specs:
        name, value = parse_latency_p95_window(spec)
        if name not in by_name:
            raise ValueError(
                f"--latency-p95-window names unknown endpoint "
                f"{name!r}")
        by_name[name]["latency_p95_window_hours"] = value


def parse_expect_status(spec):
    """Parse a --expect-status NAME=STATUS spec.

    The name is an endpoint in the config; the status is the exact
    HTTP status code that endpoint must return to count as up.
    A spec without '=', an empty name, or a status that is not an
    integer 100-599 is rejected. Raises ValueError with a clear
    message.
    """
    if "=" not in spec:
        raise ValueError(
            f"--expect-status needs NAME=STATUS, got {spec!r}")
    name, status = spec.split("=", 1)
    name = name.strip()
    status = status.strip()
    if not name or not status:
        raise ValueError(
            f"--expect-status needs a non-empty name and status, "
            f"got {spec!r}")
    try:
        code = int(status)
    except ValueError:
        raise ValueError(
            f"--expect-status status must be an integer, got "
            f"{status!r}") from None
    if str(code) != status or not 100 <= code <= 599:
        raise ValueError(
            f"--expect-status status must be an HTTP status code "
            f"(100-599), got {status!r}")
    return name, code


def apply_expect_status_overrides(cfg, args):
    """Apply --expect-status flags to the config's endpoints.

    Each flag sets (or replaces) the endpoint's `expect_status` —
    the flag wins over the config file, like --flap-threshold and
    --webhook-url do for their settings. A flag naming an endpoint
    that is not in the config is rejected, so a typo does not
    silently do nothing. `args` may be a namespace without the
    attribute (tests build their own) — then there is nothing to
    apply. Raises ValueError with a clear message.
    """
    specs = getattr(args, "expect_status", None) or []
    if not specs:
        return
    by_name = {ep["name"]: ep for ep in cfg.get("endpoints", [])}
    for spec in specs:
        name, code = parse_expect_status(spec)
        if name not in by_name:
            raise ValueError(
                f"--expect-status names unknown endpoint {name!r}")
        by_name[name]["expect_status"] = code


def validate_body_assertions(endpoints):
    """Reject bad `expect_body` / `expect_body_regex` entries at
    config load. Body assertions only apply to http endpoints; a
    pattern that does not compile is rejected here rather than
    failing every check round. Raises ValueError with a clear
    message; the monitor refuses to start rather than run with a
    check it can never pass.
    """
    for ep in endpoints:
        for key in ("expect_body", "expect_body_regex"):
            if key not in ep:
                continue
            if ep["type"] != "http":
                raise ValueError(
                    f"endpoint {ep['name']!r}: {key} only applies to "
                    f"http endpoints")
            if not isinstance(ep[key], str):
                raise ValueError(
                    f"endpoint {ep['name']!r}: {key} must be a string, "
                    f"not {ep[key]!r}")
        pattern = ep.get("expect_body_regex")
        if pattern is not None:
            try:
                re.compile(pattern)
            except re.error as exc:
                raise ValueError(
                    f"endpoint {ep['name']!r}: expect_body_regex "
                    f"{pattern!r} does not compile: {exc}")


def validate_dependencies(endpoints):
    """Reject bad `depends_on` entries at config load.

    Every dependency must name another endpoint in the same config,
    and the dependency graph must be acyclic — a cycle would leave
    every endpoint in it waiting on another forever. Raises
    ValueError with a clear message; the monitor refuses to start
    rather than silently checking a broken dependency chain.
    """
    names = {ep["name"] for ep in endpoints}
    for ep in endpoints:
        dep = ep.get("depends_on")
        if dep is None:
            continue
        if not isinstance(dep, str):
            raise ValueError(
                f"endpoint {ep['name']!r}: depends_on must be a name, "
                f"not {dep!r}")
        if dep == ep["name"]:
            raise ValueError(
                f"endpoint {ep['name']!r} depends on itself")
        if dep not in names:
            raise ValueError(
                f"endpoint {ep['name']!r} depends on unknown endpoint "
                f"{dep!r}")
    check_order(endpoints)  # raises ValueError on a cycle


def check_order(endpoints):
    """Endpoints ordered so each dependency is checked before its
    dependents (Kahn's algorithm, config order kept among ready
    endpoints). Raises ValueError naming the cycle if one exists.
    """
    by_name = {ep["name"]: ep for ep in endpoints}
    remaining = {ep["name"]: ep.get("depends_on") for ep in endpoints}
    ordered, ready = [], [ep["name"] for ep in endpoints
                          if not ep.get("depends_on")]
    while ready:
        name = ready.pop(0)
        ordered.append(by_name[name])
        for other, dep in list(remaining.items()):
            if dep == name:
                remaining[other] = None
                ready.append(other)
        remaining.pop(name, None)
    if remaining:
        cycle = " -> ".join(sorted(remaining))
        raise ValueError(
            f"dependency cycle involving: {cycle}")
    return ordered


def history_path(cfg, args):
    """Where history is persisted, or None to keep it in-memory only.

    The --history-file flag wins over the config file's "history_file"
    key; either may be absent, in which case nothing is persisted.
    """
    if getattr(args, "history_file", None):
        return args.history_file
    return cfg.get("history_file")


def parse_status_page_source(spec):
    """Parse a --status-page-source LABEL=PATH spec.

    The label names the second source in the generated status page,
    so its endpoints are attributed to it; the value is another
    healthcheck instance's persisted history file, or an http(s)
    URL for a remote instance, whose GET /api/status is scraped
    instead (see fetch_remote_status). A spec without '=' is
    rejected — a bare path has no label to attribute its endpoints
    to. Raises ValueError with a clear message.
    """
    if "=" not in spec:
        raise ValueError(
            f"--status-page-source needs LABEL=PATH, got {spec!r}")
    label, path = spec.split("=", 1)
    label = label.strip()
    path = path.strip()
    if not label or not path:
        raise ValueError(
            f"--status-page-source needs a non-empty label and path, "
            f"got {spec!r}")
    return label, path


def load_history(path, maxlen=100):
    """Load persisted history, or an empty History if there is none.

    A missing file is normal on first run. A corrupt or unreadable
    file logs a warning and starts empty rather than crashing — the
    monitor must keep running even if its history is lost.
    """
    if not path:
        return History(maxlen=maxlen)
    try:
        return History.load(path, maxlen=maxlen)
    except FileNotFoundError:
        return History(maxlen=maxlen)
    except (OSError, ValueError, AttributeError, TypeError, KeyError) as exc:
        log.warning("history file %s unreadable (%s); starting empty",
                    path, exc)
        return History(maxlen=maxlen)


def save_history(history, path):
    """Persist history atomically; warn instead of crashing on failure."""
    if not path:
        return
    try:
        history.save(path)
    except OSError as exc:
        log.warning("could not save history to %s (%s)", path, exc)


def webhook_url(cfg, args):
    """The alert webhook URL, or None to alert by log lines only.

    The --webhook-url flag wins over the config file's "webhook_url"
    key; either may be absent, in which case no webhook is called.
    """
    if getattr(args, "webhook_url", None):
        return args.webhook_url
    return cfg.get("webhook_url")


def endpoint_webhooks(cfg):
    """Per-endpoint webhook URLs from the config: {name: url}.

    An endpoint's own `webhook` overrides the global `webhook_url`
    for that endpoint's alerts — state-change alerts and its slice
    of the digest go to its own channel. Endpoints without one fall
    back to the global URL.
    """
    return {ep["name"]: ep["webhook"]
            for ep in cfg.get("endpoints", [])
            if ep.get("webhook")}


def make_alerter(cfg, args, records=None):
    """A WebhookAlerter for the configured URL, or None if none is set.

    When `alert_digest` is configured, the alerter is wrapped in a
    DigestAlerter that batches confirmed changes into a periodic
    digest as well as (or instead of) firing per-change webhooks.
    An endpoint's own `webhook` overrides the global URL for that
    endpoint, in both the per-change alerts and the digest — so an
    alerter exists whenever any endpoint has its own webhook, even
    with no global URL set. `records`, when given, is the shared
    dict the inner alerter writes its last-down-alert times into,
    so the dashboard server can show when each endpoint last
    paged.
    """
    url = webhook_url(cfg, args) if args is not None else cfg.get("webhook_url")
    routes = endpoint_webhooks(cfg)
    inner = WebhookAlerter(url, routes=routes, records=records) \
        if url or routes else None
    digest_cfg = cfg.get("alert_digest")
    if digest_cfg is not None:
        # Pass the raw block: DigestAlerter validates it itself. (Do
        # not pre-validate here — the normalized dict carries an
        # "smtp" key that validate_digest_config would reject as
        # unknown on a second pass.)
        return DigestAlerter(digest_cfg, inner=inner, routes=routes)
    return inner


def make_cert_alerter(cfg, args, records=None):
    """A CertExpiryAlerter for the configured webhook, or None if
    there is nowhere to send one.

    The same webhook routing as state-change and SLA breach
    alerts: the global `webhook_url` (or --webhook-url) plus each
    endpoint's own `webhook` URL. With no URL anywhere there is
    no alerter — the warning still shows on the dashboard and in
    GET /api/status, it just cannot be POSTed anywhere.
    """
    url = webhook_url(cfg, args) if args is not None else cfg.get("webhook_url")
    routes = endpoint_webhooks(cfg)
    if not url and not routes:
        return None
    return CertExpiryAlerter(url, routes=routes, records=records)


def make_sla_alerter(cfg, args, records=None):
    """An SlaBreachAlerter for the configured webhook, or None if
    there is nowhere to send one.

    The same webhook routing as state-change alerts: the global
    `webhook_url` (or --webhook-url) plus each endpoint's own
    `webhook` URL. With no URL anywhere there is no alerter — the
    breach still shows on the dashboard and in GET /api/status,
    it just cannot be POSTed anywhere.
    """
    url = webhook_url(cfg, args) if args is not None else cfg.get("webhook_url")
    routes = endpoint_webhooks(cfg)
    if not url and not routes:
        return None
    return SlaBreachAlerter(url, routes=routes, records=records)


def make_latency_p95_alerter(cfg, args, records=None):
    """A LatencyP95Alerter for the configured webhook, or None if
    there is nowhere to send one.

    The same webhook routing as state-change, SLA breach and
    cert-expiry alerts: the global `webhook_url` (or
    --webhook-url) plus each endpoint's own `webhook` URL. With
    no URL anywhere there is no alerter — the breach still shows
    on the dashboard and in GET /api/status, it just cannot be
    POSTed anywhere.
    """
    url = webhook_url(cfg, args) if args is not None else cfg.get("webhook_url")
    routes = endpoint_webhooks(cfg)
    if not url and not routes:
        return None
    return LatencyP95Alerter(
        url, routes=routes, records=records,
        window_hours=latency_p95_window_hours(cfg, args))


def make_latency_p99_alerter(cfg, args, records=None):
    """A LatencyP99Alerter for the configured webhook, or None if
    there is nowhere to send one.

    The same webhook routing as state-change, SLA breach,
    cert-expiry, and p95 alerts: the global `webhook_url` (or
    --webhook-url) plus each endpoint's own `webhook` URL. With
    no URL anywhere there is no alerter — the breach still shows
    on the dashboard and in GET /api/status, it just cannot be
    POSTed anywhere. The p99 is judged over the same window as
    the p95 (see `latency_p95_window_hours`).
    """
    url = webhook_url(cfg, args) if args is not None else cfg.get("webhook_url")
    routes = endpoint_webhooks(cfg)
    if not url and not routes:
        return None
    return LatencyP99Alerter(
        url, routes=routes, records=records,
        window_hours=latency_p95_window_hours(cfg, args))


def flap_threshold(cfg, args):
    """Consecutive failures that confirm an outage, or the default.

    The --flap-threshold flag wins over the config file's
    "flap_threshold" key; either may be absent, in which case the
    default (3) applies. A bad value raises ValueError — the monitor
    refuses to start rather than alert on the wrong threshold.
    """
    if getattr(args, "flap_threshold", None) is not None:
        return validate_threshold(args.flap_threshold)
    if "flap_threshold" in cfg:
        return validate_threshold(cfg["flap_threshold"])
    return DEFAULT_THRESHOLD


DEFAULT_LATENCY_P95_WINDOW_HOURS = 24


def latency_p95_window_hours(cfg, args):
    """Hours the windowed p95 looks back over, or the default.

    The --latency-p95-default-window-hours flag wins over the
    config file's "latency_p95_window_hours" key; either may be
    absent, in which case the default (24) applies. This is the
    window the dashboard's Latency p95 alert column, GET
    /api/status, the digest's latency-p95 section, and the live
    p95 breach alerts all read — the one-shot report and GET
    /api/latency-p95 take their own window per call and fall back
    to this one. A bad value raises ValueError — the monitor
    refuses to start rather than judge p95 alerts over the wrong
    window.
    """
    if getattr(args, "latency_p95_default_window_hours", None) \
            is not None:
        return validate_latency_p95_window_hours(
            args.latency_p95_default_window_hours)
    if "latency_p95_window_hours" in cfg:
        return validate_latency_p95_window_hours(
            cfg["latency_p95_window_hours"])
    return DEFAULT_LATENCY_P95_WINDOW_HOURS


def _dependency_state(name, results, history):
    """State of dependency `name`: "up", "down", "skipped", "maintenance",
    or "unknown".

    This round's result wins; otherwise the last recorded check is
    used, so a dependency that has never been checked is UNKNOWN.
    A failure below the flap threshold is not a confirmed outage, so
    the dependency still counts as UP and its dependents are checked.
    A dependency inside a maintenance window is MAINTENANCE, so its
    dependents are skipped — there is nothing to depend on while the
    thing they need is deliberately paused.
    """
    result = results.get(name)
    if result is not None:
        if result.maintenance:
            return "maintenance"
        if result.skipped:
            return "skipped"
        if result.ok or result.unconfirmed:
            return "up"
        return "down"
    entry = history.current(name)
    if entry is None:
        return "unknown"
    if entry.get("maintenance", False):
        return "maintenance"
    if entry.get("skipped", False):
        return "skipped"
    if entry["ok"] or entry.get("unconfirmed", False):
        return "up"
    return "down"


def check_all(endpoints, history, timeout=5.0, alerter=None,
              flap_detector=None, now=None, only=None, retry=None):
    """One check round over all endpoints, dependencies first.

    `only`, when given, is a set of endpoint names to check this
    round: the others are not touched at all — no check runs, no
    history is recorded — so the monitor loop can check each
    endpoint on its own `check_interval_s` cadence while the rest
    wait. A dependent that is due while its dependency is not due
    this round is still judged: `_dependency_state` falls back to
    the dependency's last recorded check, so a down dependency
    still skips it and a recovered one lets it run.

    `retry` decides whether a failed check is retried once before
    it counts: None (the default) retries every endpoint, a bool
    applies to all of them, and a callable is asked per endpoint
    (see `retry_enabled`). A first-attempt failure that recovers on
    the retry is recorded as UP with `retries=1` — a single blip
    is not downtime, never reaches the flap detector, and costs no
    uptime. Only when the retry fails too is the failure recorded,
    with `retries=1` and the retry's error. The retry is part of
    the same round, not a second check: one history entry is
    recorded either way, and the endpoint's next-due time is
    computed from the round, so a retry never resets the schedule.

    An endpoint inside a maintenance window is not checked at all:
    the round is recorded as maintenance, so the dashboard shows
    MAINTENANCE and the window's summary, but no alert fires, no
    flap state changes, and uptime is untouched — a paused check is
    neither up nor down. `now` is epoch seconds and defaults to the
    current time; pass it in tests to pin the moment.

    An endpoint whose `depends_on` is not UP is skipped, not checked:
    the skip is recorded in history (so the dashboard shows SKIPPED
    and the reason), but it does not count against uptime and does not
    fire alerts — a dependent cannot be "down" when its dependency is
    what failed. A skipped dependency propagates: if A is down, B
    (depends on A) is skipped, and C (depends on B) is skipped too.

    Flap detection: a failed check is only a confirmed outage after
    `flap_detector`'s threshold of consecutive failures. Below the
    threshold the failure is recorded as unconfirmed — logged, but no
    alert, no uptime penalty, and the endpoint stays UP on the
    dashboard. A success resets the counter; a success after a
    confirmed outage is a recovery. The alert itself waits for the
    endpoint's `alert_threshold` (see `endpoint_alert_threshold`):
    an endpoint whose alert_threshold is above the flap threshold
    flips DOWN at the flap threshold but only pages once the run
    reaches its alert_threshold. Callers running repeated rounds
    must pass one shared detector; a fresh default (threshold 3) is
    created when none is given, which is only correct for a single
    round such as --once.
    """
    if flap_detector is None:
        flap_detector = FlapDetector()
    results = {}
    ordered = check_order(endpoints)
    if only is not None:
        ordered = [ep for ep in ordered if ep["name"] in only]
    for ep in ordered:
        name = ep["name"]
        window = active_window(ep.get("maintenance_windows"), now)
        if window is not None:
            summary = summarize_window(window)
            result = maintenance_result(name, summary)
            history.record(result)
            results[name] = result
            log.info("%s MAINTENANCE (%s)", name, summary)
            continue
        dep = ep.get("depends_on")
        if dep is not None:
            state = _dependency_state(dep, results, history)
            if state != "up":
                result = skipped_result(
                    name, dep, f"dependency {dep!r} is {state.upper()}")
                history.record(result)
                results[name] = result
                log.info("%s SKIPPED (%s)", name, result.error)
                continue
        result = check_endpoint_with_retry(
            ep, timeout=endpoint_timeout(ep, timeout),
            retry=True if retry is None else
            (retry(ep) if callable(retry) else bool(retry)))
        if dep is not None:
            result = dataclasses.replace(result, depends_on=dep)
        budget = ep.get("max_latency_ms")
        if (result.ok and budget is not None
                and result.latency_ms > budget):
            # The endpoint answered, but too slowly: a latency
            # budget breach is a failed check, exactly like a bad
            # status or a failed body assertion — it goes through
            # the same flap rules (unconfirmed below the threshold,
            # confirmed DOWN and alerting at it) and the same
            # uptime penalty. The latency is still recorded, so the
            # dashboard shows how slow it was.
            result = dataclasses.replace(
                result, ok=False,
                error=f"latency {result.latency_ms:.1f} ms exceeds "
                      f"budget {budget:g} ms")
        outcome = flap_detector.observe(name, result.ok)
        if not result.ok and not outcome.confirmed_down:
            result = dataclasses.replace(result, unconfirmed=True)
        history.record(result)
        results[name] = result
        if alerter is not None:
            # Feed the alerter the *confirmed* state: an unconfirmed
            # failure looks like "still up" to it, so nothing fires
            # until the threshold is reached. The Nth consecutive
            # failure and the success that recovers from it are real
            # transitions and alert exactly as before. The alert
            # threshold decides *when* the confirmed outage pages:
            # an endpoint whose alert_threshold is above the flap
            # threshold flips DOWN at the flap threshold but only
            # alerts once the run reaches its alert_threshold — an
            # endpoint that recovers before that never pages at
            # all, and no recovery alert follows either, since the
            # alerter never saw it go down. An endpoint without
            # one alerts at confirmation, like before.
            alert_at = endpoint_alert_threshold(
                ep, flap_detector.threshold)
            alertable = (result.ok or (outcome.confirmed_down
                                       and outcome.consecutive_failures
                                       >= alert_at))
            effective = result if alertable \
                else dataclasses.replace(result, ok=True)
            # The cooldown rides along: while the endpoint stays
            # down it re-pages once `alert_cooldown_s` seconds have
            # passed since its last down alert (None: exactly once
            # per outage, like before). A recovery clears the
            # cooldown state inside the alerter, so the next
            # outage pages immediately.
            alerter.notify(
                effective,
                cooldown_s=ep.get("alert_cooldown_s"))
        if result.ok:
            log.info("%s UP %.1f ms%s", result.name, result.latency_ms,
                     _retry_suffix(result))
        elif outcome.confirmed_down:
            detail = (f"HTTP {result.status_code}" if result.status_code
                      else (result.error or ""))
            log.info("%s DOWN %.1f ms %s%s", result.name,
                     result.latency_ms, detail, _retry_suffix(result))
        else:
            detail = (f"HTTP {result.status_code}" if result.status_code
                      else (result.error or ""))
            log.info("%s DOWN (unconfirmed %d/%d) %.1f ms %s%s", result.name,
                     outcome.consecutive_failures,
                     flap_detector.threshold, result.latency_ms, detail,
                     _retry_suffix(result))
    return results


def select_check_targets(endpoints, name):
    """Endpoints a --check run covers: all of them, or one by name.

    A named endpoint brings its transitive dependencies along —
    without them a dependent could never be judged (its dependency
    would be UNKNOWN and it would always read SKIPPED). The result
    is in dependency order. Raises ValueError naming an unknown
    endpoint, so a typo does not silently check nothing.
    """
    if name is None:
        return list(endpoints)
    by_name = {ep["name"]: ep for ep in endpoints}
    if name not in by_name:
        raise ValueError(f"--check names unknown endpoint {name!r}")
    selected, seen = [], set()

    def add(ep_name):
        if ep_name in seen:
            return
        seen.add(ep_name)
        dep = by_name[ep_name].get("depends_on")
        if dep is not None:
            add(dep)
        selected.append(by_name[ep_name])

    add(name)
    return selected


def check_verdict(result):
    """One-word verdict for a dry-run result: UP, DOWN, SKIPPED, or
    MAINTENANCE. A failed check is DOWN; a check that never ran is
    SKIPPED (dependency not up) or MAINTENANCE (in a window)."""
    if result.ok:
        return "UP"
    if result.maintenance:
        return "MAINTENANCE"
    if result.skipped:
        return "SKIPPED"
    return "DOWN"


def _retry_suffix(result):
    """Readable retry note for a check result: "" when the first
    attempt decided it, " (retried once)" when the retry did."""
    if not getattr(result, "retries", 0):
        return ""
    if result.retries == 1:
        return " (retried once)"
    return f" (retried {result.retries} times)"


def format_check_line(result):
    """One printable line for a dry-run result: verdict, status or
    the rule that fired, and latency.

    The error text already names the rule that failed the check —
    a latency budget breach, an expect_status mismatch, a body
    assertion, a dependency skip, a maintenance window — so the
    operator sees why, not just that it is down. When the check
    was retried, the line says so: a recovered endpoint reads UP
    with "(retried once)", and a still-down one reads DOWN with
    the same note, so the retry is visible in the dry run too.
    """
    verdict = check_verdict(result)
    if result.ok:
        detail = (f"HTTP {result.status_code}"
                  if result.status_code is not None else "")
        return (f"{result.name}: UP"
                + (f" {detail}" if detail else "")
                + f" {result.latency_ms:.1f} ms"
                + _retry_suffix(result)).strip()
    if verdict == "DOWN":
        if result.status_code is not None:
            detail = f"HTTP {result.status_code}"
            if result.error and result.error != f"HTTP {result.status_code}":
                detail += f" ({result.error})"
        else:
            detail = result.error or ""
        return (f"{result.name}: DOWN"
                + (f" {detail}" if detail else "")
                + f" {result.latency_ms:.1f} ms"
                + _retry_suffix(result)).strip()
    return f"{result.name}: {verdict} {result.error or ''}".strip()


def dry_run_check(endpoints, name=None, retry=None):
    """One check pass over the selected endpoints, printed, nothing
    else: no history is written, no alert fires, no dashboard
    starts. Returns (results, exit_code): exit 0 when every checked
    endpoint is UP or in maintenance, 1 when any is DOWN (a SKIPPED
    endpoint's dependency is in the results too, so a down
    dependency already fails the run on its own line).

    A dry run is a single pass, so the flap threshold does not
    apply: one failed check is DOWN here, where the monitor would
    call the same failure unconfirmed until the threshold's
    consecutive failures. The retry rule does apply, like in the
    monitor: a first-attempt failure is retried once, and the line
    says so — a recovered endpoint reads UP "(retried once)" — so
    the dry run judges the same outcome the monitor would record.
    `retry` is passed through to `check_all` (None retries every
    endpoint; a bool or per-endpoint callable overrides that).
    The check itself — status, body and
    latency-budget rules, dependencies, maintenance windows — is
    the same code the monitor runs.
    """
    targets = select_check_targets(endpoints, name)
    history = History()
    results = check_all(targets, history, alerter=None,
                        flap_detector=FlapDetector(1), retry=retry)
    for result in results.values():
        print(format_check_line(result))
    counts = {"UP": 0, "DOWN": 0, "SKIPPED": 0, "MAINTENANCE": 0}
    for result in results.values():
        counts[check_verdict(result)] += 1
    parts = [f"{counts[verdict]} {verdict.lower()}"
             for verdict in ("UP", "DOWN", "SKIPPED", "MAINTENANCE")
             if counts[verdict]]
    print(f"{len(results)} endpoint(s) checked: "
          f"{', '.join(parts) if parts else 'none'}")
    return results, 1 if counts["DOWN"] else 0


def monitor_loop(cfg, history, path, args, stop, config_path=None,
                 reload_requested=None, max_rounds=None,
                 live_endpoints=None, live_sources=None, sla_alerts=None,
                 cert_alerts=None, alert_records=None,
                 latency_p95_alerts=None, latency_p99_alerts=None,
                 latency_p95_window=None, readiness_interval=None):
    """Check rounds until `stop` is set; returns the config in effect
    when the loop ends.

    When `reload_requested` is set (by the SIGHUP handler installed
    in the main thread) and `config_path` is given, the config file
    is reloaded before the next round and the new endpoints,
    interval, webhook, and flap threshold take effect immediately.
    A reload that fails validation keeps the old config — see
    `reload_config`. Flap state resets on a reload: the new detector
    has no memory of the failures counted under the old config, so
    an endpoint mid-outage needs the threshold's failures again
    before it re-alerts. History is untouched by a reload, and the
    persisted `history_file` is not re-read: changing it needs a
    restart. `live_endpoints`, when given, is a list the loop keeps
    in sync with the current endpoints (slice assignment, so the
    dashboard server holding the same list sees reloads too).
    `live_sources` is the same for the merged status page sources,
    so the dashboard and GET /api/status follow a reload too.
    `max_rounds` caps the loop for tests; production runs pass None
    and stop only on Ctrl-C. The digest window resets on a reload,
    like flap state: the new alerter starts a fresh window.

    Each endpoint is checked on its own cadence: an endpoint with
    `check_interval_s` is checked that often, and one without it
    falls back to the global `interval_seconds` (see
    `endpoint_interval`). The loop sleeps until the next endpoint
    is due, so a fast endpoint does not wait on a slow one and a
    slow one is not checked every round — a round here is one pass
    over whichever endpoints are due, and `max_rounds` counts
    those passes. A reload resets every endpoint to due, so new
    endpoints (and new intervals) are picked up on the next pass.

    After every round the month's SLA report is checked for
    breaches: an endpoint below its `sla_target` fires one webhook
    alert for the month (see `SlaBreachAlerter`), so a breach is
    paged while the month is still running, not only when someone
    prints the report. `sla_alerts`, when given, is a dict shared
    with the dashboard server that records when each breach was
    alerted, so the dashboard and GET /api/status show it. The
    same round also checks TLS certificate expiry: an endpoint
    whose certificate entered its warning window fires one webhook
    alert for that certificate (see `CertExpiryAlerter`), and
    `cert_alerts`, when given, is the shared dict the dashboard
    server reads to show when each alert fired. The same round
    also checks p95 latency: an endpoint whose windowed p95
    crossed its `latency_p95_threshold_ms` fires one webhook
    alert for the crossing (see `LatencyP95Alerter`), and
    `latency_p95_alerts`, when given, is the shared dict the
    dashboard server reads to show when each alert fired — a
    p95 that falls back below its threshold re-arms, so the next
    crossing fires again. The same round also checks p99 latency
    the same way: an endpoint whose windowed p99 crossed its
    `latency_p99_threshold_ms` fires one webhook alert for the
    crossing (see `LatencyP99Alerter`), and
    `latency_p99_alerts`, when given, is the shared dict the
    dashboard server reads to show when each p99 alert fired.
    `alert_records`,
    when given, is the same for down alerts: the shared dict the
    alerter writes its last-down-alert times into, so the
    dashboard and GET /api/status show when each endpoint last
    paged and how long until it pages again.
    """
    state_cfg = cfg
    endpoints = list(cfg.get("endpoints", []))
    interval = cfg.get("interval_seconds", 30)
    alerter = make_alerter(cfg, args, records=alert_records)
    cert_alerter = make_cert_alerter(cfg, args, records=cert_alerts)
    sla_alerter = make_sla_alerter(cfg, args, records=sla_alerts)
    latency_p95_alerter = make_latency_p95_alerter(
        cfg, args, records=latency_p95_alerts)
    latency_p99_alerter = make_latency_p99_alerter(
        cfg, args, records=latency_p99_alerts)
    # One detector for the life of a config: the consecutive failure
    # count must survive across rounds.
    detector = FlapDetector(flap_threshold(cfg, args))
    if live_endpoints is not None:
        live_endpoints[:] = endpoints
    if live_sources is not None:
        live_sources[:] = merged_status_page_sources(cfg, args)
    # Epoch seconds each endpoint is next due a check; 0 means due
    # immediately, so the first pass checks everything.
    next_due = {ep["name"]: 0.0 for ep in endpoints}
    rounds = 0
    while not stop.is_set():
        if reload_requested is not None and reload_requested.is_set():
            reload_requested.clear()
            if config_path is not None:
                new_cfg = reload_config(config_path, args, state_cfg)
                if new_cfg is not state_cfg:
                    try:
                        apply_expect_status_overrides(new_cfg, args)
                        apply_max_latency_overrides(new_cfg, args)
                        apply_latency_p95_threshold_overrides(new_cfg, args)
                        apply_latency_p99_threshold_overrides(new_cfg, args)
                        apply_latency_p95_window_overrides(new_cfg, args)
                        apply_check_interval_overrides(new_cfg, args)
                        apply_alert_threshold_overrides(new_cfg, args)
                        resolve_alert_thresholds(new_cfg, args)
                        resolve_retry_settings(new_cfg, args)
                        apply_alert_cooldown_overrides(new_cfg, args)
                        resolve_alert_cooldowns(new_cfg, args)
                    except ValueError as exc:
                        # A flag naming an endpoint the reloaded file
                        # dropped: keep the running config, like a
                        # reload that fails validation.
                        log.warning(
                            "config reload from %s failed (%s); keeping "
                            "the current config", config_path, exc)
                        new_cfg = state_cfg
                if new_cfg is not state_cfg:
                    old_names = {ep["name"] for ep in endpoints}
                    endpoints = list(new_cfg.get("endpoints", []))
                    new_names = {ep["name"] for ep in endpoints}
                    interval = new_cfg.get("interval_seconds", 30)
                    alerter = make_alerter(new_cfg, args,
                                           records=alert_records)
                    cert_alerter = make_cert_alerter(
                        new_cfg, args, records=cert_alerts)
                    sla_alerter = make_sla_alerter(
                        new_cfg, args, records=sla_alerts)
                    latency_p95_alerter = make_latency_p95_alerter(
                        new_cfg, args, records=latency_p95_alerts)
                    latency_p99_alerter = make_latency_p99_alerter(
                        new_cfg, args, records=latency_p99_alerts)
                    detector = FlapDetector(flap_threshold(new_cfg, args))
                    state_cfg = new_cfg
                    # New endpoints and new intervals apply from the
                    # next pass: everything is due right away.
                    next_due = {ep["name"]: 0.0 for ep in endpoints}
                    if live_endpoints is not None:
                        live_endpoints[:] = endpoints
                    if live_sources is not None:
                        live_sources[:] = merged_status_page_sources(
                            new_cfg, args)
                    log.info(
                        "config reloaded: %d endpoint(s), added %s, "
                        "removed %s, checking every %ds",
                        len(endpoints),
                        sorted(new_names - old_names) or "none",
                        sorted(old_names - new_names) or "none",
                        interval)
        # Keep the dashboard's p95 window in sync with the config
        # in effect: a SIGHUP reload that changes the window
        # applies to the dashboard, GET /api/status, and GET
        # /api/latency-p95 (its default) from the next round, like
        # the endpoint list — the server reads this shared dict
        # per request, so no restart is needed.
        if latency_p95_window is not None:
            latency_p95_window["hours"] = latency_p95_window_hours(
                state_cfg, args)
        # The same for the global check interval GET /readyz
        # judges staleness against: a reload that changes it
        # applies from the next round, like the p95 window.
        if readiness_interval is not None:
            readiness_interval["seconds"] = state_cfg.get(
                "interval_seconds", 30)
        now = time.time()
        due = {ep["name"] for ep in endpoints
               if next_due.get(ep["name"], 0.0) <= now}
        if due:
            check_all(endpoints, history, alerter=alerter,
                      flap_detector=detector, only=due,
                      retry=lambda ep: retry_enabled(state_cfg, ep, args))
            checked_at = time.time()
            for name in due:
                ep = next(ep for ep in endpoints
                          if ep["name"] == name)
                next_due[name] = (checked_at
                                  + endpoint_interval(state_cfg, ep))
            if isinstance(alerter, DigestAlerter):
                # The digest window advances on its own interval; an
                # empty window sends nothing. When no SMTP host is
                # configured, the rendered email body goes to the log —
                # that is where an operator picks it up (or pipes it to
                # sendmail); when SMTP delivery ran, success or failure
                # is already logged by the sender. The digest also
                # carries a certificate-expiry section, an SLA
                # breach section, and latency-p95 and latency-p99
                # alert sections, all built from the same snapshots
                # the --cert-expiry-report and --sla-report print
                # and the dashboard's Latency p95 and p99 alert
                # columns read, so they can never disagree with
                # them — a
                # certificate, a breach, or a p95 or p99 over its
                # threshold on its own never triggers a send, so a
                # quiet window still sends nothing.
                current_down = [ep["name"] for ep in endpoints
                                if detector.is_down(ep["name"])]
                sent = alerter.maybe_send(
                    current_down=current_down,
                    cert_expiry=cert_expiry_snapshot(history, endpoints),
                    sla_breach=sla_snapshot(history, endpoints),
                    latency_p95=latency_p95_snapshot(
                        history, endpoints,
                        window_hours=latency_p95_window_hours(
                            state_cfg, args)),
                    latency_p99=latency_p99_snapshot(
                        history, endpoints,
                        window_hours=latency_p95_window_hours(
                            state_cfg, args)))
                if (sent is not None and sent["email"]
                        and sent["email_ok"] is None):
                    log.info("alert digest email:\n%s", sent["email"])
            if sla_alerter is not None:
                # One webhook per breached endpoint per month; a
                # month that is not breaching sends nothing.
                sla_alerter.maybe_alert(history, endpoints)
            if cert_alerter is not None:
                # One webhook per endpoint whose certificate
                # entered its warning window; a certificate
                # already alerted for does not re-fire.
                cert_alerter.maybe_alert(history, endpoints)
            if latency_p95_alerter is not None:
                # One webhook per endpoint whose p95 just crossed
                # its threshold; a sustained breach does not
                # re-fire, and a recovered p95 re-arms.
                latency_p95_alerter.maybe_alert(history, endpoints)
            if latency_p99_alerter is not None:
                # One webhook per endpoint whose p99 just crossed
                # its threshold; a sustained breach does not
                # re-fire, and a recovered p99 re-arms.
                latency_p99_alerter.maybe_alert(history, endpoints)
            save_history(history, path)
            rounds += 1
            if max_rounds is not None and rounds >= max_rounds:
                break
        # Sleep until the next endpoint is due; with no endpoints
        # at all, wake on the global interval so a reload that
        # adds one is picked up promptly.
        if endpoints:
            wait = max(0.0, min(next_due.get(ep["name"], 0.0)
                                for ep in endpoints) - time.time())
        else:
            wait = interval
        stop.wait(wait)
    return state_cfg


def run_forever(cfg, host, port, args=None, config_path=None):
    path = history_path(cfg, args) if args is not None else cfg.get("history_file")
    history = load_history(path, maxlen=cfg.get("history", 100))
    if path and history.names():
        log.info("loaded history for %d endpoint(s) from %s",
                 len(history.names()), path)
    stop = threading.Event()
    reload_requested = threading.Event()
    if config_path is not None:
        # Installed here, on the main thread: signal.signal only
        # works there, and the checker loop runs in its own thread.
        install_reload_handler(reload_requested)
    # One list shared with the dashboard server, kept in sync by the
    # checker loop, so a SIGHUP reload changes what the dashboard
    # shows too.
    live_endpoints = list(cfg.get("endpoints", []))
    # The same for the merged status page sources: the dashboard and
    # GET /api/status list them, and a reload updates the list.
    live_sources = merged_status_page_sources(cfg, args)
    # Breach alerts fired this month, shared with the dashboard
    # server so it can show when each breach was alerted.
    sla_alerts = {}
    # Cert-expiry alerts fired, shared with the dashboard server
    # so it can show when each alert fired.
    cert_alerts = {}
    # Down alerts fired for the current outage, shared with the
    # dashboard server so it can show when each endpoint last
    # paged and how long until it pages again.
    alert_records = {}
    # P95 latency breach alerts fired for the current crossing,
    # shared with the dashboard server so it can show when each
    # alert fired.
    latency_p95_alerts = {}
    # P99 latency breach alerts fired for the current crossing,
    # shared with the dashboard server so it can show when each
    # alert fired.
    latency_p99_alerts = {}
    # The configured p95 lookback window, shared with the
    # dashboard server: the checker loop keeps it in sync across
    # SIGHUP reloads, so the dashboard, GET /api/status, and GET
    # /api/latency-p95 (its default) follow a config change
    # without a restart.
    latency_p95_window = {"hours": latency_p95_window_hours(cfg, args)}
    # The global check interval, shared with the dashboard server:
    # the checker loop keeps it in sync across SIGHUP reloads, so
    # GET /readyz judges staleness against the interval in effect
    # without a restart.
    readiness_interval = {"seconds": cfg.get("interval_seconds", 30)}
    # The monitor's start time, captured before the checker thread
    # starts: GET /healthz reports it as the start time, and GET
    # /readyz only counts checks recorded at or after it, so a
    # check from the first round is never older than the start
    # time it is measured against.
    started_at = time.time()
    thread = threading.Thread(
        target=monitor_loop,
        args=(cfg, history, path, args, stop),
        kwargs={"config_path": config_path,
                "reload_requested": reload_requested,
                "live_endpoints": live_endpoints,
                "live_sources": live_sources,
                "sla_alerts": sla_alerts,
                "cert_alerts": cert_alerts,
                "alert_records": alert_records,
                "latency_p95_alerts": latency_p95_alerts,
                "latency_p99_alerts": latency_p99_alerts,
                "latency_p95_window": latency_p95_window,
                "readiness_interval": readiness_interval},
        name="checker", daemon=True)
    thread.start()
    log.info("dashboard at http://%s:%d/ — checking %d endpoint(s) every %ds "
             "(send SIGHUP to reload the config)",
             host, port, len(live_endpoints),
             cfg.get("interval_seconds", 30))
    try:
        serve(history, live_endpoints, host=host, port=port,
              status_page_sources=live_sources, sla_alerts=sla_alerts,
              cert_alerts=cert_alerts, alert_records=alert_records,
              latency_p95_alerts=latency_p95_alerts,
              latency_p99_alerts=latency_p99_alerts,
              latency_p95_window=latency_p95_window,
              started_at=started_at,
              interval_seconds=readiness_interval)
    except KeyboardInterrupt:
        stop.set()
    finally:
        save_history(history, path)


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="healthcheck",
        description="Tiny service health monitor with a status dashboard.")
    parser.add_argument("--config", default="config.json",
                        help="JSON config file (default: config.json)")
    parser.add_argument("--version", action="version",
                        version=f"healthcheck {__version__}",
                        help="print the healthcheck version and exit — "
                             "no config file is read, so a deploy script "
                             "can ask the installed healthcheck what "
                             "version it is")
    parser.add_argument("--healthz", action="store_true",
                        help="print the liveness payload (the same JSON "
                             "GET /healthz serves — status, version, "
                             "started_at, uptime_seconds, endpoints) "
                             "from the config and the persisted "
                             "history and exit 0 when the status is "
                             "ok, 1 when it is not — no monitor "
                             "starts, so a deploy script or CI can "
                             "ask for the liveness payload without "
                             "scraping the dashboard")
    parser.add_argument("--readyz", action="store_true",
                        help="print the readiness payload (the same JSON "
                             "GET /readyz serves — status, version, "
                             "started_at, uptime_seconds, endpoints, "
                             "checked_endpoints, pending_endpoints, "
                             "last_check_at, staleness_seconds, "
                             "staleness_threshold_seconds, reason) from "
                             "the persisted history and exit 0 when the "
                             "monitor is ready, 1 when it is not — no "
                             "monitor starts, so a deploy script or CI "
                             "can probe readiness without scraping the "
                             "dashboard; --endpoint NAME scopes it to "
                             "one endpoint, and the exit code then "
                             "judges only that endpoint")
    parser.add_argument("--status", action="store_true",
                        help="print the full status payload (the same "
                             "JSON GET /api/status serves — "
                             "generated_at and the per-endpoint "
                             "status, uptime, latency, and incidents) "
                             "from the persisted history and exit 0 "
                             "when every endpoint is UP or in "
                             "MAINTENANCE, 1 when any is DOWN, "
                             "SKIPPED, or UNKNOWN (never checked) — "
                             "no monitor starts, so a script can read "
                             "the full status without scraping the "
                             "dashboard; --endpoint NAME scopes it to "
                             "one endpoint, and the exit code then "
                             "judges only that endpoint")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--once", action="store_true",
                        help="check every endpoint once and exit")
    parser.add_argument("--check", nargs="?", const="__all__",
                        default=None, metavar="NAME",
                        help="dry run: validate the config, check every "
                             "endpoint once (or just the named one, with "
                             "its dependencies) and exit with 0 when all "
                             "checked endpoints are up, 1 when any is "
                             "down — no history is written, no alert "
                             "fires, no dashboard starts")
    parser.add_argument("--history-file", default=None,
                        help="persist check history to this JSON file "
                             "(overrides the config file's history_file)")
    parser.add_argument("--webhook-url", default=None,
                        help="POST a JSON alert to this URL when an "
                             "endpoint changes state (overrides the "
                             "config file's webhook_url)")
    parser.add_argument("--flap-threshold", type=int, default=None,
                        help="confirm an outage after this many "
                             "consecutive failed checks (overrides the "
                             "config file's flap_threshold, default 3) — "
                             "also the default alert_threshold, the "
                             "number of failures before an endpoint pages")
    parser.add_argument("--alert-threshold", default=None,
                        action="append", metavar="NAME=N",
                        help="page the named endpoint only after N "
                             "consecutive failed checks (overrides the "
                             "config file's alert_threshold for that "
                             "endpoint; repeatable) — the endpoint still "
                             "flips DOWN at the flap threshold, the alert "
                             "just waits for N")
    parser.add_argument("--alert-cooldown", default=None,
                        action="append", metavar="NAME=SECONDS",
                        help="page the named endpoint again every "
                             "SECONDS seconds while its outage continues "
                             "(overrides the config file's "
                             "alert_cooldown_s for that endpoint; "
                             "repeatable) — the first page of an outage "
                             "is immediate, a recovery clears the "
                             "cooldown, and without a cooldown an "
                             "endpoint pages exactly once per outage")
    parser.add_argument("--expect-status", default=None,
                        action="append", metavar="NAME=STATUS",
                        help="require this exact HTTP status code from "
                             "the named endpoint (overrides the config "
                             "file's expect_status for that endpoint; "
                             "repeatable)")
    parser.add_argument("--max-latency", default=None,
                        action="append", metavar="NAME=MS",
                        help="fail the named endpoint's check when its "
                             "latency exceeds MS milliseconds (overrides "
                             "the config file's max_latency_ms for that "
                             "endpoint; repeatable)")
    parser.add_argument("--latency-p95-threshold", default=None,
                        action="append", metavar="NAME=MS",
                        help="raise a latency alert for the named "
                             "endpoint when its p95 latency over the "
                             "last 24 hours exceeds MS milliseconds "
                             "(overrides the config file's "
                             "latency_p95_threshold_ms for that "
                             "endpoint; repeatable) — advisory only, "
                             "the endpoint stays UP, and one webhook "
                             "alert fires per crossing when a webhook "
                             "is configured")
    parser.add_argument("--latency-p99-threshold", default=None,
                        action="append", metavar="NAME=MS",
                        help="raise a latency alert for the named "
                             "endpoint when its p99 latency over the "
                             "endpoint's window exceeds MS milliseconds "
                             "(overrides the config file's "
                             "latency_p99_threshold_ms for that "
                             "endpoint; repeatable) — advisory only, "
                             "the endpoint stays UP, and one webhook "
                             "alert fires per crossing when a webhook "
                             "is configured")
    parser.add_argument("--latency-p95-window", default=None,
                        action="append", metavar="NAME=HOURS",
                        help="judge the named endpoint's p95 latency "
                             "surfaces over the last HOURS hours "
                             "instead of the configured default window "
                             "(overrides the config file's "
                             "latency_p95_window_hours for that "
                             "endpoint; repeatable)")
    parser.add_argument("--check-interval", default=None,
                        action="append", metavar="NAME=SECONDS",
                        help="check the named endpoint every SECONDS "
                             "seconds instead of the global "
                             "interval_seconds (overrides the config "
                             "file's check_interval_s for that "
                             "endpoint; repeatable)")
    parser.add_argument("--no-retry-on-failure", action="store_true",
                        help="do not retry a failed check once before "
                             "counting it as down (retries are on by "
                             "default; a global retry_on_failure or a "
                             "per-endpoint retry_on_failure in the "
                             "config file disables them too)")
    parser.add_argument("--status-page", default=None, metavar="PATH",
                        help="write a self-contained static HTML status "
                             "page from the persisted check history to "
                             "PATH and exit (combines with --once to "
                             "check first, then render)")
    parser.add_argument("--status-page-source", default=None,
                        action="append", metavar="LABEL=PATH",
                        help="merge another healthcheck instance's "
                             "persisted history file (or its GET "
                             "/api/status, when the value is an "
                             "http(s) URL) into the static status page "
                             "as an extra source, labelled LABEL in "
                             "the page (repeatable; needs "
                             "--status-page). Merges with the config "
                             "file's status_page_sources; a flag with "
                             "the same label replaces that entry")
    parser.add_argument("--sla-report", default=None, nargs="?",
                        const="current", metavar="YYYY-MM",
                        help="print the monthly SLA report (uptime per "
                             "endpoint vs its sla_target, with breaches) "
                             "for the given month and exit; with no month "
                             "given, the current month is used")
    parser.add_argument("--sla-format", default="text",
                        choices=["text", "csv", "json"],
                        help="format for --sla-report: plain text "
                             "(default), CSV, or JSON — the CSV and JSON "
                             "exports add per-endpoint incident counts, "
                             "downtime, and latency percentiles over the "
                             "month")
    parser.add_argument("--sla-out", default=None, metavar="PATH",
                        help="write the --sla-report output to PATH "
                             "instead of printing it")
    parser.add_argument("--incidents", action="store_true",
                        help="export the recorded incident history "
                             "(the same incidents the dashboard, GET "
                             "/api/incidents, and the static status "
                             "page show) and exit")
    parser.add_argument("--incidents-format", default="text",
                        choices=["text", "csv", "json"],
                        help="format for --incidents: plain text "
                             "(default), CSV (one row per incident), "
                             "or JSON")
    parser.add_argument("--incidents-out", default=None, metavar="PATH",
                        help="write the --incidents output to PATH "
                             "instead of printing it")
    parser.add_argument("--endpoint", default=None, metavar="NAME",
                        help="with --readyz, --status, --incidents, "
                             "--sla-report, --sla-alert, "
                             "--latency-p95-alert, "
                             "--latency-p99-alert, "
                             "--cert-expiry-alert, "
                             "--uptime-report, "
                             "--downtime-report, "
                             "--cert-expiry-report, "
                             "--latency-p95-report, or "
                             "--latency-p99-report: report or alert "
                             "on only this endpoint (an unknown name "
                             "is an error, like GET /api/incidents "
                             "answers a bad ?endpoint= with a 400)")
    parser.add_argument("--limit", type=int, default=None, metavar="N",
                        help="with --incidents: export at most N "
                             "incidents per endpoint, newest first "
                             "(must be a positive integer)")
    parser.add_argument("--uptime-report", action="store_true",
                        help="print the rolling-window uptime / SLA "
                             "summary per endpoint (the same figures "
                             "GET /api/uptime returns, as plain text) "
                             "and exit")
    parser.add_argument("--uptime-out", default=None, metavar="PATH",
                        help="write the --uptime-report output to PATH "
                             "instead of printing it")
    parser.add_argument("--uptime-format", default="text",
                        choices=["text", "csv", "json"],
                        help="format for --uptime-report: plain text "
                             "(default), CSV, or JSON — the CSV and JSON "
                             "exports carry the same rows as the text "
                             "report, with the uptime % and downtime per "
                             "window as numbers, plus the SLA verdict "
                             "against the 30-day figure")
    parser.add_argument("--downtime-report", action="store_true",
                        help="print the rolling-window downtime per "
                             "endpoint (the same figures GET /api/uptime "
                             "returns, as plain text) and exit")
    parser.add_argument("--downtime-out", default=None, metavar="PATH",
                        help="write the --downtime-report output to PATH "
                             "instead of printing it")
    parser.add_argument("--downtime-format", default="text",
                        choices=["text", "csv", "json"],
                        help="format for --downtime-report: plain text "
                             "(default), CSV, or JSON — the CSV and JSON "
                             "exports carry the same rows as the text "
                             "report, with the downtime per window as "
                             "numbers in seconds, plus the total across "
                             "endpoints")
    parser.add_argument("--sla-alert", default=None, nargs="?",
                        const="current", metavar="YYYY-MM",
                        help="fire a webhook alert for every endpoint "
                             "breaching its sla_target in the given "
                             "month and exit (one alert per endpoint "
                             "per month); with no month given, the "
                             "current month is used. Needs a webhook "
                             "URL in the config (or --webhook-url) or "
                             "a per-endpoint webhook — with none "
                             "configured, nothing is sent")
    parser.add_argument("--latency-p95-alert", action="store_true",
                        help="fire a webhook alert for every endpoint "
                             "whose windowed p95 latency over its window "
                             "is above its "
                             "latency_p95_threshold_ms and exit (one "
                             "alert per endpoint per invocation). "
                             "Needs a webhook URL in the config (or "
                             "--webhook-url) or a per-endpoint webhook "
                             "— with none configured, nothing is sent")
    parser.add_argument("--latency-p99-alert", action="store_true",
                        help="fire a webhook alert for every endpoint "
                             "whose windowed p99 latency over its window "
                             "is above its "
                             "latency_p99_threshold_ms and exit (one "
                             "alert per endpoint per invocation). "
                             "Needs a webhook URL in the config (or "
                             "--webhook-url) or a per-endpoint webhook "
                             "— with none configured, nothing is sent")
    parser.add_argument("--cert-expiry-alert", action="store_true",
                        help="fire a webhook alert for every endpoint "
                             "whose TLS certificate is inside its "
                             "cert_expiry_warn_days window and exit (one "
                             "alert per endpoint per invocation). "
                             "Needs a webhook URL in the config (or "
                             "--webhook-url) or a per-endpoint webhook "
                             "— with none configured, nothing is sent")
    parser.add_argument("--cert-expiry-report", action="store_true",
                        help="print every endpoint's certificate expiry "
                             "from the persisted history (days left, "
                             "soonest first, with a summary line) and exit")
    parser.add_argument("--cert-expiry-out", default=None, metavar="PATH",
                        help="write the --cert-expiry-report output to PATH "
                             "instead of printing it")
    parser.add_argument("--cert-expiry-format", default="text",
                        choices=["text", "csv", "json"],
                        help="format for --cert-expiry-report: plain text "
                             "(default), CSV, or JSON — the CSV and JSON "
                             "exports carry the same rows as the text "
                             "report, plus the expiry epoch and days "
                             "remaining as numbers")
    parser.add_argument("--latency-p95-report", action="store_true",
                        help="print every endpoint's p95 latency over "
                             "its lookback window (the configured "
                             "default, 24 hours unless the config or "
                             "an endpoint override says otherwise — "
                             "see --latency-p95-window-hours) against its "
                             "latency_p95_threshold_ms from the persisted "
                             "history (alerting first, with a summary "
                             "line) and exit")
    parser.add_argument("--latency-p95-format", default="text",
                        choices=["text", "csv", "json"],
                        help="format for --latency-p95-report: plain text "
                             "(default), CSV, or JSON — the CSV and JSON "
                             "exports carry the same rows as the text "
                             "report, plus the p95, threshold, and overage "
                             "as numbers")
    parser.add_argument("--latency-p95-out", default=None, metavar="PATH",
                        help="write the --latency-p95-report output to PATH "
                             "instead of printing it")
    parser.add_argument("--latency-p95-window-hours", default=None,
                        type=float, metavar="HOURS",
                        help="look back HOURS for --latency-p95-report "
                             "instead of the default 24 — wins over a "
                             "per-endpoint latency_p95_window_hours "
                             "override too; a positive number, "
                             "fractions allowed (e.g. 0.5 for the last "
                             "half hour)")
    parser.add_argument("--latency-p99-report", action="store_true",
                        help="print every endpoint's p99 latency over "
                             "its lookback window (the configured "
                             "default, 24 hours unless the config or "
                             "an endpoint override says otherwise — "
                             "see --latency-p99-window-hours) against its "
                             "latency_p99_threshold_ms from the persisted "
                             "history (alerting first, with a summary "
                             "line) and exit")
    parser.add_argument("--latency-p99-format", default="text",
                        choices=["text", "csv", "json"],
                        help="format for --latency-p99-report: plain text "
                             "(default), CSV, or JSON — the CSV and JSON "
                             "exports carry the same rows as the text "
                             "report, plus the p99, threshold, and overage "
                             "as numbers")
    parser.add_argument("--latency-p99-out", default=None, metavar="PATH",
                        help="write the --latency-p99-report output to PATH "
                             "instead of printing it")
    parser.add_argument("--latency-p99-window-hours", default=None,
                        type=float, metavar="HOURS",
                        help="look back HOURS for --latency-p99-report "
                             "instead of the default 24 — wins over a "
                             "per-endpoint latency_p95_window_hours "
                             "override too; a positive number, "
                             "fractions allowed (e.g. 0.5 for the last "
                             "half hour)")
    parser.add_argument("--latency-p95-default-window-hours", default=None,
                        type=float, metavar="HOURS",
                        help="default lookback window in hours for the "
                             "dashboard, the digest, and the live p95 "
                             "alerts (overrides the config file's "
                             "latency_p95_window_hours, 24 by default) — "
                             "also the fallback when --latency-p95-report "
                             "or GET /api/latency-p95 is given no window")
    args = parser.parse_args(argv)
    if args.status_page_source and not args.status_page:
        parser.error("--status-page-source needs --status-page")
    if (args.sla_format != "text" or args.sla_out) and not args.sla_report:
        parser.error("--sla-format and --sla-out need --sla-report")
    if (args.incidents_format != "text" or args.incidents_out
            or args.limit is not None) \
            and not args.incidents:
        parser.error("--incidents-format, --incidents-out "
                     "and --limit need --incidents")
    if args.endpoint is not None and not (args.readyz
                                          or args.status
                                          or args.incidents
                                          or args.sla_report
                                          or args.sla_alert
                                          or args.latency_p95_alert
                                          or args.latency_p99_alert
                                          or args.cert_expiry_alert
                                          or args.uptime_report
                                          or args.downtime_report
                                          or args.cert_expiry_report
                                          or args.latency_p95_report
                                          or args.latency_p99_report):
        parser.error("--endpoint needs --readyz, --status, "
                     "--incidents, "
                     "--sla-report, --sla-alert, "
                     "--latency-p95-alert, --latency-p99-alert, "
                     "--cert-expiry-alert, --uptime-report, "
                     "--downtime-report, --cert-expiry-report, "
                     "--latency-p95-report, or --latency-p99-report")
    if args.uptime_out and not args.uptime_report:
        parser.error("--uptime-out needs --uptime-report")
    if args.uptime_format != "text" and not args.uptime_report:
        parser.error("--uptime-format needs --uptime-report")
    if args.downtime_out and not args.downtime_report:
        parser.error("--downtime-out needs --downtime-report")
    if args.downtime_format != "text" and not args.downtime_report:
        parser.error("--downtime-format needs --downtime-report")
    if args.cert_expiry_out and not args.cert_expiry_report:
        parser.error("--cert-expiry-out needs --cert-expiry-report")
    if args.cert_expiry_format != "text" and not args.cert_expiry_report:
        parser.error("--cert-expiry-format needs --cert-expiry-report")
    if args.latency_p95_out and not args.latency_p95_report:
        parser.error("--latency-p95-out needs --latency-p95-report")
    if args.latency_p95_format != "text" and not args.latency_p95_report:
        parser.error("--latency-p95-format needs --latency-p95-report")
    if args.latency_p95_window_hours is not None \
            and not args.latency_p95_report:
        parser.error("--latency-p95-window-hours needs "
                     "--latency-p95-report")
    if args.latency_p95_window_hours is not None and (
            not math.isfinite(args.latency_p95_window_hours)
            or args.latency_p95_window_hours <= 0):
        parser.error("--latency-p95-window-hours must be a positive "
                     "number of hours")
    if args.latency_p99_out and not args.latency_p99_report:
        parser.error("--latency-p99-out needs --latency-p99-report")
    if args.latency_p99_format != "text" and not args.latency_p99_report:
        parser.error("--latency-p99-format needs --latency-p99-report")
    if args.latency_p99_window_hours is not None \
            and not args.latency_p99_report:
        parser.error("--latency-p99-window-hours needs "
                     "--latency-p99-report")
    if args.latency_p99_window_hours is not None and (
            not math.isfinite(args.latency_p99_window_hours)
            or args.latency_p99_window_hours <= 0):
        parser.error("--latency-p99-window-hours must be a positive "
                     "number of hours")
    if args.latency_p95_default_window_hours is not None and (
            not math.isfinite(args.latency_p95_default_window_hours)
            or args.latency_p95_default_window_hours <= 0):
        parser.error("--latency-p95-default-window-hours must be a "
                     "positive number of hours")
    cfg = load_config(args.config)
    try:
        apply_expect_status_overrides(cfg, args)
        apply_max_latency_overrides(cfg, args)
        apply_latency_p95_threshold_overrides(cfg, args)
        apply_latency_p99_threshold_overrides(cfg, args)
        apply_latency_p95_window_overrides(cfg, args)
        apply_check_interval_overrides(cfg, args)
        apply_alert_threshold_overrides(cfg, args)
        resolve_alert_thresholds(cfg, args)
        resolve_retry_settings(cfg, args)
        apply_alert_cooldown_overrides(cfg, args)
        resolve_alert_cooldowns(cfg, args)
    except ValueError as exc:
        parser.error(str(exc))
    history = None
    if args.sla_report:
        if args.sla_report == "current":
            now = time.localtime()
            year, month = now.tm_year, now.tm_mon
        else:
            try:
                year, month = parse_month(args.sla_report)
            except ValueError as exc:
                parser.error(str(exc))
        path = history_path(cfg, args)
        history = load_history(path, maxlen=cfg.get("history", 100))
        endpoints = cfg.get("endpoints", [])
        if args.endpoint is not None:
            scoped = [ep for ep in endpoints
                      if ep["name"] == args.endpoint]
            if not scoped:
                # An unknown --endpoint: an error, not an empty
                # report — same rule as --incidents, and as GET
                # /api/sla, which answers a bad ?endpoint=
                # with a 400, so a typo does not silently
                # report on nothing.
                parser.error(f"unknown endpoint: {args.endpoint}")
            endpoints = scoped
        # The report covers only the scoped endpoints, so the
        # text report, the CSV, and the JSON — built on the
        # shared `sla_report_payload` — all agree with each
        # other and with the filtered live endpoint; the
        # breaches list then names only the rows served.
        report = sla_report(history, endpoints, year, month)
        if args.sla_format == "csv":
            output = render_sla_report_csv(report, year, month)
        elif args.sla_format == "json":
            output = render_sla_report_json(report, year, month)
        else:
            output = render_sla_report(report, year, month)
        if args.sla_out:
            with open(args.sla_out, "w", encoding="utf-8") as fh:
                fh.write(output)
        else:
            print(output, end="")
        return 0
    if args.incidents:
        if args.limit is not None and args.limit < 1:
            parser.error("--limit must be a positive integer, not "
                         f"{args.limit}")
        path = history_path(cfg, args)
        history = load_history(path, maxlen=cfg.get("history", 100))
        try:
            report = incidents_report(
                history, cfg.get("endpoints", []),
                name=args.endpoint, limit=args.limit)
        except ValueError as exc:
            # An unknown --endpoint: an error, not an empty
            # report — same rule as GET /api/incidents, which
            # answers a bad ?endpoint= with a 400.
            parser.error(str(exc))
        if args.incidents_format == "csv":
            output = render_incidents_report_csv(report)
        elif args.incidents_format == "json":
            output = render_incidents_report_json(report)
        else:
            output = render_incidents_report(report)
        if args.incidents_out:
            with open(args.incidents_out, "w", encoding="utf-8") as fh:
                fh.write(output)
        else:
            print(output, end="")
        return 0
    if args.uptime_report:
        path = history_path(cfg, args)
        history = load_history(path, maxlen=cfg.get("history", 100))
        endpoints = cfg.get("endpoints", [])
        if args.endpoint is not None:
            scoped = [ep for ep in endpoints
                      if ep["name"] == args.endpoint]
            if not scoped:
                # An unknown --endpoint: an error, not an empty
                # report — same rule as --incidents, and as GET
                # /api/uptime, which answers a bad ?endpoint=
                # with a 400, so a typo does not silently
                # report on nothing.
                parser.error(f"unknown endpoint: {args.endpoint}")
            endpoints = scoped
        # The snapshot covers only the scoped endpoints, so the
        # text report, the CSV, and the JSON — built on the
        # shared `uptime_report_payload` — all agree with each
        # other and with the filtered live endpoint.
        snapshot = uptime_snapshot(history, endpoints)
        if args.uptime_format == "csv":
            output = render_uptime_report_csv(snapshot)
        elif args.uptime_format == "json":
            output = render_uptime_report_json(snapshot)
        else:
            output = render_uptime_report(snapshot)
        if args.uptime_out:
            with open(args.uptime_out, "w", encoding="utf-8") as fh:
                fh.write(output)
        else:
            print(output, end="")
        return 0
    if args.downtime_report:
        path = history_path(cfg, args)
        history = load_history(path, maxlen=cfg.get("history", 100))
        endpoints = cfg.get("endpoints", [])
        if args.endpoint is not None:
            scoped = [ep for ep in endpoints
                      if ep["name"] == args.endpoint]
            if not scoped:
                # An unknown --endpoint: an error, not an empty
                # report — same rule as --incidents, and as GET
                # /api/downtime, which answers a bad ?endpoint=
                # with a 400, so a typo does not silently
                # report on nothing.
                parser.error(f"unknown endpoint: {args.endpoint}")
            endpoints = scoped
        # The snapshot covers only the scoped endpoints, so the
        # text report, the CSV, and the JSON — built on the
        # shared `downtime_report_payload` — all agree with each
        # other and with the filtered live endpoint; the Total
        # row sums only the rows actually served.
        snapshot = downtime_snapshot(history, endpoints)
        if args.downtime_format == "csv":
            output = render_downtime_report_csv(snapshot)
        elif args.downtime_format == "json":
            output = render_downtime_report_json(snapshot)
        else:
            output = render_downtime_report(snapshot)
        if args.downtime_out:
            with open(args.downtime_out, "w", encoding="utf-8") as fh:
                fh.write(output)
        else:
            print(output, end="")
        return 0
    if args.cert_expiry_report:
        path = history_path(cfg, args)
        history = load_history(path, maxlen=cfg.get("history", 100))
        endpoints = cfg.get("endpoints", [])
        if args.endpoint is not None:
            scoped = [ep for ep in endpoints
                      if ep["name"] == args.endpoint]
            if not scoped:
                # An unknown --endpoint: an error, not an empty
                # report — same rule as --incidents, and as GET
                # /api/cert-expiry, which answers a bad ?endpoint=
                # with a 400, so a typo does not silently
                # report on nothing.
                parser.error(f"unknown endpoint: {args.endpoint}")
            endpoints = scoped
        # The snapshot covers only the scoped endpoints, so the
        # text report, the CSV, and the JSON — built on the
        # shared `cert_expiry_report_payload` — all agree with
        # each other and with the filtered live endpoint; the
        # summary then counts only the rows actually served.
        snapshot = cert_expiry_snapshot(history, endpoints)
        if args.cert_expiry_format == "csv":
            output = render_cert_expiry_report_csv(snapshot)
        elif args.cert_expiry_format == "json":
            output = render_cert_expiry_report_json(snapshot)
        else:
            output = render_cert_expiry_report(snapshot)
        if args.cert_expiry_out:
            with open(args.cert_expiry_out, "w", encoding="utf-8") as fh:
                fh.write(output)
        else:
            print(output, end="")
        return 0
    if args.latency_p95_report:
        path = history_path(cfg, args)
        history = load_history(path, maxlen=cfg.get("history", 100))
        # A window on the flag wins — over the default and over
        # any per-endpoint override; otherwise the report reads
        # the configured default (24 unless the config or the
        # --latency-p95-default-window-hours flag says otherwise)
        # with each endpoint's own override applied, so the
        # one-shot report agrees with the dashboard.
        window_hours = (args.latency_p95_window_hours
                        if args.latency_p95_window_hours is not None
                        else latency_p95_window_hours(cfg, args))
        endpoints = cfg.get("endpoints", [])
        if args.endpoint is not None:
            scoped = [ep for ep in endpoints
                      if ep["name"] == args.endpoint]
            if not scoped:
                # An unknown --endpoint: an error, not an empty
                # report — same rule as --incidents, and as GET
                # /api/latency-p95, which answers a bad ?endpoint=
                # with a 400, so a typo does not silently
                # report on nothing.
                parser.error(f"unknown endpoint: {args.endpoint}")
            endpoints = scoped
        # The snapshot covers only the scoped endpoints, so the
        # text report, the CSV, and the JSON — built on the
        # shared `latency_p95_report_payload` — all agree with
        # each other and with the filtered live endpoint; the
        # summary then counts only the rows actually served.
        snapshot = latency_p95_snapshot(
            history, endpoints,
            window_hours=window_hours,
            uniform_window_hours=args.latency_p95_window_hours)
        if args.latency_p95_format == "csv":
            output = render_latency_p95_report_csv(snapshot)
        elif args.latency_p95_format == "json":
            output = render_latency_p95_report_json(snapshot)
        else:
            output = render_latency_p95_report(snapshot)
        if args.latency_p95_out:
            with open(args.latency_p95_out, "w", encoding="utf-8") as fh:
                fh.write(output)
        else:
            print(output, end="")
        return 0
    if args.latency_p99_report:
        path = history_path(cfg, args)
        history = load_history(path, maxlen=cfg.get("history", 100))
        # A window on the flag wins — over the default and over
        # any per-endpoint override; otherwise the report reads
        # the configured default (24 unless the config or the
        # --latency-p95-default-window-hours flag says otherwise)
        # with each endpoint's own override applied, so the
        # one-shot report agrees with the dashboard. The p99 is
        # judged over the same window as the p95, so the two
        # reports can never disagree about the window either.
        window_hours = (args.latency_p99_window_hours
                        if args.latency_p99_window_hours is not None
                        else latency_p95_window_hours(cfg, args))
        endpoints = cfg.get("endpoints", [])
        if args.endpoint is not None:
            scoped = [ep for ep in endpoints
                      if ep["name"] == args.endpoint]
            if not scoped:
                # An unknown --endpoint: an error, not an empty
                # report — same rule as --incidents, and as GET
                # /api/latency-p99, which answers a bad ?endpoint=
                # with a 400, so a typo does not silently
                # report on nothing.
                parser.error(f"unknown endpoint: {args.endpoint}")
            endpoints = scoped
        # The snapshot covers only the scoped endpoints, so the
        # text report, the CSV, and the JSON — built on the
        # shared `latency_p99_report_payload` — all agree with
        # each other and with the filtered live endpoint; the
        # summary then counts only the rows actually served.
        snapshot = latency_p99_snapshot(
            history, endpoints,
            window_hours=window_hours,
            uniform_window_hours=args.latency_p99_window_hours)
        if args.latency_p99_format == "csv":
            output = render_latency_p99_report_csv(snapshot)
        elif args.latency_p99_format == "json":
            output = render_latency_p99_report_json(snapshot)
        else:
            output = render_latency_p99_report(snapshot)
        if args.latency_p99_out:
            with open(args.latency_p99_out, "w", encoding="utf-8") as fh:
                fh.write(output)
        else:
            print(output, end="")
        return 0
    if args.sla_alert:
        if args.sla_alert == "current":
            now = time.localtime()
            year, month = now.tm_year, now.tm_mon
        else:
            try:
                year, month = parse_month(args.sla_alert)
            except ValueError as exc:
                parser.error(str(exc))
        path = history_path(cfg, args)
        history = load_history(path, maxlen=cfg.get("history", 100))
        endpoints = cfg.get("endpoints", [])
        if args.endpoint is not None:
            scoped = [ep for ep in endpoints
                      if ep["name"] == args.endpoint]
            if not scoped:
                # An unknown --endpoint: an error, not a silent
                # no-op — same rule as --sla-report, checked
                # before the no-webhook return below so a typo
                # cannot pass just because nothing could have
                # been sent anyway.
                parser.error(f"unknown endpoint: {args.endpoint}")
            endpoints = scoped
        sla_alerter = make_sla_alerter(cfg, args)
        if sla_alerter is None:
            print("No webhook configured; no SLA breach alert sent.")
            return 0
        # Only the scoped endpoints are evaluated, so another
        # endpoint's breach neither pages nor is recorded as
        # alerted by a run that named one service.
        sent = sla_alerter.maybe_alert(history, endpoints, year, month)
        if sent:
            for payload in sent:
                print(f"SLA breach alert sent for {payload['endpoint']}: "
                      f"{payload['uptime_pct']:.1f}% vs target "
                      f"{payload['target']:.1f}% "
                      f"(short {payload['shortfall_pct']:.1f}pp) "
                      f"in {payload['month']}")
        else:
            print("No SLA breaches to alert on.")
        return 0
    if args.latency_p95_alert:
        path = history_path(cfg, args)
        history = load_history(path, maxlen=cfg.get("history", 100))
        endpoints = cfg.get("endpoints", [])
        if args.endpoint is not None:
            scoped = [ep for ep in endpoints
                      if ep["name"] == args.endpoint]
            if not scoped:
                # An unknown --endpoint: an error, not a silent
                # no-op — same rule as --sla-alert, checked
                # before the no-webhook return below so a typo
                # cannot pass just because nothing could have
                # been sent anyway.
                parser.error(f"unknown endpoint: {args.endpoint}")
            endpoints = scoped
        p95_alerter = make_latency_p95_alerter(cfg, args)
        if p95_alerter is None:
            print("No webhook configured; no latency p95 alert sent.")
            return 0
        # Only the scoped endpoints are evaluated, so another
        # endpoint's breach neither pages nor is recorded as
        # alerted by a run that named one service.
        sent = p95_alerter.maybe_alert(history, endpoints)
        if sent:
            for payload in sent:
                print(f"Latency p95 alert sent for "
                      f"{payload['endpoint']}: p95 "
                      f"{payload['p95_ms']:.1f} ms above threshold "
                      f"{payload['threshold_ms']:.1f} ms")
        else:
            print("No latency p95 breaches to alert on.")
        return 0
    if args.latency_p99_alert:
        path = history_path(cfg, args)
        history = load_history(path, maxlen=cfg.get("history", 100))
        endpoints = cfg.get("endpoints", [])
        if args.endpoint is not None:
            scoped = [ep for ep in endpoints
                      if ep["name"] == args.endpoint]
            if not scoped:
                # An unknown --endpoint: an error, not a silent
                # no-op — same rule as --latency-p95-alert,
                # checked before the no-webhook return below so
                # a typo cannot pass just because nothing could
                # have been sent anyway.
                parser.error(f"unknown endpoint: {args.endpoint}")
            endpoints = scoped
        p99_alerter = make_latency_p99_alerter(cfg, args)
        if p99_alerter is None:
            print("No webhook configured; no latency p99 alert sent.")
            return 0
        # Only the scoped endpoints are evaluated, so another
        # endpoint's breach neither pages nor is recorded as
        # alerted by a run that named one service.
        sent = p99_alerter.maybe_alert(history, endpoints)
        if sent:
            for payload in sent:
                print(f"Latency p99 alert sent for "
                      f"{payload['endpoint']}: p99 "
                      f"{payload['p99_ms']:.1f} ms above threshold "
                      f"{payload['threshold_ms']:.1f} ms")
        else:
            print("No latency p99 breaches to alert on.")
        return 0
    if args.cert_expiry_alert:
        path = history_path(cfg, args)
        history = load_history(path, maxlen=cfg.get("history", 100))
        endpoints = cfg.get("endpoints", [])
        if args.endpoint is not None:
            scoped = [ep for ep in endpoints
                      if ep["name"] == args.endpoint]
            if not scoped:
                # An unknown --endpoint: an error, not a silent
                # no-op — same rule as --latency-p99-alert,
                # checked before the no-webhook return below so
                # a typo cannot pass just because nothing could
                # have been sent anyway.
                parser.error(f"unknown endpoint: {args.endpoint}")
            endpoints = scoped
        cert_alerter = make_cert_alerter(cfg, args)
        if cert_alerter is None:
            print("No webhook configured; no cert expiry alert sent.")
            return 0
        # Only the scoped endpoints are evaluated, so another
        # endpoint's expiring certificate neither pages nor is
        # recorded as alerted by a run that named one service.
        sent = cert_alerter.maybe_alert(history, endpoints)
        if sent:
            for payload in sent:
                print(f"Cert expiry alert sent for "
                      f"{payload['endpoint']}: certificate expires in "
                      f"{payload['days_remaining']} day(s) "
                      f"(warn window {payload['warn_days']} days)")
        else:
            print("No certificates expiring soon to alert on.")
        return 0
    if args.healthz:
        path = history_path(cfg, args)
        history = load_history(path, maxlen=cfg.get("history", 100))
        # The same payload GET /healthz serves, built from the
        # config and the persisted history instead of a live
        # monitor — the start time is the earliest recorded check
        # (see healthz_payload_from_history), since the history
        # file carries no start time of its own. Exit 0 when the
        # status is ok, 1 when it is not, following the
        # --check/--readyz convention, so a deploy script or CI
        # can probe liveness from the exit code as well as the
        # JSON. Like the live endpoint, the status is ok whatever
        # the monitored endpoints' state.
        payload = healthz_payload_from_history(
            history, cfg.get("endpoints", []))
        print(json.dumps(payload, indent=2))
        return 0 if payload["status"] == "ok" else 1
    if args.readyz:
        path = history_path(cfg, args)
        history = load_history(path, maxlen=cfg.get("history", 100))
        # The same payload GET /readyz serves, judged from the
        # persisted history instead of a live monitor — the
        # start time is the earliest recorded check (see
        # readyz_payload_from_history), since the history file
        # carries no start time of its own. Exit 0 when ready,
        # 1 when not, so a deploy script or CI can probe
        # readiness from the exit code as well as the JSON.
        endpoints = cfg.get("endpoints", [])
        if args.endpoint is not None:
            scoped = [ep for ep in endpoints
                      if ep["name"] == args.endpoint]
            if not scoped:
                # An unknown --endpoint: an error, not a payload
                # for nothing — same rule as --status, so a typo
                # cannot pass a readiness gate silently.
                parser.error(f"unknown endpoint: {args.endpoint}")
            endpoints = scoped
        # The payload covers only the scoped endpoints, built by
        # the shared `readyz_payload_from_history` — so the
        # pending list, the newest check, the staleness window
        # (three times the scoped endpoint's own interval, not
        # the estate's longest), and the exit code below all
        # judge only the endpoint named. `started_at` stays the
        # earliest recorded check overall, the monitor-start
        # lower bound the unscoped flag reports.
        payload = readyz_payload_from_history(
            history, endpoints,
            interval_seconds=cfg.get("interval_seconds", 30))
        print(json.dumps(payload, indent=2))
        return 0 if payload["status"] == "ready" else 1
    if args.status:
        path = history_path(cfg, args)
        history = load_history(path, maxlen=cfg.get("history", 100))
        # The same payload GET /api/status serves, built from the
        # persisted history instead of a live monitor (see
        # status_payload_from_history) — the config's status page
        # sources and p95 window go in too, so the flag lists the
        # same sources and judges the percentiles over the same
        # window as the live endpoint. Exit 0 when every endpoint
        # is UP or in MAINTENANCE, 1 when any is DOWN, SKIPPED, or
        # UNKNOWN, following the --check convention, so a script
        # can gate on the exit code as well as parse the JSON. The
        # status is the snapshot's: an unconfirmed failure below
        # the flap threshold still shows UP and exits 0, exactly
        # as GET /api/status reports it.
        endpoints = cfg.get("endpoints", [])
        if args.endpoint is not None:
            scoped = [ep for ep in endpoints
                      if ep["name"] == args.endpoint]
            if not scoped:
                # An unknown --endpoint: an error, not an empty
                # payload — same rule as the reports, so a typo
                # does not silently report on nothing (and exit
                # 0 on the empty list).
                parser.error(f"unknown endpoint: {args.endpoint}")
            endpoints = scoped
        try:
            sources = merged_status_page_sources(cfg, args)
        except ValueError as exc:
            parser.error(str(exc))
        # The payload covers only the scoped endpoints, built by
        # the shared `status_payload_from_history` — so the
        # scoped row is the same row the unscoped flag (and GET
        # /api/status) serves, and the exit code below judges
        # only the rows actually printed.
        payload = status_payload_from_history(
            history, endpoints,
            status_page_sources=sources,
            latency_p95_window_hours=latency_p95_window_hours(
                cfg, args))
        print(json.dumps(payload, indent=2))
        return 0 if all(ep["status"] in ("UP", "MAINTENANCE")
                        for ep in payload["endpoints"]) else 1
    if args.check is not None:
        name = None if args.check == "__all__" else args.check
        try:
            _, code = dry_run_check(
                cfg.get("endpoints", []), name,
                retry=lambda ep: retry_enabled(cfg, ep, args))
        except ValueError as exc:
            parser.error(str(exc))
        return code
    if args.once:
        path = history_path(cfg, args)
        history = load_history(path, maxlen=cfg.get("history", 100))
        check_all(cfg.get("endpoints", []), history,
                  alerter=make_alerter(cfg, args),
                  flap_detector=FlapDetector(flap_threshold(cfg, args)),
                  retry=lambda ep: retry_enabled(cfg, ep, args))
        save_history(history, path)
    if args.status_page:
        if history is None:
            path = history_path(cfg, args)
            history = load_history(path, maxlen=cfg.get("history", 100))
        try:
            sources = merged_status_page_sources(cfg, args)
        except ValueError as exc:
            parser.error(str(exc))
        extra_sources = [
            load_status_page_source(
                src["label"], src.get("path") or src.get("url"), cfg)
            for src in sources]
        write_status_page(history, cfg.get("endpoints", []),
                          args.status_page,
                          extra_sources=extra_sources or None,
                          latency_p95_window_hours=latency_p95_window_hours(
                              cfg, args))
        log.info("status page written to %s", args.status_page)
        return 0
    if args.once:
        return 0
    run_forever(cfg, args.host, args.port, args, config_path=args.config)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
