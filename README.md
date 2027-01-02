# healthcheck

A tiny self-hosted service health monitor with a status dashboard.
Pure Python 3 standard library, zero dependencies.

It reads a list of HTTP/TCP endpoints from a config file, checks them on
a schedule (HTTP status + latency, TCP connect), tracks uptime per
endpoint, and serves a small status dashboard over `http.server`.

## What it is

- A monitor for a handful of your own services, running on one box.
- HTTP checks (ok on 2xx/3xx, with status code and latency recorded).
  An `http` endpoint can also assert on the response body
  (`expect_body` substring, `expect_body_regex` pattern): a 200
  that serves an error page is not "up". It can also assert on the
  exact status code (`expect_status`, e.g. 204 for a health
  endpoint that never returns 200): any other status is DOWN,
  with the expected and actual codes named. The dashboard and
  `GET /api/status` show the expected vs actual status per
  endpoint. An endpoint can also choose its HTTP method
  (`method`, e.g. `HEAD` for a headers-only check or `POST` for
  a health endpoint that only answers to POST); GET is the
  default, and the check sends no body. An endpoint can also send
  extra request headers with its checks (`headers`, e.g.
  `{"Authorization": "Bearer ..."}` for a health endpoint behind
  auth, or `{"X-Api-Key": "..."}`); the values are sent verbatim
  and are never shown anywhere — the dashboard and `GET
  /api/status` list only the header names, since a value is
  often a secret.
- Per-endpoint latency budgets (`max_latency_ms`): an endpoint
  can declare the slowest it may answer (e.g. 500 ms); a check
  that answers slower is DOWN, with the actual latency and the
  budget named in the error, and goes through the same flap
  rules as any other failure — a single slow check is
  unconfirmed, and the endpoint only flips to DOWN (and only
  alerts) after the threshold's consecutive slow checks. The
  dashboard gains a Latency budget column and `GET /api/status`
  gains `max_latency_ms` per endpoint, so a slow endpoint shows
  both numbers side by side. Set in the config file or with
  `--max-latency NAME=MS` (repeatable, flag wins); a bad value
  is rejected at config load, and a SIGHUP reload picks up
  changes.
- Per-endpoint p95 latency alerts (`latency_p95_threshold_ms`):
  an endpoint can declare the p95 latency it must stay within
  (e.g. 400 ms); when the p95 over the endpoint's window (24
  hours by default — see `latency_p95_window_hours` below; an
  endpoint can set its own window, so a slow endpoint that only
  matters over the last hour can watch the last hour while the
  rest of the estate watches the last day)
  crosses it, the endpoint is in a latency-alert state — advisory
  only, it stays UP — and one webhook alert fires per crossing,
  to the endpoint's own `webhook` URL when it has one, else the
  global `webhook_url`; a sustained breach pages exactly once,
  and a p95 that falls back below the threshold re-arms, so the
  next crossing pages again. `--latency-p95-alert` fires the same
  alerts once from the command line and exits, for a cron job or
  a manual check — a fresh process carries no record of an
  earlier crossing, so a sustained breach pages again on the
  next run; `--endpoint NAME` scopes it to one endpoint — only
  that endpoint is evaluated, so another endpoint's breach
  neither pages nor is recorded as alerted — and an unknown
  name is a usage error (exit 2), checked before the no-webhook
  early return so a typo cannot pass silently. `--latency-p95-report` prints every endpoint's
  windowed p95 against its threshold as plain text — alerting
  first (worst overage first), each row ending in its sample
  size (`(3 checks)` — how many latency readings the p95 is
  based on, 0 when none ran, threshold or not), with a
  summary line (with
  `--latency-p95-out PATH` to write it to a file instead, and
  `--latency-p95-window-hours N` to look back N hours instead
  of the configured default window — a positive number,
  fractions allowed, e.g. 0.5 for the last half hour, and an
  explicit per-call window wins over a per-endpoint override
  too) — so
  an operator can see the whole latency estate at a glance
  without opening the dashboard. `--latency-p95-format csv` /
  `json` exports the same rows as CSV or JSON instead (the CSV
  adds the window, the p95, `checks` — how many latency
  readings that p95 is based on, 0 when none ran in the
  window — threshold, and overage as numbers; the JSON adds
  the full snapshot rows, `checks` included, plus the summary
  counts),
  so the report can go into a spreadsheet or a script. `GET
  /api/latency-p95` on the dashboard server serves the same JSON
  live, so a script can poll the p95 state instead of re-running
  the export, with `?endpoint=NAME` to filter to one endpoint
  (an unknown name is a 400 with a JSON error, like
  `GET /api/incidents`) and `?window_hours=N` to look back N
  hours instead of the configured default window (an explicit
  per-call window wins over a per-endpoint override too; a bad
  window
  is a 400 with a JSON error the same way, like `?limit=N` on
  `GET /api/incidents`). `--endpoint NAME` scopes the
  one-shot report the same way — the text, CSV, and JSON all
  show only that endpoint, and the summary counts only the
  rows served (an unknown name is a usage error, exit 2).
  The payload names the window it covers
  (`window_hours`) — each row names its own window too — so a
  script can tell a 1-hour p95 from a 24-hour one. Shown as
  `ALERT 812.3 > 400 ms (3 checks)` in the
  dashboard's Latency p95 alert column (with the time the alert
  fired appended, before the sample-size count — how many
  latency readings the figure is based on, `(0 checks)` when
  none ran; the static status page's column shows the same), as `latency_p95_alert: true` in `GET
  /api/status`, and as a `healthcheck_latency_p95_alert` gauge
  (1 when breaching, 0 when inside) in `GET /metrics`. Set in
  the config file or with
  `--latency-p95-threshold NAME=MS` (repeatable, flag wins); a
  bad value is rejected at config load, and a SIGHUP reload
  picks up changes.
- Per-endpoint p99 latency alerts (`latency_p99_threshold_ms`):
  the same as the p95 alert, for the tail: an endpoint can
  declare the p99 latency it must stay within (e.g. 1500 ms);
  when the p99 over the endpoint's window crosses it, the
  endpoint is in a latency-alert state — advisory only, it stays
  UP — and one webhook alert fires per crossing, to the
  endpoint's own `webhook` URL when it has one, else the global
  `webhook_url`; a sustained breach pages exactly once, and a
  p99 that falls back below the threshold re-arms, so the next
  crossing pages again. The p99 is judged over the same window
  as the p95, so the two alert columns can never disagree about
  the window — and the two thresholds are independent, so a tail
  breach can alert while the p95 stays quiet, or the other way
  round. Shown as `ALERT 2012.3 > 1500 ms (3 checks)` in the
  dashboard's Latency p99 alert column (with the time the alert
  fired appended, before the sample-size count; the static
  status page's column shows the same), as `latency_p99_alert: true` in `GET /api/status`,
  as a `healthcheck_latency_p99_alert` gauge (1 when breaching,
  0 when inside) in `GET /metrics`, as its own section in the
  digest, and as a column on the static status page.
  `--latency-p99-report` prints every endpoint's windowed p99
  against its threshold as plain text — alerting first (worst
  overage first), each row ending in its sample size
  (`(3 checks)` — how many latency readings the p99 is based
  on, 0 when none ran, threshold or not), with a summary line
  (with `--latency-p99-out
  PATH` to write it to a file instead, and
  `--latency-p99-window-hours N` to look back N hours instead
  of the configured default window — an explicit per-call window
  wins over a per-endpoint override too) — so an operator can
  see the whole tail-latency estate at a glance without opening
  the dashboard. `--latency-p99-format csv` / `json` exports the
  same rows as CSV or JSON instead (the CSV adds the window, the
  p99, threshold, and overage as numbers; the JSON adds the full
  snapshot rows plus the summary counts), so the report can go
  into a spreadsheet or a script. `GET /api/latency-p99` on the
  dashboard server serves the same JSON live, so a script can poll
  the p99 state instead of re-running the export, with
  `?endpoint=NAME` to filter to one endpoint and
  `?window_hours=N` to look back N hours instead of the
  configured default window. `--endpoint NAME` scopes the
  one-shot report the same way — the text, CSV, and JSON all
  show only that endpoint, and the summary counts only the
  rows served (an unknown name is a usage error, exit 2).
  `--latency-p99-alert` fires the same alerts once from the
  command line and exits, for a cron job or a manual check — a
  fresh process carries no record of an earlier crossing, so a
  sustained breach pages again on the next run; `--endpoint NAME`
  scopes it to one endpoint — only that endpoint is evaluated,
  so another endpoint's breach neither pages nor is recorded as
  alerted — and an unknown name is a usage error (exit 2),
  checked before the no-webhook early return so a typo cannot
  pass silently. Set in the
  config file or with `--latency-p99-threshold NAME=MS`
  (repeatable, flag wins); a bad value is rejected at config
  load, and a SIGHUP reload picks up changes.
- Dry-run mode (`--check [NAME]`): validate the config, run one
  check pass over every endpoint (or just the named one, with its
  dependencies), print the per-endpoint verdict — UP/DOWN with
  status and latency, the rule that failed the check named in the
  error (a latency budget breach, an `expect_status` mismatch, a
  body assertion), SKIPPED with the dependency named, MAINTENANCE
  with the window — and exit 0 when all checked endpoints are up
  or in maintenance, 1 when any is down. Nothing is persisted,
  no alert fires, and no dashboard starts, so it is safe to run
  from a deploy script or CI. A single failed check is DOWN here:
  the flap threshold needs repeated rounds and does not apply to
  a one-shot pass. The retry rule does apply: a first-attempt
  failure is retried once, and the line prints "(retried once)"
  when a retry happened, so the dry run judges the same outcome
  the monitor would record.
- Per-endpoint check intervals (`check_interval_s`): an endpoint
  can define its own cadence (e.g. every 10 s for a flaky
  dependency, every 10 minutes for a slow-changing page) instead
  of the global `interval_seconds`. The scheduler checks each
  endpoint when it is due and sleeps until the next one is, so a
  fast endpoint does not wait on a slow one and a slow one is not
  checked every round. Set in the config file or with
  `--check-interval NAME=SECONDS` (repeatable, flag wins); a bad
  value is rejected at config load, and a SIGHUP reload picks up
  changes. A dependent that is due while its dependency is not
  due this round is still judged against the dependency's last
  recorded check. The dashboard gains a Check every column and
  `GET /api/status` gains `check_interval_s` per endpoint (or
  `null` when the endpoint uses the global interval).
- TCP connect checks for services without HTTP.
- Per-endpoint uptime % and recent check history.
- Flap detection: an endpoint only flips to DOWN (and only alerts)
  after 3 consecutive failed checks by default — a single blip is
  logged, not paged. The threshold is configurable per config, and
  each endpoint can set its own `alert_threshold` to page later
  than it flips (a noisy endpoint that flips DOWN at 3 failures
  can wait until 5 before it pages; one that recovers before its
  threshold never pages at all). An endpoint that stays down can
  page again every `alert_cooldown_s` seconds (off by default), so
  a long outage re-pages instead of going quiet; a recovery clears
  the cooldown, so the next outage pages immediately.
- Retry once before a failure counts: when a check fails it is
  immediately retried once, and only a second consecutive failure
  counts as DOWN for flap, alert, and uptime purposes — a blip
  that recovers on the retry is recorded as UP, with the retry
  noted in the history, on the dashboard, and in `GET /api/status`.
  Retries are on by default and can be disabled globally or per
  endpoint (`retry_on_failure`), or with `--no-retry-on-failure`.
- Maintenance windows: an endpoint can declare recurring weekly
  windows (`maintenance_windows`) during which it is not checked at
  all — no alert fires, no flap state changes, and uptime is
  untouched. The dashboard shows MAINTENANCE and lists the windows.
- Uptime % over the last 24 hours, 7 days, and 30 days, plus total
  downtime in each window, so a recent outage shows up even when
  the all-time figure still looks fine. `GET /api/uptime` returns
  the same summary per endpoint as JSON, with the endpoint's
  `sla_target` compared against the 30-day figure; `GET
  /api/status` carries the 30-day uptime and the downtime per
  window too. `--uptime-report` prints the same summary as plain
  text (with `--uptime-out PATH` to write it to a file instead,
  and `--uptime-format csv` / `json` to export the same rows as
  CSV or JSON instead — the CSV carries the uptime % and downtime
  per window as numbers, plus the SLA target, the 30-day verdict,
  and the shortfall; the JSON is the same payload `GET
  /api/uptime` serves), so it can go into a log or a script. `--downtime-report` prints
  the same downtime figures on their own — per endpoint, plus a
  total across endpoints (with `--downtime-out PATH` to write it
  to a file instead, and `--downtime-format csv` / `json` to
  export the same rows as CSV or JSON instead — the CSV carries
  the downtime per window as numbers in seconds, plus a Total
  row; the JSON is the same payload `GET /api/downtime`
  serves) — so an operator can see the monitor's whole
  outage load at a glance. `GET /api/downtime` on the dashboard
  server serves the same figures live as JSON — the same payload
  the report prints, per endpoint plus the total — with
  `?endpoint=NAME` to filter to one endpoint (an unknown name is
  a 400 with a JSON error, like `GET /api/incidents`).
- Down since: when an endpoint is DOWN the dashboard shows how long
  the outage has lasted ("12m 34s"), from the first failed check in
  the current run of failures — unconfirmed failures below the flap
  threshold count, so the clock starts when it first failed, not
  when the outage was confirmed. The same start time is in
  `GET /api/status` (`down_since`, epoch seconds, `null` when not
  down) and in `GET /metrics` as a `healthcheck_down_seconds` gauge
  (0 when up) and a `healthcheck_down_since_timestamp_seconds`
  gauge carrying the outage start itself (omitted when not down).
- A static status page: `python3 -m healthcheck.cli --config config.json --status-page status.html`
  renders the same view as the dashboard — current status, how long
  the current outage has lasted, uptime
  24h/7d/30d, latency sparkline, latency p50 / p95 / p99 over the
  configured window (24 hours by default — see
  `latency_p95_window_hours` below — ending in the sample size,
  `(3 checks)`; a remote source's figures end in the count its
  snapshot carries beside the percentiles, bare when an older
  snapshot carries none), a Latency p95 alert column
  right after the percentiles, and the Latency budget, Check every, and Retries
  columns after Latency, and the Alert at / Cooldown
  columns next to the Fail streak, plus the Method, Headers, HTTP
  status, and Cert expires columns after the Cooldown column, and
  Depends on / Maintenance columns after Cert expires, and
  a Last error column after the latency sparkline, and an SLA breach
  column after Last error, and a Downtime column right after
  Uptime 30d — plus
  a recent-incidents list per
  endpoint, as one self-contained HTML file with no external
  references, so it can be hosted anywhere with no server. It is a
  snapshot of the persisted history; regenerate it to update it.
  The Alert at column is the endpoint's own `alert_threshold`
  (the flap threshold in effect when it sets none) and the
  Cooldown column is its `alert_cooldown_s` (`-` when it never
  re-pages); a snapshot carries no alert records, so for a local
  source, unlike the live dashboard, it shows the configured
  cooldown rather than the time until the next re-page while an
  endpoint is DOWN. A remote source's Down since / Fail streak /
  Alert at / Cooldown cells render from the outage start, streak,
  threshold, cooldown and paged time its snapshot reports, like a
  local endpoint's — `300 s (re-alert in 3m 0s)` (`-` / 0 / the
  default threshold for an older snapshot that carries no
  down-alert fields, or a malformed one; a snapshot without the
  paged-time field shows the cooldown bare).
  The Down since column is the same figure the dashboard shows,
  from the same `History.down_since()` — the duration from the
  first failed check in the current run of failures (unconfirmed
  failures included) to the page's generated time, `-` when the
  endpoint is not DOWN.
  The Method column is the HTTP method the endpoint is checked
  with (`-` when it uses the default GET, and for TCP endpoints);
  Headers lists the names of the extra request headers the check
  sends, never the values (`-` when it sends none); HTTP status is
  `expected 204, got 200` when the endpoint asserts on a code, the
  bare actual code when it does not, `-` when no status was ever
  returned; Cert expires is whole days until the TLS certificate
  expires (`89d`, `12d (soon)` inside the warning window,
  `expired` once it has lapsed, `-` when no certificate was ever
  seen). All four come from the same helpers the dashboard reads,
  so the two pages can never disagree; a snapshot carries no alert
  records, so unlike the live dashboard the page does not append
  the time a cert-expiry alert fired for a local source. A remote
  source's Method / Headers cells render from the method and
  header names its snapshot reports, like a local endpoint's,
  and its HTTP status cell shows the expected and actual codes
  it reports (`expected 204, got 204`; `-` for an older
  snapshot that carries no request fields, or a malformed
  one). A remote
  source's Cert expires cell renders from the expiry, warning
  window and alerted-at time its snapshot reports, like a local
  endpoint's — `5d (soon) alerted 06:12` (`-` for an older
  snapshot that carries no cert fields, or a malformed one; a
  snapshot without the alerted-at field shows the days bare).
  The Latency budget column is the endpoint's `max_latency_ms`
  (`-` when it has none), Check every is its `check_interval_s`
  (`-` when it uses the global interval), and Retries is the
  retries spent on the most recent recorded check (`-` when never
  checked). All three come from the same helpers the dashboard
  reads, so the two pages can never disagree; a remote
  source's three cells render from the interval, budget and
  retries its snapshot reports, like a local endpoint's (`-`
  for an older snapshot that carries no check fields, or a
  malformed one), while a file source shows `-` for budget
  and interval, since a history file carries no endpoint
  config.
  The Latency p95 alert column is the same `ALERT 812.3 > 400 ms`
  figure the dashboard shows, right after the percentiles — from
  the same helper the dashboard reads, so the two pages can never
  disagree. `ALERT 812.3 > 400 ms` when the windowed p95 over the
  last 24 hours crosses the endpoint's
  `latency_p95_threshold_ms`, `p95 210.0 / 400 ms` when it is
  inside it, `400 ms (no data)` when it has a threshold but no
  recorded latencies in the window, `-` when it has no threshold.
  A snapshot carries no alert records, so unlike the live
  dashboard it does not append the time the breach alert fired.
  A remote source's p95/p99 alert columns render from the
  threshold, alert, sample size and alerted-at time its
  snapshot reports, like a local endpoint's — a firing remote
  alert appends `alerted HH:MM` too (`-` for an older snapshot
  that carries none of the alert fields, or a malformed one; a
  snapshot without the alerted-at field shows the alert bare);
  a file source's endpoints carry no config, so they show `-`.
  The Last error column is the error string of the endpoint's
  most recent failed check that actually ran (`-` when it never
  failed), from the same helper the dashboard reads, so the two
  pages can never disagree; it stays after a later success, so a
  recovered endpoint still shows why it last failed; a remote
  source's cell renders from the error its snapshot reports,
  like a local endpoint's (`-` for an older snapshot that
  carries none, or a malformed one).
  The SLA breach column is the same `BREACH -X.Xpp` figure the
  dashboard shows, right after Last error — from the same helper
  the dashboard reads, so the two pages can never disagree.
  `BREACH -X.Xpp` when the endpoint is below its `sla_target` in
  the page's calendar month, `-` when it has no target, no data
  in the month, or meets the target. A snapshot carries no alert
  records, so unlike the live dashboard it does not append the
  time the breach alert fired for a local source. A remote
  source's SLA breach cell renders from the target, breach,
  shortfall and alerted-at time its snapshot reports, like a
  local endpoint's — `BREACH -9.9pp alerted 12:30` (`-` for an
  older snapshot that carries no SLA fields, or a malformed one,
  and for a snapshot from another month; a snapshot without the
  alerted-at field shows the breach bare).
  The Downtime column is the total outage time in the last 30
  days, right after Uptime 30d — the same window that column
  covers — from the same `endpoint_downtime_text` the API's
  `downtime_30d_seconds` is built on, so the page can never
  disagree with it. `1h 23m`, `-` when the endpoint recorded no
  downtime in the window (never down, or never checked). An
  outage that started before the window only counts the part
  inside it, and an ongoing outage accrues to the page's
  generated time. A remote source's cell renders from the
  downtime its snapshot reports, like a local endpoint's —
  `40m 0s` (`-` for an older snapshot that carries no
  downtime / incident aggregates, or a malformed one); a file
  source shows its recorded downtime, like a local one.
  The Depends on column is the name from `depends_on` (`-` when
  the endpoint has no dependency) and Maintenance is the
  endpoint's declared windows (`Sat 02:00–04:00`, several joined
  with `; `, `-` when it declares none), from the same helpers the
  dashboard reads, so the two pages can never disagree; a remote
  source's two cells render from the dependency and windows its
  snapshot reports, like a local endpoint's (`-` for an older
  snapshot that carries no policy fields, or a malformed one),
  while a file source's endpoints carry no config, so they show
  `-` for both.
  Combine with `--once` to check first, then render.
  `--status-page-source LABEL=PATH` (repeatable) merges another
  healthcheck instance's persisted history into the same page under
  its own labelled section, with the same rules per source.
  `LABEL=URL` does the same for a remote instance, scraping its
  `GET /api/status` over HTTP — no local history file needed for
  the second target. Sources can also live in the config file
  (`status_page_sources`, one entry per source: `label` plus
  `path` or `url`), so they survive without repeating the flag
  every time; a flag with the same label as a config entry
  replaces it, and a new label is added. The dashboard and `GET
  /api/status` list the merged sources, so the page's inputs are
  visible while the monitor runs. The remote section shows the remote instance's
  status and uptime figures (all-time, 24h, 7d) as reported, and
  its Latency p95/p99 alert columns from the alert fields its
  snapshot carries (threshold, alert, sample size — `-` when an
  older snapshot carries none); a
  snapshot carries no per-check records, so there is no latency
  sparkline for a remote source, while its Downtime column and
  recent-incidents list (with the duration histogram) render
  from the downtime / incident aggregates its snapshot
  reports; its
  Method, Headers, HTTP status, Cert expires, Latency budget,
  Check every, Retries, Down since, Fail streak, Alert at,
  Cooldown, Latency p95/p99 alert, Last error, SLA breach,
  Depends on, Maintenance and Downtime columns render from the
  fields its
  snapshot reports (a file source still shows its recorded
  HTTP status and cert expiry, but `-` for Method, Headers,
  Depends on, and
  Maintenance, since a history file carries no endpoint
  config), and an
  unreachable instance (or bad JSON) logs a warning and renders
  empty rather than failing the page.
  An endpoint whose dependency is not up shows SKIPPED, with the
  dependency named — a skip is not downtime.
- Prometheus metrics export: `GET /metrics` on the dashboard server
  emits the same live status in Prometheus text format — a per-endpoint
  up/down gauge, uptime ratios (all-time, 24h, 7d), a latency summary
  with p50/p95/p99 plus sum and count over the configured window
  (24 hours by default — see `latency_p95_window_hours` below), and
  check totals by result — so a Prometheus server can scrape it.
  `GET /metrics?endpoint=NAME` scopes the scrape to one endpoint
  (an unknown name is a 400 with a JSON error, like the `/api/*`
  reports), so a per-service Prometheus job ingests only its own
  series.
- A filterable dashboard: `GET /?endpoint=NAME` on the dashboard
  server renders the same table and recent-incidents section for
  just that endpoint (an unknown name is a 400 with a JSON error,
  like the `/api/*` reports), so a per-service bookmark or an
  incident link shows one service without the rest of the estate;
  the status page sources section still lists what the static
  page merges.
- A liveness endpoint: `GET /healthz` on the dashboard server
  answers 200 with a small JSON payload — `status`, the running
  `version`, `started_at` (epoch seconds, when the monitor
  started), `uptime_seconds`, and the number of `endpoints` it
  watches — while the monitor process is alive, whatever the
  monitored endpoints' state, so a supervisor, a load balancer,
  or a second healthcheck instance can probe the monitor itself
  (who watches the watchman) without parsing the dashboard or
  tripping over an endpoint that happens to be DOWN. `--healthz`
  prints the same payload from the config and the persisted
  history and exits 0 when the status is ok, 1 when it is not,
  so a deploy script or CI can ask for the liveness payload
  without starting the monitor or scraping the dashboard.
- A readiness endpoint: `GET /readyz` on the dashboard server
  answers 200 once the checker loop has completed at least one
  check cycle since the monitor started — every configured
  endpoint has a check recorded — and 503 before that, with the
  endpoints still waiting named. It stays ready only while
  checks keep completing: once no check has completed within
  three times the longest check interval it goes 503 again, so a
  loop that wedges after its first cycle is detected too. The
  payload names the newest check (`last_check_at`), how stale it
  is (`staleness_seconds`), and the window it must fall inside
  (`staleness_threshold_seconds`). Readiness is about the
  monitor, not the monitored endpoints: a DOWN endpoint still
  counts as checked, so a failing service never makes the
  monitor itself look unready. `--readyz` prints the same
  payload from the persisted history and exits 0 when the
  monitor is ready, 1 when it is not, so a deploy script or CI
  can probe readiness without starting the monitor or scraping
  the dashboard. `--endpoint NAME` scopes the probe the way it
  scopes the reports: only that endpoint is judged — its
  pending state, its newest check, and a staleness window of
  three times its own check interval rather than the estate's
  longest — the exit code judges only it, and an unknown name
  is a usage error (exit 2) rather than a payload for nothing
  a typo could pass a gate with. `GET /readyz?endpoint=NAME`
  is the live twin: only that endpoint is judged the same way
  (pending state, newest check, three times its own interval),
  the status code judges only it, and an unknown name is a 400
  with a JSON error, like the `/api/*` reports.
- A one-shot status flag: `--status` prints the same JSON payload
  `GET /api/status` serves — `generated_at` and the per-endpoint
  status, uptime, latency, and incidents — from the persisted
  history (needs `history_file` in the config, or
  `--history-file`), and exits 0 when every endpoint is UP or in
  MAINTENANCE, 1 when any is DOWN, SKIPPED, or UNKNOWN (never
  checked), following the `--check` convention, so a script can
  read the full status, and gate on the exit code, without
  starting the monitor or scraping the dashboard. The payload
  comes from the shared `status_snapshot` the route serves (via
  `status_payload_from_history`, the twin of
  `healthz_payload_from_history`), with the config's status page
  sources and p95 window passed through, so the flag and the
  endpoint can never disagree about the same history. A snapshot
  carries no live alert records, so the alert-fired fields
  (`sla_breach_alerted_at`, `cert_expiry_alerted_at`,
  `latency_p95_alerted_at`, `latency_p99_alerted_at`,
  `last_alerted_at`, `alert_cooldown_remaining_s`) are `null`,
  like the static status page; and the exit code follows the
  snapshot status, so an unconfirmed failure below the flap
  threshold still shows UP and exits 0, exactly as
  `GET /api/status` reports it. `--endpoint NAME` scopes the
  flag the way it scopes the reports: only that endpoint's row
  is printed (the same row the unscoped flag and
  `GET /api/status` serve, from the shared
  `status_payload_from_history`), the exit code judges only
  that endpoint, and an unknown name is a usage error (exit 2)
  rather than an empty payload that would exit 0.
- A `--version` flag: `python3 -m healthcheck.cli --version` prints
  `healthcheck 0.99.0` and exits 0 — no config file is read, no
  monitor starts, and no report runs, so a deploy script can ask the
  installed healthcheck what version it is before it decides whether
  to restart it. It answers before any other flag is acted on, so
  `--version --once` still just prints the version.
- TLS certificate expiry: every HTTPS check reads the peer
  certificate's expiry (one extra short TLS handshake — urllib
  does not expose the socket it used) and records it with the
  check, so the dashboard, `GET /api/status`, and `GET /metrics`
  can warn before the cert lapses. An expiring cert is a warning,
  not downtime: the endpoint stays UP, and the dashboard shows
  whole days left ("89d", "12d (soon)" inside the endpoint's
  warning window, "expired" once it has lapsed). An endpoint can
  set `cert_expiry_warn_days` (default 30) to choose its own
  window; a check that cannot read the peer certificate reports
  no expiry instead of failing. When a certificate enters its
  warning window, one webhook alert goes out with the expiry
  details (see `webhook_url` below — an endpoint's own `webhook`
  wins) — once per certificate, so later checks while the same
  cert is still inside the window do not re-fire, and a renewed
  cert fires again when it enters the window; the alert and when
  it fired show on the dashboard and in `GET /api/status`.
  `--cert-expiry-alert` fires the same alert once from the
  command line and exits, for a cron job or a manual check;
  `--endpoint NAME` scopes it to one endpoint — only that
  endpoint is evaluated, so another endpoint's expiring
  certificate neither pages nor is recorded as alerted — and
  an unknown name is a usage error (exit 2), checked before
  the no-webhook early return so a typo cannot pass silently.
  `--cert-expiry-report` prints every endpoint's certificate
  expiry as plain text — days left, soonest first, with a
  summary line (with `--cert-expiry-out PATH` to write it to a
  file instead) — so an operator can see the whole cert estate
  at a glance without opening the dashboard. `--cert-expiry-format
  csv` / `json` exports the same rows as CSV or JSON instead
  (the CSV adds the expiry epoch and days remaining as numbers;
  the JSON adds the full snapshot rows plus the summary counts),
  so the report can go into a spreadsheet or a script. `GET
  /api/cert-expiry` on the dashboard server serves the same
  figures live as JSON — the same payload the report prints,
  per endpoint plus the summary counts — with `?endpoint=NAME`
  to filter to one endpoint (an unknown name is a 400 with a
  JSON error, like `GET /api/incidents`); the summary then
  counts only the rows served. `--endpoint NAME` scopes the
  one-shot report the same way — the text, CSV, and JSON all
  show only that endpoint, and the summary counts only the
  rows served (an unknown name is a usage error, exit 2).
- A JSON API: `GET /api/status` on the dashboard server returns the
  same data as JSON (status, uptime all-time / 24h / 7d, latency,
  last check, recent incidents and their duration histogram,
  dependency, maintenance windows per endpoint), so scripts and other tools can consume the live status
  without scraping the HTML. `?endpoint=NAME` filters it to one
  endpoint — the same row the unfiltered payload (and
  `--status --endpoint NAME`) carries, from the shared
  `status_snapshot` over just that endpoint, with the status page
  sources still listed — and an unknown name is a 400 with a
  JSON error, like `GET /api/incidents`, never an empty payload
  a typo could pass a gate with. `GET /api/incidents` returns just the
  recent incidents per endpoint (newest first, at most 5, an ongoing
  incident's duration running to now), each endpoint's row also
  carrying its per-incident duration histogram over those same
  incidents — `?endpoint=NAME` filters to one endpoint and
  `?limit=N` caps the incidents per endpoint. `GET
  /api/latency-p95` returns the windowed p95 latency report as
  JSON — the same payload as `--latency-p95-report
  --latency-p95-format json` — so a script can poll the live
  p95 state instead of re-running the export, with
  `?endpoint=NAME` to filter to one endpoint and
  `?window_hours=N` to look back N hours instead of the
  configured default window (a bad window is a 400 with a JSON
  error, like an unknown endpoint). The payload names the window
  it covers (`window_hours`), so a script can tell a 1-hour p95
  from a 24-hour one, and each row carries `checks`, how many
  latency readings its p95 is based on. `GET /api/latency-p99`
  is the p99 twin of
  that endpoint: the same payload as `--latency-p99-report
  --latency-p99-format json`, with the same `?endpoint=NAME` and
  `?window_hours=N` — judged over the same window as the p95, so
  the two endpoints can never disagree about the window. `GET
  /api/downtime` returns the rolling-window downtime figures as
  JSON — the same payload as `--downtime-report`, per endpoint
  plus a total across endpoints — so a script can poll the
  outage load instead of re-running the export, with
  `?endpoint=NAME` to filter to one endpoint (an unknown name is
  a 400 with a JSON error, like `GET /api/incidents`); the total
  then sums only the rows served. `GET /api/cert-expiry` returns
  the certificate-expiry figures as JSON — the same payload as
  `--cert-expiry-report --cert-expiry-format json`, per endpoint
  plus the summary counts (expired, expiring soon, ok, unknown) — so a script can poll
  the cert estate instead of re-running the export, with
  `?endpoint=NAME` to filter to one endpoint (an unknown name is
  a 400 with a JSON error, like `GET /api/incidents`); the
  summary then counts only the rows served.
- SLA reporting: an endpoint can declare an `sla_target` (e.g.
  99.9); `python3 -m healthcheck.cli --config config.json
  --sla-report 2026-11` prints that calendar month's uptime per
  endpoint against its target, with the breach list — endpoints
  that fell short, and by how many percentage points.
  `--sla-format csv` / `json` exports the same month as CSV or
  JSON instead (with `--sla-out PATH` to write it to a file),
  adding per-endpoint incident counts, downtime in the month,
  and latency p50/p95/p99 over the month (with how many latency
  readings they are based on — `latency_checks` in the CSV,
  `latency.checks` in the JSON), so the report can go
  into a spreadsheet or a script. `GET /api/sla` on the
  dashboard server serves the same JSON live (current month,
  or `?month=YYYY-MM` for another month), with
  `?endpoint=NAME` to filter to one endpoint — the breaches
  list then names only the row served — and an unknown name
  is a 400 with a JSON error, like the other `/api/*`
  reports. `--endpoint NAME` scopes `--sla-report` the same
  way: text, CSV, and JSON show only that endpoint, the
  breaches list names only the row served, and an unknown
  name is a usage error (exit 2). While the monitor
  runs, a breach is also alerted: the first time a month's report
  shows an endpoint below its target, one webhook POST goes out
  with the breach details (see `webhook_url` below — an
  endpoint's own `webhook` wins), so the breach is paged while
  the month is still running, not only when someone prints the
  report; the breach and when it was alerted show on the
  dashboard and in `GET /api/status`, and as a
  `healthcheck_sla_breach` gauge (1 when below target this
  month, 0 when meeting it, omitted with no target or no
  counted checks this month) in `GET /metrics`. `--sla-alert [YYYY-MM]`
  fires the same alerts once from the command line and exits,
  for a cron job or a manual check; `--endpoint NAME` scopes
  it to one endpoint — only that endpoint is evaluated, so
  another endpoint's breach neither pages nor is recorded as
  alerted — and an unknown name is a usage error (exit 2),
  checked before the no-webhook early return so a typo cannot
  pass silently.
- Config hot-reload: while the monitor is running, edit
  `config.json` and send SIGHUP (`kill -HUP <pid>`); the new
  endpoints, check interval, per-endpoint check intervals,
  webhook, flap threshold, alert thresholds, and status
  page sources take effect before the next check round, and the
  dashboard follows.
  A bad edit never takes the monitor down — it is logged and the
  running config is kept. Flap state resets on a reload, and a
  changed `history_file` still needs a restart.
- Alert digest: instead of (or in addition to) one webhook per
  state change, an `alert_digest` block batches confirmed changes
  into a periodic summary (default every 15 minutes) — the changes
  in the window, the endpoints currently down, and any endpoints
  that flapped — plus a certificate-expiry section: every
  endpoint's cert expiry, soonest first, with the summary counts
  (expired, expiring soon, ok, unknown), from the same shared
  `cert_expiry_snapshot` the `--cert-expiry-report` prints, so the
  digest can never disagree with it — plus an SLA breach section:
  every endpoint's uptime in the current calendar month against
  its `sla_target`, breached first (worst shortfall first), with
  the summary counts (breached, met, no target, no data), from the
  same shared `sla_snapshot` the `--sla-report` prints, so the
  digest can never disagree with it either — plus a latency-p95
  alert section: every endpoint's windowed p95 over the
  configured window (24 hours by default — see
  `latency_p95_window_hours` below) against its
  `latency_p95_threshold_ms`, alerting first
  (worst overage first), with the summary counts (alerting,
  within threshold, no data, no threshold), from the same shared
  `latency_p95_snapshot` the dashboard's Latency p95 alert column
  reads, so the digest can never disagree with it either —
  POSTed as JSON to a webhook
  URL and/or rendered
  as a plain-text MIME email message and delivered over SMTP
  (STARTTLS by default, implicit TLS on port 465) when an SMTP
  host is configured; with no SMTP host the rendered message is
  logged instead, so an operator can pipe it to sendmail. A
  failed SMTP delivery is logged and never stops the monitor.
  The certificate, SLA, and latency-p95 sections ride along on a
  digest that goes out for another reason — a certificate, a
  breach, or a p95 over its threshold on its own never triggers
  a send, so a quiet window still sends nothing.

## What it is not

- Not a replacement for a real observability platform (no metrics
  pipeline, no distributed tracing). Alerts are log lines plus an
  optional per-change webhook and/or a periodic digest — the digest
  can be POSTed to a webhook and/or emailed over SMTP. There is no
  SMS or PagerDuty.
- History is in-memory while the process runs, unless `history_file`
  is set (see Config) — then check history is loaded on startup and
  saved after every check round, so uptime survives restarts. A
  corrupt or missing history file logs a warning and starts empty.

## Quickstart

```sh
cp config.example.json config.json   # edit the endpoints
python3 -m healthcheck.cli --config config.json
```

Open http://127.0.0.1:8080/ for the dashboard. Check every endpoint
once and exit:

```sh
python3 -m healthcheck.cli --config config.json --once
```

Dry-run mode: validate the config, check every endpoint once (or
just one, with `--check NAME`), print the verdict per endpoint, and
exit 0 when all checked endpoints are up, 1 when any is down — no
history is written, no alert fires, no dashboard starts:

```sh
python3 -m healthcheck.cli --config config.json --check
python3 -m healthcheck.cli --config config.json --check api
```

Probe liveness and readiness from the persisted history, without
starting the monitor (`--healthz` exits 0 when the status is ok,
1 when it is not; `--readyz` exits 0 when ready, 1 when not), or
print the full status payload `GET /api/status` serves
(`--status` exits 0 when every endpoint is UP or in MAINTENANCE,
1 when any is DOWN, SKIPPED, or UNKNOWN):

```sh
python3 -m healthcheck.cli --config config.json --healthz
python3 -m healthcheck.cli --config config.json --readyz
python3 -m healthcheck.cli --config config.json --readyz --endpoint api
python3 -m healthcheck.cli --config config.json --status
python3 -m healthcheck.cli --config config.json --status --endpoint api
```

Generate a static status page from the persisted history (needs
`history_file` in the config, or `--history-file`), hostable anywhere
with no server:

```sh
python3 -m healthcheck.cli --config config.json --status-page status.html
```

Check once, then render the page from the fresh results:

```sh
python3 -m healthcheck.cli --config config.json --once --status-page status.html
```

Print the monthly SLA report from the persisted history (needs
`history_file` in the config, or `--history-file`):

```sh
python3 -m healthcheck.cli --config config.json --sla-report 2026-11
```

With no month given, `--sla-report` uses the current month.

While the monitor is running, edit the config file and send
SIGHUP to reload it without restarting:

```sh
kill -HUP <pid>   # new endpoints, interval, per-endpoint check
                  # intervals, webhook, flap threshold, alert
                  # thresholds, and status page sources apply
                  # before the next check round
```

The reloaded config is validated the same way as at startup: a
missing file, bad JSON, or an invalid endpoint (unknown
dependency, bad `sla_target`, bad regex, ...) is logged as a
warning and the running config is kept — the monitor never stops
on a bad edit. Endpoints added by the reload are checked from the
next round, removed ones stop being checked, and the dashboard
and `GET /api/status` show the new endpoint list. A reload also
picks up changes to `status_page_sources`; a bad source entry in
the reloaded file is warned about and skipped (the rest of the
new config still applies), it does not keep the old config. Two things do
not change on a reload: flap state resets (an endpoint mid-outage
needs the threshold's failures again before it re-alerts), and
`history_file` is not re-read — changing where history is stored
still needs a restart. SIGHUP reload is unavailable on Windows
and when the monitor is not on the main thread; the monitor runs
normally without it.

## Config

```json
{
  "interval_seconds": 30,
  "history": 100,
  "endpoints": [
    {"name": "example", "type": "http", "url": "https://example.com", "timeout": 5,
     "maintenance_windows": [{"days": "sat", "start": "02:00", "end": "04:00"}]},
    {"name": "db", "type": "tcp", "host": "127.0.0.1", "port": 5432, "timeout": 5}
  ]
}
```

- `interval_seconds` — seconds between check rounds (default 30).
  Must be a finite positive number (an integer or a float);
  a bad value — zero, negative, `Infinity`/`NaN`, a string, a
  bool or `null` — is rejected at config load, and a SIGHUP
  reload carrying one keeps the running config.
- `check_interval_s` — seconds between checks of one endpoint
  (optional, either type, e.g. `60`): the endpoint is checked on
  its own cadence instead of the global `interval_seconds`, which
  stays the default for endpoints without one. The scheduler
  checks each endpoint when it is due and sleeps until the next
  one is due, so a fast endpoint is not held back by a slow one.
  Must be a positive number (an integer or a float); a bad value
  is rejected at config load. The `--check-interval NAME=SECONDS`
  flag (repeatable) sets or replaces it for one endpoint, and the
  flag wins over the config file; a flag naming an endpoint that
  is not in the config is rejected. A SIGHUP reload picks up
  `check_interval_s` changes from the edited file (a bad value
  keeps the running config), and re-applies the flags.
- `timeout` — seconds one endpoint's check may take (optional,
  either type, e.g. `2.5`): it bounds that endpoint's HTTP
  request / TCP connect, so a slow endpoint can be given longer
  and a hung one cut off sooner. Endpoints without one keep the
  fixed 5-second default. Must be a finite positive number (an
  integer or a float); a bad value — zero, negative,
  `Infinity`/`NaN`, a string, a bool or `null` — is rejected at
  config load, and a SIGHUP reload carrying one keeps the
  running config.
- `flap_threshold` — consecutive failed checks that confirm an
  outage (default 3). A failure below the threshold is recorded but
  unconfirmed: no alert, no uptime penalty, and the endpoint stays
  UP on the dashboard. A success at any point resets the count; a
  success after a confirmed outage is a recovery. Must be a
  positive integer. The `--flap-threshold` flag overrides it.
  The flap threshold also decides up/down state only — when the
  outage pages is the endpoint's `alert_threshold` (below), which
  defaults to this threshold.
- `alert_threshold` — consecutive failed checks before an
  endpoint's outage pages (optional, either type, e.g. `5`): an
  endpoint with `alert_threshold` 5 and the default flap
  threshold 3 flips DOWN on the third failure but only alerts on
  the fifth — a noisy endpoint can page later than it flips, and
  one that recovers before the fifth never pages at all (and no
  recovery alert follows, since it never paged). A value at or
  below the flap threshold alerts at confirmation, like before.
  Must be a positive integer; a bad value is rejected at config
  load. The `--alert-threshold NAME=N` flag (repeatable) sets or
  replaces it for one endpoint, and the flag wins over the config
  file; a flag naming an endpoint that is not in the config is
  rejected. A SIGHUP reload picks up `alert_threshold` changes
  from the edited file (a bad value keeps the running config),
  and re-applies the flags. The dashboard gains an Alert at
  column and `GET /api/status` gains `alert_threshold` per
  endpoint, next to the Fail streak / `consecutive_failures` they
  are read against.
- `alert_cooldown_s` — seconds between pages for an endpoint's
  ongoing outage (optional, either type, e.g. `300`): an endpoint
  that stays down pages again once that many seconds have passed
  since its last down alert, so a long outage re-pages instead of
  going quiet after the first page — the repeat page carries
  `"repeat": true` in its webhook payload, so the receiver can
  tell it from the first page of the outage. The first page of an
  outage is immediate (the cooldown only spaces repeats of the
  same outage, never a new outage's first page), and a recovery
  clears the cooldown state, so the next outage pages immediately
  and the recovery alert itself is never delayed. An endpoint
  without one never re-pages — it alerts exactly once per outage,
  like before. It can also be set globally in the config
  (`alert_cooldown_s` at the top level) as the default for
  endpoints without their own; a per-endpoint value wins over the
  global. Must be a positive number of seconds; a bad value is
  rejected at config load. The `--alert-cooldown NAME=SECONDS`
  flag (repeatable) sets or replaces it for one endpoint, and the
  flag wins over the config file; a flag naming an endpoint that
  is not in the config is rejected. A SIGHUP reload picks up
  `alert_cooldown_s` changes from the edited file (a bad value
  keeps the running config), and re-applies the flags — the reload
  does reset flap state, so a mid-outage endpoint re-pages once
  it re-confirms, even inside the cooldown, and the cooldown then
  governs repeats after that page. The dashboard gains a Cooldown
  column and `GET /api/status` gains `alert_cooldown_s`,
  `last_alerted_at`, and `alert_cooldown_remaining_s` per
  endpoint, so an operator can see the next page coming without
  waiting for it.
- `retry_on_failure` — retry a failed check once before it counts
  (default true, either type, or globally in the config). When a
  check fails it is immediately retried once, on the same endpoint
  with the same check; only a second consecutive failure counts as
  DOWN for flap, alert, and uptime purposes. A first-attempt
  failure that recovers on the retry is recorded as UP, with
  `retries: 1` on the check — the retry is part of the same check
  round, not a second check, so one history entry is recorded and
  the endpoint's next-due time (its `check_interval_s` cadence)
  is not reset by it. The retry count is visible per endpoint in
  the check history, on the dashboard (Retries column), and in
  `GET /api/status` (`retries` for the most recent check,
  `retries_total` across the recorded history). Set `false`
  globally to disable retries for every endpoint, or per endpoint
  to disable them for just that one (the per-endpoint value wins);
  the `--no-retry-on-failure` flag disables them for the run. A
  non-bool value is rejected at config load, and a SIGHUP reload
  picks up changes. Dry-run mode (`--check`) applies the same
  rule and prints "(retried once)" on the line when a retry
  happened.
- `history` — checks kept per endpoint (default 100). Must be
  a positive integer; a bad value — zero, negative, a float
  (including `Infinity`/`NaN`), a string, a bool or `null` —
  is rejected at config load, and a SIGHUP reload carrying one
  keeps the running config.
- `history_file` — path to a JSON file for persisting check history
  across restarts (optional; default is in-memory only). The
  `--history-file` flag overrides it. The file is written atomically
  after every check round and on shutdown.
- `status_page_sources` — extra sources for the static status page
  (optional), so they survive without repeating
  `--status-page-source` every time: a list of `{"label": ...,
  "path": ...}` entries (another instance's persisted history
  file) and/or `{"label": ..., "url": ...}` entries (a remote
  instance's base URL, scraped over `GET /api/status`). A
  `--status-page-source LABEL=...` flag with the same label as a
  config entry replaces it; a new label is added. A bad entry
  (not an object, no label, both or neither of `path`/`url`, a
  non-http(s) `url`, a duplicate label) is logged as a warning
  and skipped — a bad second source never takes the monitor down.
  The merged list is shown on the dashboard and in `GET
  /api/status`, and a SIGHUP reload picks up changes to it.
- `webhook_url` — URL to POST a JSON alert to when an endpoint changes
  state (optional; default is log lines only). The `--webhook-url`
  flag overrides it. The payload is
  `{"endpoint", "event" ("down" or "recovered"), "ok", "previous_ok",
  "latency_ms", "status_code", "error", "checked_at"}`. The first
  check of an endpoint sets its baseline and sends nothing; a failed
  delivery is logged as a warning and never stops the monitor. With
  flap detection, the alert fires only when the outage is confirmed
  (see `flap_threshold` above), not on a single failed check.
  The same URL also receives certificate-expiry alerts: when an
  endpoint's TLS certificate enters its warning window (its
  `cert_expiry_warn_days`, 30 by default), one POST goes out with
  `{"type": "cert_expiry", "endpoint", "cert_expires_at",
  "days_remaining", "warn_days", "checked_at"}` — the expiry in
  epoch seconds, the whole days left, and the endpoint's warning
  window — to the endpoint's own `webhook` when it has one, else
  the global `webhook_url`. One alert per certificate: later checks
  while the same certificate is still inside the window do not
  re-fire, and a renewed certificate fires again when it enters the
  window; a failed delivery is logged and the alert is still
  recorded as fired, so it is not re-sent. The alert and when it
  fired show on the dashboard and in `GET /api/status`.
  `--cert-expiry-alert` fires the same alerts once from the
  command line and exits, for a cron job or a manual check (with
  no webhook configured anywhere, it prints a note and sends
  nothing); `--endpoint NAME` scopes it to one endpoint, and an
  unknown name is a usage error (exit 2).
  The same URL also receives SLA breach alerts: when a month's SLA
  report shows an endpoint below its `sla_target`, one POST goes
  out per endpoint per month with
  `{"type": "sla_breach", "endpoint", "month", "uptime_pct",
  "checks", "incidents", "downtime_seconds", "target",
  "shortfall_pct", "latency"}` — the first breach in a month fires
  it, and later rounds in the same month do not re-fire, even if the
  shortfall grows (the live shortfall stays visible on the dashboard
  and in `GET /api/status`); a new month starts fresh. A failed
  delivery is logged and the breach is still recorded as alerted,
  like the digest — a failed alert is not re-sent. `--sla-alert
  [YYYY-MM]` fires the same alerts once from the command line and
  exits, for a cron job or a manual check (with no webhook
  configured anywhere, it prints a note and sends nothing).
  The same URL also receives p95 latency breach alerts: when an
  endpoint's windowed p95 over the configured window (24 hours
  by default — see `latency_p95_window_hours` below) crosses
  its `latency_p95_threshold_ms`, one POST goes out with
  `{"type": "latency_p95_breach", "endpoint", "p95_ms",
  "threshold_ms", "window_hours", "checked_at"}` — the p95 that
  crossed, the threshold it crossed, the window, and the
  most recent check time — to the endpoint's own `webhook` when
  it has one, else the global `webhook_url`. One alert per
  crossing: later rounds while the p95 stays above the threshold
  do not re-fire, and a p95 that falls back below the threshold
  re-arms, so the next crossing fires again; a failed delivery
  is logged and the breach is still recorded as alerted, so it
  is not re-sent. The alert and when it fired show on the
  dashboard and in `GET /api/status`. `--latency-p95-alert`
  fires the same alerts once from the command line and exits,
  for a cron job or a manual check: it reads the persisted
  history (needs `history_file` in the config, or
  `--history-file`) and pages for every endpoint whose windowed
  p95 is above its threshold right now — one alert per endpoint
  per run, since a fresh process carries no record of an earlier
  crossing, so a sustained breach pages again on the next run;
  with no webhook configured anywhere it prints a note and
  sends nothing.
  An endpoint can set its own `webhook` URL instead: its
  state-change alerts go to its own channel, and its slice of the
  alert digest is POSTed there too (see `alert_digest` below) —
  endpoints without one fall back to `webhook_url`. A bad
  per-endpoint URL (not an http(s) URL) is rejected at config load.
- `alert_digest` — batch confirmed state changes into a periodic
  digest instead of (or in addition to) one webhook per change
  (optional). The block is
  `{"interval_seconds": 900, "webhook_url": "https://hooks.example/digest",
  "email_to": ["ops@example.com"], "email_from": "monitor@example.com",
  "smtp_host": "mail.example.com", "smtp_port": 587,
  "smtp_user": "monitor", "smtp_password": "s3cret",
  "smtp_starttls": true}`,
  where `interval_seconds` defaults to 900 (15 minutes) and at
  least one of `webhook_url` / `email_to` is required. The SMTP
  keys are optional: `smtp_host` is the mail server, `smtp_port`
  defaults to 587, `smtp_user` / `smtp_password` are only used
  when a login is needed, and `smtp_starttls` defaults to true —
  the connection is upgraded with STARTTLS (port 465 always uses
  implicit TLS instead, no STARTTLS upgrade). Put credentials in
  the environment, not the config file: `HEALTHCHECK_SMTP_HOST`,
  `HEALTHCHECK_SMTP_PORT`, `HEALTHCHECK_SMTP_USER`,
  `HEALTHCHECK_SMTP_PASSWORD`, and `HEALTHCHECK_SMTP_STARTTLS`
  override the config keys when set. With no SMTP host configured
  anywhere, the digest email is only rendered and written to the
  log, so an operator can pick it up there or pipe it to sendmail.
  A failed SMTP delivery is logged as a warning and never stops
  the monitor, and the digest window still advances — a failed
  digest is not re-sent. Every interval the monitor sends one JSON
  payload —
  `{"type": "digest", "window_start", "window_end", "changes",
  "currently_down", "flapping", "summary"}` — with the confirmed
  changes in that window only (a change outside the window belongs
  to another digest), the endpoints currently down, and the
  endpoints that changed state three or more times in the window
  (flapping). When an endpoint has its own `webhook` URL, its
  changes (and its currently-down entry) go in a separate digest
  POSTed to its own webhook instead, and the digest email still
  covers every endpoint. An empty window — no changes and nothing currently
  down — sends nothing, so a quiet monitor stays quiet; a window
  with no changes but something still down still goes out, so an
  ongoing outage is not silent. When `email_to` is set, the same
  digest is rendered as a plain-text MIME message (From/To/Subject
  plus the changes, currently-down, and flapping lists) and
  delivered over SMTP when an SMTP host is configured, or written
  to the log when it is not. A bad digest block (non-object,
  unknown key, non-positive interval, non-http(s) webhook URL,
  empty recipient list, no destination at all, bad SMTP port or
  STARTTLS flag) is rejected at config load, and on a SIGHUP
  reload the running config is kept. The digest window resets on
  a reload, like flap state.
- `sla_target` — an uptime target in percent for the endpoint
  (optional, e.g. `99.9`), used only by the SLA report below.
  Must be a number above 0 and at most 100; a bad value is
  rejected at config load.
- `http` endpoint — `url` required; ok on status 200–399.
  `expect_body` is a substring the response body must contain and
  `expect_body_regex` a regex it must match; when both are set,
  both must hold. A 200 whose body fails the assertion is DOWN,
  with the failed assertion named in the error. The body is only
  read when an assertion is configured, and at most 1 MiB of it.
  A bad regex, a non-string value, or either key on a `tcp`
  endpoint is rejected at config load. A 4xx/5xx status is already
  DOWN, so no assertion runs there.
  `method` is the HTTP method the check sends (optional, e.g.
  `HEAD` or `POST`; GET by default): the check sends no body, so
  only `GET`, `HEAD`, `POST`, `PUT`, `DELETE`, `PATCH`, and
  `OPTIONS` are accepted — a method outside that list, a
  non-string value, or the key on a `tcp` endpoint is rejected at
  config load, and the value is normalized to upper case. A HEAD
  check carries no response body, so `expect_body` /
  `expect_body_regex` cannot be combined with it and are rejected
  together; every other method judges the status (and the body
  assertions, when set) exactly like a GET.
  `headers` is a map of extra request headers to send with the
  check (optional, e.g. `{"Authorization": "Bearer ..."}` for a
  health endpoint behind auth, or `{"X-Api-Key": "..."}` for one
  that wants an API key): the values are sent verbatim, exactly
  as written. A non-object value, a non-string header name or
  value, or the key on a `tcp` endpoint is rejected at config
  load. The values are secrets and are never shown: the dashboard
  and `GET /api/status` list only the header names, so an
  operator can see that a check authenticates without the token
  ever leaving the config file.
  `expect_status` is an exact status code the response must have
  (e.g. `204` for a no-content health endpoint): when it is set
  it replaces the 2xx/3xx rule entirely, so a 200 from an endpoint
  that should answer 204 is DOWN, with the expected and actual
  codes named in the error (`expected HTTP 204, got 200`). An
  expected 4xx/5xx status counts too — a 404 that is supposed to
  be a 404 is UP. Body assertions still apply once the status
  matches. The code is checked against the final response status,
  after redirects are followed. A non-integer value, a code
  outside 100–599, or the key on a `tcp` endpoint is rejected at
  config load. The `--expect-status NAME=STATUS` flag (repeatable)
  sets or replaces it for one endpoint, and the flag wins over the
  config file; a flag naming an endpoint that is not in the config
  is rejected. A SIGHUP reload picks up `expect_status` changes
  from the edited file (a bad value keeps the running config),
  and re-applies the flags — a flag naming an endpoint the
  reloaded file dropped keeps the running config too.
- `max_latency_ms` — the slowest an endpoint may answer, in
  milliseconds (optional, either type, e.g. `500`): a check that
  answers slower is DOWN, with the actual latency and the budget
  named in the error (`latency 812.3 ms exceeds budget 500 ms`),
  and the failure goes through the same flap detection, alert,
  and uptime rules as any other failed check — a single slow
  check is unconfirmed, and the endpoint only flips to DOWN
  after the threshold's consecutive slow checks. The slow
  latency is still recorded, so the dashboard and `GET
  /api/status` show how slow it was next to the budget. Must be
  a positive number (an integer or a float); a bad value is
  rejected at config load. The `--max-latency NAME=MS` flag
  (repeatable) sets or replaces it for one endpoint, and the
  flag wins over the config file; a flag naming an endpoint that
  is not in the config is rejected. A SIGHUP reload picks up
  `max_latency_ms` changes from the edited file (a bad value
  keeps the running config), and re-applies the flags.
  `cafile`, `cert`, and `key` are optional: `cafile` is a PEM bundle
  of certificate authorities to trust for an `https://` endpoint
  (for a private or self-signed CA); `cert` and `key` are a client
  certificate and private key for mutual TLS. Without them, an
  `https://` endpoint is verified against the system CA store, as
  before. A bad cert file makes the check fail, never crash. The
  TLS options are ignored for plain `http://` URLs.
- `latency_p95_threshold_ms` — the p95 latency in milliseconds
  (optional, either type, e.g. `400`) above which the endpoint is
  in a latency-alert state: the windowed p95 over the configured
  window (24 hours by default — see `latency_p95_window_hours`
  below; the same nearest-rank p95 the dashboard's latency
  percentiles column and `GET /api/status` report) is compared
  against the threshold after every check round, and while it
  sits above it the dashboard's Latency p95 alert column shows
  `ALERT 812.3 > 400 ms` and `GET /api/status` reports
  `latency_p95_alert: true` next to `latency_p95_threshold_ms`.
  The alert is advisory only — the endpoint stays UP, like a
  cert-expiry warning or an SLA breach — and one webhook alert
  fires per crossing when a webhook is configured: the first
  round that finds the p95 above the threshold POSTs a
  `latency_p95_breach` payload (endpoint, p95, threshold, the
  window, the most recent check time) to the endpoint's
  own `webhook` URL when it has one, else the global
  `webhook_url`; later rounds while the p95 stays above it do
  not re-fire, and the alert re-arms — and the dashboard and
  `GET /api/status` drop the alert time — as soon as a later
  round's p95 falls back inside the threshold, so the next
  crossing fires again. A failed delivery is logged and never
  stops the monitor, and the breach is still recorded as
  alerted, so a failed alert is not re-sent. An endpoint with
  no threshold never alerts, and a threshold with no recorded
  latencies in the window is not a slowdown either. Must be a
  positive number (an integer or a float); a bad value is
  rejected at config load. The `--latency-p95-threshold NAME=MS`
  flag (repeatable) sets or replaces it for one endpoint, and
  the flag wins over the config file; a flag naming an endpoint
  that is not in the config is rejected. A SIGHUP reload picks
  up `latency_p95_threshold_ms` changes from the edited file (a
  bad value keeps the running config), and re-applies the flags.
- `latency_p99_threshold_ms` — the p99 latency in milliseconds
  (optional, either type, e.g. `1500`) above which the endpoint
  is in a latency-alert state: the windowed p99 over the same
  window the p95 is judged over (24 hours by default — see
  `latency_p95_window_hours` below; the same nearest-rank p99
  the dashboard's latency percentiles column and `GET
  /api/status` report) is compared against the threshold after
  every check round, and while it sits above it the dashboard's
  Latency p99 alert column shows `ALERT 2012.3 > 1500 ms` and
  `GET /api/status` reports `latency_p99_alert: true` next to
  `latency_p99_threshold_ms`. The alert is advisory only — the
  endpoint stays UP, like the p95 alert — and one webhook alert
  fires per crossing when a webhook is configured: the first
  round that finds the p99 above the threshold POSTs a
  `latency_p99_breach` payload (endpoint, p99, threshold, the
  window, the most recent check time) to the endpoint's own
  `webhook` URL when it has one, else the global `webhook_url`;
  later rounds while the p99 stays above it do not re-fire, and
  the alert re-arms — and the dashboard and `GET /api/status`
  drop the alert time — as soon as a later round's p99 falls
  back inside the threshold, so the next crossing fires again.
  A failed delivery is logged and never stops the monitor, and
  the breach is still recorded as alerted, so a failed alert is
  not re-sent. An endpoint with no threshold never alerts, and
  a threshold with no recorded latencies in the window is not a
  slowdown either. The p99 is also carried in the digest's
  latency-p99 section and as a `healthcheck_latency_p99_alert`
  gauge in `GET /metrics`. Must be a positive number (an
  integer or a float); a bad value is rejected at config load.
  The `--latency-p99-threshold NAME=MS` flag (repeatable) sets
  or replaces it for one endpoint, and the flag wins over the
  config file; a flag naming an endpoint that is not in the
  config is rejected. A SIGHUP reload picks up
  `latency_p99_threshold_ms` changes from the edited file (a bad
  value keeps the running config), and re-applies the flags.
- `latency_p95_window_hours` — the lookback window in hours the
  p95 latency alerts are judged over (optional, top level, e.g.
  `1`): the dashboard's Latency p95 alert column, `GET
  /api/status`, the digest's latency-p95 section, the live p95
  breach alerts, and the static status page all read the
  windowed p95 over this many hours instead of the last 24, so a
  short-window view is consistent everywhere, not just in the
  report and the endpoint. The same window also covers the
  dashboard's and the static status page's Latency p50 / p95 /
  p99 column, the `latency_percentiles` field in `GET
  /api/status`, and the `healthcheck_latency_ms` summary in `GET
  /metrics` (whose HELP line names the window it covers), so a
  1-hour percentiles column reads as a 1-hour column everywhere
  instead of disagreeing with the p95 alerts next to it. It is
  also the fallback window for
  `--latency-p95-report` (when `--latency-p95-window-hours` is
  not given) and for `GET /api/latency-p95` (when `?window_hours`
  is not given); an explicit per-call window still wins. Must be
  a positive number (an integer or a float, not a bool, not a
  string); fractions are allowed, e.g. `0.5` for the last half
  hour. A bad value is rejected at config load, and a SIGHUP
  reload picks up changes — the dashboard, `GET /api/status`,
  `GET /metrics`, and `GET /api/latency-p95` (its default)
  follow the new window from the next check round, with no
  restart. The
  `--latency-p95-default-window-hours HOURS` flag sets or
  replaces it for the run, and the flag wins over the config
  file. An endpoint can set its own window instead, with
  `latency_p95_window_hours` on the endpoint (e.g. `1`): that
  endpoint's p95 surfaces — the dashboard's Latency p50 / p95 /
  p99 column and Latency p95 alert column, `GET /api/status`
  (`latency_percentiles`, `latency_p95_alert`, and the new
  `latency_p95_window_hours` field, which names the window the
  endpoint's p95 is measured over), the digest's latency-p95
  section (whose row names the window when it differs from the
  default), the live p95 breach alerts (whose payload names the
  window), the `healthcheck_latency_ms` summary in `GET
  /metrics` (whose HELP line names the default and notes the
  per-endpoint overrides), and the static status page — are all
  judged over that many hours instead of the default, so a slow
  endpoint that only matters over the last hour can watch the
  last hour while the rest of the estate watches the last day.
  The snapshot rows carry each endpoint's window
  (`window_hours`), so the CSV export's `window_hours` column
  and the JSON payload name it per endpoint too, and the text
  report notes it on the row (`(window 1h)`) when it differs
  from the default. The same rules as the top-level window: a
  positive number (fractions allowed), not a bool, not a string;
  a bad value is rejected at config load, and a SIGHUP reload
  picks up changes from the next round, with no restart. The
  `--latency-p95-window NAME=HOURS` flag (repeatable) sets or
  replaces it for one endpoint, and the flag wins over the
  config file; a flag naming an endpoint that is not in the
  config is rejected. An explicit per-call window
  (`--latency-p95-window-hours N` for the report,
  `?window_hours=N` on `GET /api/latency-p95`) still wins over
  a per-endpoint override.
- `cert_expiry_warn_days` — how many days before an `https://`
  endpoint's TLS certificate expires the monitor starts warning
  about it (optional, either type, e.g. `14`): the dashboard's
  Cert expires column shows "(soon)" inside the window, `GET
  /api/status` reports `cert_expiry_warning: true`, and the
  expiry is still only a warning — the endpoint stays UP, since
  the certificate has not lapsed yet. The default is 30 days.
  Must be a positive number (an integer or a float); a bad value
  is rejected at config load, and the key on a `tcp` endpoint is
  rejected too — a TCP check has no certificate to warn about.
- `http` endpoint — `url` required; ok when the response status
  is 2xx or 3xx (or `expect_status`, when set). `url` must be an
  absolute `http://` or `https://` URL with a host — a hostname
  or IP address under the same syntax rules as a tcp endpoint's
  `host`, with an IPv6 literal bracketed (`http://[::1]:8080/`) —
  and, when a port is given, an integer port between 1 and
  65535. A bare host with no scheme, a non-http scheme, no host,
  a bad port, whitespace or control characters, a number, a
  bool or `null` is rejected at config load. The check is
  syntax only, with no DNS lookup or request, so a name that
  merely does not resolve yet still loads and reports DOWN, and
  a SIGHUP reload carrying a bad `url` keeps the running
  config, instead of the endpoint sitting DOWN forever for a
  config typo.
- `tcp` endpoint — `host` and `port` required; ok when the connect
  succeeds. `host` must be a bare hostname or IP address — a
  non-empty string with no whitespace, scheme, path or port
  (`db.internal`, `127.0.0.1`, an unbracketed `::1`); a URL,
  `host:port`, a bracketed IPv6 literal, a malformed IPv4
  address, a number, a bool or `null` is rejected at config
  load. The check is syntax only, with no DNS lookup, so a name
  that merely does not resolve yet still loads and reports
  DOWN. `port` must be an integer between 1 and 65535; a bad
  value — zero, negative, above 65535, a float (including
  `Infinity`/`NaN`), a string, a bool or `null` — is rejected at
  config load, and a SIGHUP reload carrying a bad `host` or
  `port` keeps the running config, instead of the endpoint
  sitting DOWN forever for a config typo.
- `depends_on` — the name of another endpoint in the same config
  (optional, either type). When the dependency is DOWN, SKIPPED, or
  has never been checked, the dependent is not checked at all: it is
  recorded as SKIPPED, shown as SKIPPED on the dashboard, excluded
  from uptime math, and fires no alert — a dependent cannot be "down"
  when its dependency is what failed. When the dependency recovers,
  the dependent is checked again on the next round. Skips propagate
  down a chain (A down → B skipped → C skipped). A `depends_on`
  naming an unknown endpoint, or any dependency cycle (including a
  self-dependency), is rejected at config load with a clear error —
  the monitor refuses to start rather than check a broken chain.
  When the dependency is inside a maintenance window, the dependent
  is skipped the same way, with the reason naming MAINTENANCE.
- `maintenance_windows` — a list of recurring weekly windows during
  which the endpoint is not checked (optional, either type). Each
  window is `{"start": "HH:MM", "end": "HH:MM"}` in the monitor's
  local time, with an optional `days` selector: a day abbreviation
  (`"sat"`), a list of them (`["mon", "wed"]`), `"weekdays"`, or
  `"weekend"`; no `days` means every day. A window whose end is
  earlier than its start runs overnight (e.g. `22:00`–`02:00` runs
  from 22:00 on its day to 02:00 the next morning). During a window
  the check is paused entirely: the round is recorded as
  maintenance, no alert fires, flap state is untouched, and uptime
  is unaffected — a paused check is neither up nor down. Bad windows
  (bad time format, unknown day, zero-length range, unknown key)
  are rejected at config load.

## Dashboard

`GET /` renders a table with one row per endpoint: name, current status
(UP / DOWN / SKIPPED / MAINTENANCE / UNKNOWN), how long the current
outage has lasted (the Down since column — a duration like "12m 34s"
when DOWN, `-` otherwise, counted from the first failed check in the
current run of failures, unconfirmed ones included), how many failed
checks in a row the endpoint has right now (the Fail streak column —
`0` when it is up or was never checked, so a still-UP endpoint with
1 or 2 shows how close it is to the flap threshold confirming it
down; it is the same run Down since starts from, so the two can
never disagree), and how many failures in a row it takes before the
endpoint pages (the Alert at column — the endpoint's own
`alert_threshold`, or the flap threshold, 3 by default, when it
sets none — so the streak next to it says how close the endpoint is
to paging: the endpoint flips DOWN at the flap threshold, but the
alert only fires once the streak reaches Alert at), the seconds
between pages while the endpoint's outage continues (the Cooldown
column — the endpoint's `alert_cooldown_s`, `-` when it never
re-pages and alerts exactly once per outage — with the time until
the next page appended while it is DOWN and a re-page is pending,
e.g. "300 s (re-alert in 4m 12s)", or "300 s (re-alert due)" once
the cooldown has elapsed; a recovery clears the record, so a
recovered endpoint shows just the configured cooldown), the HTTP method
the endpoint is checked with (`HEAD`, `POST`, `-` when it uses the
default GET — TCP endpoints show `-` too), the names of the extra
request headers the check sends (`Authorization`, `X-Api-Key`, `-`
when it sends none — the values are never shown, since a value is
often a secret), the HTTP status
(`expected 204, got 200` when the endpoint asserts on a code, the
bare actual code when it does not, `-` when no status was ever
returned — TCP endpoints, never-checked, skipped, maintenance),
when the endpoint's TLS certificate expires (whole days left —
"89d", "12d (soon)" inside the endpoint's `cert_expiry_warn_days`
window, "expired" once it has lapsed, `-` when no certificate was
ever seen — plain http / tcp, never-checked, or a check that could
not read the peer certificate — with the time the cert-expiry alert
fired appended when one went out for the current certificate,
e.g. "5d (soon) alerted 06:12"),
the endpoint it depends on (or `-`), its maintenance windows (or `-`), uptime % over the
recorded history, uptime %
over the last 24 hours, the last 7 days, and the last 30 days (a `-` when no checks fall
in that window — no data is not downtime), total downtime in the
last 30 days (the Downtime 30d column — `1h 23m`, `-` when the
endpoint recorded no downtime in the window), most recent
latency, the endpoint's latency budget (`max_latency_ms`, or `-`
when it has none), the endpoint's own check interval
(`check_interval_s`, or `-` when it uses the global interval),
a latency p50 / p95 / p99 column (nearest-rank percentiles
over the configured window — 24 hours by default, see
`latency_p95_window_hours` below — ending in the sample size,
`12.0 / 45.0 / 90.0 ms (3 checks)`, `-` when no checks ran in
that window), a Latency p95 alert column
(`ALERT 812.3 > 400 ms (3 checks)` when that p95 crosses the
endpoint's `latency_p95_threshold_ms`, with the time its breach
alert fired appended before the count when one went out,
`p95 210.0 / 400 ms (3 checks)` when it is inside it, `-` when
the endpoint has no threshold — advisory
only, the endpoint stays UP), a sparkline
of the last 20 recorded latencies, a Retries column (retries spent
on the most recent recorded check — `1` when a first-attempt
failure recovered on the retry, `0` when the first attempt decided
it, `-` when never checked), the error string of the endpoint's
most recent failed check (the Last error column, `-` when it never
failed — it stays after a later success, so a recovered endpoint
still shows why it last failed), an SLA breach column (`BREACH
-X.Xpp` when the endpoint is below its `sla_target` in the current
calendar month, with the time its breach alert fired when one went
out, `-` otherwise — no target, no data, or meeting the target),
and last check
time. Skipped checks are recorded in history with the dependency that
caused the skip, but they never count in uptime and never appear in
the sparkline or the percentiles; maintenance rounds are excluded the same way. A failure below the flap threshold likewise never
counts in uptime, and the endpoint still shows UP — it only flips to
DOWN once the threshold of consecutive failures is reached. Below the
table, a "Recent incidents" section lists each endpoint's recent
outages, newest first, at most 5 per endpoint — the same incidents
`GET /api/status` reports, from the same shared helper, so the
dashboard, the API, and the static status page can never disagree.
An ongoing incident shows "ongoing" instead of an end time, with its
duration running to now; an endpoint with no incidents gets no
subsection, and with no incidents recorded anywhere the section is
omitted entirely. Each endpoint's subsection also shows its
duration histogram — the same 7 log-spaced buckets the
`--incidents` text report prints (`< 1m`, `1m – 5m`, `5m – 15m`,
`15m – 1h`, `1h – 6h`, `6h – 24h`, `> 24h`), from
`History.incident_duration_histogram()` with the same limit of 5,
so the histogram can never disagree with the incidents listed
above it. Any other
path returns 404.

`GET /api/status` returns the same data as JSON, for scripts and
other tools: `{"generated_at": <epoch>, "endpoints": [...]}` with one
object per endpoint — `name`, `status` (UP / DOWN / SKIPPED /
MAINTENANCE / UNKNOWN, same rules as the dashboard), `depends_on`
(name or `null`), `maintenance_windows` (list of `start` / `end` /
`days`; a row re-served from a scraped snapshot keeps the
dependency, windows, retries total and effective retry setting
it was scraped with where the caller names none of its own),
`expect_status` (the exact status the endpoint must return, or `null` when it accepts any 2xx/3xx), `type` (how the
endpoint is checked — `http` or `tcp`, defaulting to `http` when
unset, exactly as the checker dispatches it; `null` for a type the
checker would reject as unknown; a row re-served from a scraped
snapshot keeps the kind it was scraped with where the caller
names none of its own, a reported `null` included), `method` (the HTTP
method the endpoint is checked with, or `null` when it uses the
default GET — `null` for `tcp` endpoints too), `headers` (the names of the extra
request headers the endpoint sends with its checks, sorted, or `null` when it
sends none — the values are never exposed, since a header value is often a
secret like an Authorization token; a row re-served from a
scraped snapshot keeps the method, header names and expected
status it was scraped with where the caller names none of its
own), `status_code` (the
most recent actual HTTP status, or `null` when none was ever
returned), `cert_expires_at` (the epoch second the endpoint's TLS
certificate expires, or `null` when no certificate was ever seen),
`cert_expiry_days` (whole days until that expiry, negative when
expired, `null` when unknown), `cert_expiry_warn_days` (the
endpoint's warning window in days, 30 by default), and
`cert_expiry_warning` (whether the certificate expires inside that
window — advisory only, it never changes the endpoint's status),
`cert_expiry_alerted_at` (the epoch second the cert-expiry alert
fired for the endpoint's current certificate, or `null` when it has
not fired — a record for a different, renewed certificate does not
count),
`uptime_pct`, `uptime_24h_pct`, `uptime_7d_pct` (`null` when
no checks fall in that window), `latency_ms` (most recent, or `null`),
`max_latency_ms` (the latency budget in ms the endpoint must answer
within, or `null` when it has none),
`check_interval_s` (the endpoint's own check interval in seconds,
or `null` when it uses the global `interval_seconds`),
`retries` (retries spent on the most recent recorded check — `0`
when the first attempt decided it, `1` when a first-attempt failure
recovered on the retry — or `null` when never checked) and
`retries_total` (retries spent across the recorded history;
`null` for a row re-served from a snapshot that does not report
a total readably — unknown, never an invented `0`),
`latency_percentiles` (`{"p50", "p95", "p99"}` in ms over the
configured window — 24 hours by default, see
`latency_p95_window_hours` below — or `null` when no checks ran
in that window), `latency_percentiles_checks` (how many latency
readings those percentiles are based on, over the same window —
`0` when none ran — so a script, or a remote status-page source
scraping this payload, can weight the figures by sample size),
`latency_p95_threshold_ms` (the p95 threshold in ms the
endpoint's windowed p95 must stay within, or `null` when it has
none) and `latency_p95_alert` (`true` when that p95 exceeds the
threshold — advisory only, the endpoint stays UP — `false` when
it has no threshold, no recorded latencies, or the p95 is inside
the threshold), `latency_p95_checks` (how many latency readings
that p95 is based on, over the same window — `0` when none ran,
threshold or not — so a script can weight the alert boolean by
sample size) and `latency_p95_alerted_at` (the epoch second the
p95 breach alert fired for the current crossing, or `null` when
it has not fired or the p95 has since fallen back below its
threshold), `latency_p99_threshold_ms` (the p99 twin of the p95
threshold, over the same window, or `null` when it has none),
`latency_p99_alert` (the p99 twin of `latency_p95_alert`),
`latency_p99_checks` (the p99 twin of `latency_p95_checks`) and
`latency_p99_alerted_at` (the p99 twin of
`latency_p95_alerted_at`),
`last_error` (the error string of the most recent failed check
that actually ran, or `null` when the endpoint never failed —
skipped and maintenance rounds do not count, and it stays after
a later success), `sla_target` (the endpoint's configured SLA
target, or `null`), `sla_breach` (whether the endpoint is below
its target in the current calendar month — `false` when it meets
it or has no target), `sla_shortfall_pct` (how far short it fell,
or `null` when it did not breach), `sla_breach_alerted_at` (the
epoch second its breach alert fired this month, or `null` when
it has not fired — the same computation as `--sla-report`, so the
live status and the report can never disagree; a row re-served
from a scraped snapshot keeps the target, breach, shortfall and
alerted time it was scraped with), `down_since` (the
epoch second the current outage started — the first failed check
in the current run of failures, unconfirmed ones included — or
`null` when the endpoint is not currently down), `consecutive_failures`
(how many failed checks in a row the endpoint has right now — `0`
when it is up or was never checked — the same run `down_since`
starts, so the count and the outage clock can never disagree;
read it against the endpoint's `alert_threshold` to see how close
a still-UP endpoint is to paging — the endpoint flips DOWN at the
flap threshold, 3 by default, but the alert only fires once the
streak reaches `alert_threshold`, which is the endpoint's own
value when set and the flap threshold otherwise), `alert_threshold`
(the consecutive failures before the endpoint's outage pages — its
own `alert_threshold` when set, else the flap threshold in effect),
`alert_cooldown_s` (the seconds between pages for the endpoint's
ongoing outage — its own `alert_cooldown_s`, the config's global
one, or `null` when it never re-pages), `last_alerted_at` (the
epoch second the endpoint's current outage last paged, or `null`
when it never paged or has recovered since), `alert_cooldown_remaining_s`
(how many seconds until it pages again while it stays DOWN — `0`
when the cooldown has already elapsed, `null` when it is not down,
has no cooldown, or never paged; a row re-served from a scraped
snapshot keeps the outage start, streak, threshold, cooldown and
paged time it was scraped with, the remaining cooldown re-derived
from them),
`recent_incidents`
(the endpoint's recent outages, newest first, at most 5 — each
`{"start", "end", "checks", "ongoing", "duration_s"}`, grouped the
same way as the static status page's incident list, so the API and
the page can never disagree; an ongoing incident has `end` `null`
and its duration runs to the snapshot time; a row re-served from
a scraped snapshot keeps the incidents — and the
`downtime_24h_seconds` / `downtime_7d_seconds` /
`downtime_30d_seconds` windows beside them — it was scraped
with, durations as reported at scrape time), `duration_histogram`
(those same incidents bucketed by duration into the 7 log-spaced
buckets the `--incidents` text report prints — each `{"label",
"min_s", "max_s", "count"}`, all 7 buckets present even at 0, so
an endpoint with no incidents gets all zeroes and the histogram
can never disagree with the incidents listed above it), and
`last_checked_at` (epoch seconds, or `null` when never checked) —
plus a `status_page_sources` list (`{"label", "path"|"url"}` per
merged source), so a consumer can see what the static status page
would merge in. The dashboard shows the same list in a "Status
page sources" section below the endpoint table.

`GET /metrics` returns the same data in Prometheus text format, for
scraping: `healthcheck_up` (gauge, 1 when the endpoint is currently
UP, 0 when DOWN — omitted for a never-checked, SKIPPED, or
maintenance endpoint), `healthcheck_maintenance` (gauge, 1 when
the endpoint's latest recorded round was a maintenance window —
the same flag `GET /api/status` reads as status MAINTENANCE — 0
when the latest round was up, down, skipped, or unconfirmed, so
a scrape can tell a deliberately paused endpoint, whose `healthcheck_up`
series is omitted, from a skipped one or from no data, and a
rule can suppress or annotate alerts during the window; omitted
when never checked — no data is not maintenance),
`healthcheck_skipped` (gauge, 1 when the endpoint's latest
recorded round was skipped because its `depends_on` dependency
was not UP — the same flag `GET /api/status` reads as status
SKIPPED — 0 when the latest round was up, down, maintenance, or
unconfirmed, so a scrape can tell an endpoint blocked on a
dependency, whose `healthcheck_up` series is omitted, from a
paused one or from no data, and a rule can alert on the dependency instead of paging
for every dependent behind it; omitted when never checked — no
data is not skipped),
`healthcheck_unconfirmed` (gauge, 1 when the endpoint's latest
recorded round was a failed check below the flap threshold —
the check ran and failed, but the endpoint is not confirmed
down yet, the same flag `GET /api/status` still reads as status
UP — 0 when the latest round was up, confirmed down, skipped,
or maintenance, so a scrape can tell an endpoint accumulating
unconfirmed failures, whose `healthcheck_up` series still
reads 1 exactly as for a genuinely healthy endpoint, from one
that is really up, and a rule can warn before the threshold
confirms it down; omitted when never checked — no data is not
unconfirmed),
`healthcheck_down_seconds` (gauge, seconds
the endpoint has been down — 0 when up, counted from the first
failed check in the current run, unconfirmed ones included;
omitted for a never-checked, SKIPPED, or maintenance endpoint),
`healthcheck_uptime_ratio` (gauge, share of
checks that were up, all-time) plus `healthcheck_uptime_ratio_24h`,
`healthcheck_uptime_ratio_7d`, and `healthcheck_uptime_ratio_30d`
(the 30-day figure is the same one `GET /api/uptime` reports as
`uptime_30d_pct`, so the gauge and the API can never disagree),
`healthcheck_downtime_seconds_24h`, `healthcheck_downtime_seconds_7d`,
and `healthcheck_downtime_seconds_30d` (gauges, total outage time in
seconds inside the last 24 hours / 7 days / 30 days — the same
figures `GET /api/status` reports as `downtime_24h_seconds` /
`downtime_7d_seconds` / `downtime_30d_seconds`, so the gauges and
the API can never disagree; always present, even at 0, so a
Prometheus server can alert when the 30-day downtime passes a
budget; a row re-served from a scraped snapshot carries the
downtime aggregates it was scraped with),
`healthcheck_cert_expiry_days` (gauge, whole days until the
endpoint's TLS certificate expires — negative when expired,
omitted when no expiry was recorded),
`healthcheck_cert_expiry_warning` (gauge, 1 when the certificate
expires within the endpoint's `cert_expiry_warn_days` window —
30 by default, an already-expired certificate counts — 0 when
outside it, from the same `cert_expiring_soon` `GET /api/status`
reads as `cert_expiry_warning`, so the gauge and the API can
never disagree; omitted when no expiry was recorded — no data
is not a warning, and not an all-clear either),
`healthcheck_cert_expiry_warn_days` (gauge, the endpoint's
`cert_expiry_warn_days` window itself — 30 by default — the
threshold the warning gauge is judged against, so a scrape can
see which window is in force and a rule can compare
`healthcheck_cert_expiry_days` against it instead of hardcoding
a copy of the config; omitted when no expiry was recorded, same
as the days and warning gauges beside it),
`healthcheck_cert_expiry_timestamp_seconds` (gauge, epoch
seconds when the endpoint's TLS certificate expires — from the
same `History.cert_expiry()` `GET /api/status` reads as
`cert_expires_at`, so the gauge and the API can never disagree;
a rule can alert on an absolute expiry date as
`healthcheck_cert_expiry_timestamp_seconds - time() < 7 *
86400`, where `healthcheck_cert_expiry_days` alone only gives
whole days remaining at scrape time; omitted when no expiry was
recorded — plain http / tcp, never checked, or a check that
could not read the peer certificate — exactly as the API
reports `null` there, since no data is not an expiry and a 0
would read as expired in 1970),
`healthcheck_latency_ms` (summary
with `quantile="0.5" / "0.95" / "0.99"` in ms over the configured
window (24 hours by default — see `latency_p95_window_hours`
below), plus `_sum` and `_count`), `healthcheck_checks_total` (counter,
split by `result="success"` / `"failure"`), and
`healthcheck_incidents_total` (counter, total recorded incidents
per endpoint — runs of consecutive confirmed-down checks — from
the same grouping the incident lists use, so the counter and the
lists can never disagree; always present, even at 0; a row
re-served from a scraped snapshot answers from the incident
list it was scraped with — exact below the payload's cap of 5,
omitted at the cap, where the total past it is unknown rather
than an invented 5), and
`healthcheck_retries_total` (counter, total retries spent on the
endpoint's recorded checks, from the same
`History.retries_total()` `GET /api/status` reads as
`retries_total`, so the counter and the API can never disagree —
a flapping endpoint's blips, where the first attempt failed and
the retry recovered so the check recorded UP, stay visible to a
scrape and a rule can `rate()` it to warn on rising flakiness
before it confirms down; always present, even at 0, like
`healthcheck_checks_total`, so a never-checked endpoint is 0 and
the series is safe to alert on — a row re-served from a scraped
snapshot carries the total it was scraped with, omitted when the
snapshot does not report one readably, exactly as the API
reports `null` there; the bounded history can truncate
a very long past, so it counts the retries still recorded),
`healthcheck_last_checked_timestamp_seconds` (gauge, epoch
seconds when the endpoint's most recent recorded round ran,
from the same history entry `GET /api/status` reads as
`last_checked_at`, so the gauge and the API can never
disagree — a rule can alert on
`time() - healthcheck_last_checked_timestamp_seconds`
growing past a few check intervals, catching a monitor that
stopped checking while its last reading still shows UP;
present for every recorded round, skipped and maintenance
included, exactly as the API reports `last_checked_at` for
them, and omitted only when never checked, exactly as the
API reports `null` there — no data is not a timestamp, and a
0 would read as checked in 1970),
`healthcheck_retries` (gauge, retries spent on the endpoint's
most recent recorded check — 1 when a first-attempt failure was
retried, whether the retry recovered so the check recorded UP
or failed too so it recorded DOWN, 0 when the first attempt
decided it — from the same history entry `GET /api/status`
reads as `retries`, so the gauge and the API can never
disagree, and a scrape can see whether the latest check only
passed on its retry while `healthcheck_up` still reads 1; it
is the latest check only, not the running sum — that is
`healthcheck_retries_total` above; present for every recorded
round, skipped and maintenance included at 0 since no check
ran and no retry was spent, exactly as the API reports
`retries` for them, and omitted only when never checked,
exactly as the API reports `null` there — no data is not a
clean first attempt),
`healthcheck_retry_on_failure` (gauge, 1 when a failed check
is retried once before it counts, 0 when retries are disabled
for the endpoint — its effective `retry_on_failure`, its own
setting over the config's global one over the default on, with
`--no-retry-on-failure` winning, resolved onto the endpoint at
startup and on reload — a row re-served from a scraped snapshot
falls back to the effective setting it was scraped with — from
the same config value `GET /api/status` reads as
`retry_on_failure`, so the gauge and the API can never
disagree; always present, even with no checks recorded, since
it is config, not a reading, and there
is a default to report — so a scrape can tell a clean
`healthcheck_retries` 0, first attempt passed with retries
armed, from a disabled one where no retry was ever going to
run, instead of hardcoding a copy of each endpoint's config),
`healthcheck_depends_on` (info-style gauge, 1 with a
`depends_on` label naming the endpoint that must be UP for
this one to be checked at all, from the same config value
`GET /api/status` reads as `depends_on` (a row re-served from a
scraped snapshot falls back to the dependency it was scraped
with), so the gauge and the API can never disagree; present
whenever a dependency is configured, even with no checks recorded, since it is
config, not a reading, and omitted when the endpoint
declares none, exactly as the API reports `null` there —
there is no dependency to name, and an empty label would
read as one — so a scrape seeing `healthcheck_skipped` 1
can tell which dependency to blame, and join against that
dependency's own series, instead of hardcoding a copy of
each endpoint's config),
`healthcheck_method` (info-style gauge, 1 with a `method`
label naming the HTTP method the endpoint is checked with —
HEAD, POST, and so on — from the same config value
`GET /api/status` reads as `method`, so the gauge and the
API can never disagree; present whenever a method is
configured, even with no checks recorded, since it is
config, not a reading, and omitted when none is set,
exactly as the API reports `null` there — the endpoint
then uses the default GET, and TCP endpoints have no
method at all, so an invented `method="GET"` label would
claim a setting nobody configured, though an explicitly
configured GET does render, as the API reports it — so a
scrape can tell a HEAD check, where no body is ever read,
from a GET one instead of hardcoding a copy of each
endpoint's config),
`healthcheck_headers` (info-style gauge, 1 per extra request
header the endpoint's checks send, with a `header` label
naming it — one series per header name, sorted — from the
same names `GET /api/status` reads as `headers`, so the
gauge and the API can never disagree; only names are ever
emitted, never values, since a header value is often a
secret like an Authorization token and must not reach a
scrape any more than it reaches the dashboard or the API;
present whenever headers are configured, even with no
checks recorded, since it is config, not a reading, and
omitted when the endpoint sends none, exactly as the API
reports `null` there — there is no header to name, and an
empty label would read as one — so a scrape can tell an
authenticated check from a bare one, and count an
endpoint's headers, instead of hardcoding a copy of each
endpoint's config),
`healthcheck_type` (info-style gauge, 1 with a `type` label
naming how the endpoint is checked — `http` or `tcp` — from
the same value `GET /api/status` reads as `type` (a row
re-served from a scraped snapshot falls back to the kind it
was scraped with), so the gauge
and the API can never disagree; present even with no checks
recorded, since it is config, not a reading, and an endpoint
that sets no type reads as `http`, exactly as the checker
dispatches it; omitted only for a type the checker would
reject as unknown, exactly as the API reports `null` there —
an arbitrary config string is never echoed into a label, and
only the kind is emitted, never the URL, host, or port — so a
scrape can tell a bare TCP connect from an HTTP check, and
group or join series by check kind, instead of hardcoding a
copy of each endpoint's config),
`healthcheck_maintenance_windows` (gauge, how many recurring
maintenance windows the endpoint declares — the length of the
same `maintenance_windows` list `GET /api/status` reports (a
row re-served from a scraped snapshot falls back to the windows
it was scraped with), so the gauge and the API can never
disagree; always present, even with no checks recorded and
even when the count is 0, since it
is config, not a reading, and 0 is the true count exactly as
the API reports `[]` there, and omitted only for a non-list
value, which config load rejects; only the count is ever
emitted, never the days or times, which say when an endpoint
is left unchecked — so a scrape can tell an endpoint with a
weekly window, where a missing check is planned, from one with
none, which `healthcheck_maintenance` alone cannot, instead of
hardcoding a copy of each endpoint's config),
`healthcheck_webhook` (gauge, 1 when the endpoint declares its
own `webhook` URL so its alerts page that channel instead of
the global `webhook_url` — the same routing the alerters use —
0 when it declares none and falls back to the global URL when
one is configured, or to log lines only when none is; always
present, even with no checks recorded and even when the value
is 0, since it is config, not a reading, and 0 is the true
routing exactly as an absent `webhook` key configures it, and
omitted only for a value config load rejects, which is never
reported as paging anywhere; only the presence is ever
emitted, never the URL, host, path, or any token in it, which
often carries a secret — so a scrape can tell where an
endpoint's alerts are routed instead of hardcoding a copy of
each endpoint's config),
`healthcheck_expect_body` (gauge, 1 when the endpoint asserts
on its response body — a non-empty `expect_body` substring or
`expect_body_regex` pattern, either of which makes a 200
serving the wrong body count as DOWN — 0 when it declares
neither and the check judges the status alone, TCP endpoints
included, or only an empty substring/pattern, which every body
satisfies; always present, even with no checks recorded and
even when the value is 0, since it is config, not a reading,
and omitted only for a declaration config load rejects — a
non-string value, a regex that does not compile, either key on
a non-http endpoint, or either key beside a HEAD method —
which is never reported as body-checked; only the presence is
ever emitted, never the substring or the pattern, either of
which can carry a token or other secret — so a scrape can tell
a body-checked endpoint from a status-only one instead of
hardcoding a copy of each endpoint's config),
`healthcheck_down_since_timestamp_seconds` (gauge, epoch
seconds when the endpoint's current outage began — the first
failed check in the current run, unconfirmed failures
included, from the same `History.down_since()` `GET
/api/status` reads as `down_since`, so the gauge and the API
can never disagree; a rule can age the outage as `time() -
healthcheck_down_since_timestamp_seconds` and alert on
outages older than a threshold, where
`healthcheck_down_seconds` alone only gives the age at scrape
time and `healthcheck_consecutive_failures` counts rounds, not
time; present only while an outage is in progress, and omitted
when the endpoint is up, was never checked, or its latest
round was skipped or in maintenance, exactly as the API
reports `null` there — no outage is not a timestamp, and a 0
would read as down since 1970),
and `healthcheck_sla_breach` (gauge, 1 when the endpoint is below
its `sla_target` in the current calendar month, 0 when it meets
it — from the same `sla_report` row `GET /api/status` reads as
`sla_breach`, so the gauge and the API can never disagree;
omitted with no target or no counted checks this month — no data
is not a breach), and `healthcheck_sla_target` (gauge, the
endpoint's `sla_target` itself, as the configured percentage —
99.9, not a 0-1 ratio — the target the breach gauge is judged
against, from the same config value `GET /api/status` reads as
`sla_target`, so the gauge and the API can never disagree;
omitted when the endpoint sets no target, since there is no
default to report, but present whenever one is configured, even
with no counted checks this month, since the target is config,
not a reading — so a rule can compare the month's uptime
against it instead of hardcoding a copy of each endpoint's
config),
`healthcheck_sla_shortfall_pct` (gauge, how far short of its
`sla_target` the endpoint fell in the current calendar month,
in percentage points — 9.9, not a 0-1 ratio — from the same
`sla_report` row `GET /api/status` reads as
`sla_shortfall_pct`, so the gauge and the API can never
disagree, and a rule can alert on the size of a breach, e.g.
`healthcheck_sla_shortfall_pct > 1`, not just its existence;
present only while breaching, and omitted when the endpoint
meets its target, has no target, or has no counted checks
this month, exactly as the API reports `null` there — meeting
the target is not a 0 shortfall reading, and
`healthcheck_sla_breach` (0 vs omitted) already tells met
apart from no data),
`healthcheck_sla_uptime_pct` (gauge, the endpoint's uptime
percentage in the current calendar month to date — 90.0, not
a 0-1 ratio — from the same `sla_report` row the breach,
target, and shortfall gauges read, so the gauge and the SLA
report can never disagree, and a scrape can graph
month-to-date uptime directly against
`healthcheck_sla_target` instead of reconstructing it from
target minus shortfall, which only exists while breaching,
or from the rolling-window `healthcheck_uptime_ratio`
series, which judge a different window than the calendar
month the SLA is judged on; present whenever the month
holds counted checks — breaching, meeting its target, or
with no target at all, since the month's uptime is a
reading either way — and omitted only with no counted
checks this month, since no data is not 0% uptime),
`healthcheck_sla_checks` (gauge, how many counted checks the
current calendar month's uptime percentage is based on, from
the same `sla_report` row the other SLA gauges read, so the
gauge and the SLA report can never disagree, and a scrape can
tell a thin early-month `healthcheck_sla_uptime_pct` reading
from a settled one; always present, target or not — unlike
the uptime percentage, a count of 0 is itself the reading, no
counted checks yet this month, exactly as the report's
`checks` is 0 there — so a rule can require a minimum sample
size before trusting the month's uptime),
`healthcheck_sla_failed_checks` (gauge, how many of the
current calendar month's counted checks failed, from the
same `sla_report` row the other SLA gauges read, so the
gauge and the SLA report can never disagree, and a scrape
can size the month's failures directly — pairing it with
`healthcheck_sla_checks` for the exact split — instead of
back-solving from the rounded `healthcheck_sla_uptime_pct`
and the sample size; always present, target or not — a
count of 0 is itself the reading, no counted check failed
yet this month, exactly as the report's `failed_checks`
is 0 there — so a rule can alert on any failure this
month without first checking whether the series exists),
`healthcheck_sla_incidents` (gauge, how many confirmed
outages overlapped the current calendar month, from the
same `sla_report` row the other SLA gauges read, so the
gauge and the SLA report can never disagree, and a scrape
can tell one long outage from many short ones this month
instead of only seeing their combined failed checks in
`healthcheck_sla_failed_checks` — or the whole recorded
history in `healthcheck_incidents_total`, which does not
reset at the month the SLA is judged on; always present,
target or not — a count of 0 is itself the reading, no
confirmed outage overlapped this month yet, exactly as the
report's `incidents` is 0 there — so a rule can alert on
any incident this month without first checking whether the
series exists; an outage that began last month and
recovered, or is still open, this month counts because it
overlapped the month, consecutive confirmed-down checks
are one incident, and skipped, unconfirmed, and
maintenance rounds neither start nor end one),
`healthcheck_sla_downtime_seconds` (gauge, how much
confirmed outage time fell inside the current calendar
month, in seconds, from the same `sla_report` row the
other SLA gauges read, so the gauge and the SLA report
can never disagree, and a scrape can size this month's
downtime directly instead of only counting its incidents
in `healthcheck_sla_incidents` — or reading the
rolling-window `healthcheck_downtime_seconds_*` series,
which judge different windows than the calendar month
the SLA is judged on; always present, target or not — 0
is itself the reading, no outage time fell inside this
month yet, exactly as the report's `downtime_seconds`
is 0.0 there — so a rule can alert on any downtime this
month without first checking whether the series exists;
an outage that began last month counts only its overlap
with this month, one still open accrues to the month's
end, and skipped, unconfirmed, and maintenance rounds
neither start nor end an outage),
`healthcheck_sla_latency_p50_ms` (gauge, the median
nearest-rank p50 check latency in ms over the checks that
ran in the current calendar month, from the `latency` of
the same `sla_report` row the other SLA gauges read, so
the gauge and the SLA report can never disagree, and a
scrape can graph month-to-date latency on the calendar
month the SLA is judged on instead of only the
rolling-window latency series, which judge different
windows; present whenever a check ran this month, target
or not and whether the checks passed or failed, since a
failed check still ran, and omitted when none ran — no
entries, or only skipped and maintenance rounds, exactly
as the report's `latency` is null there — since no
reading is not a 0ms median; unconfirmed failures ran, so
their latency counts here even though they do not count
toward uptime),
`healthcheck_sla_latency_p95_ms` (gauge, the nearest-rank
p95 check latency in ms over the checks that ran in the
current calendar month, from the `latency` of the same
`sla_report` row the other SLA gauges read, so the gauge
and the SLA report can never disagree, and a scrape can
graph month-to-date tail latency on the calendar month
the SLA is judged on instead of only the median in
`healthcheck_sla_latency_p50_ms` or the rolling-window
latency series, which judge different windows; present
whenever a check ran this month, target or not and
whether the checks passed or failed, since a failed check
still ran, and omitted when none ran — no entries, or
only skipped and maintenance rounds, exactly as the
report's `latency` is null there — since no reading is
not a 0ms p95; unconfirmed failures ran, so their latency
counts here even though they do not count toward uptime),
`healthcheck_sla_latency_p99_ms` (gauge, the nearest-rank
p99 check latency in ms over the checks that ran in the
current calendar month, from the `latency` of the same
`sla_report` row the other SLA gauges read, so the gauge
and the SLA report can never disagree, and a scrape can
graph month-to-date extreme tail latency on the calendar
month the SLA is judged on instead of only the p95 in
`healthcheck_sla_latency_p95_ms` or the rolling-window
latency series, which judge different windows; present
whenever a check ran this month, target or not and
whether the checks passed or failed, since a failed check
still ran, and omitted when none ran — no entries, or
only skipped and maintenance rounds, exactly as the
report's `latency` is null there — since no reading is
not a 0ms p99; unconfirmed failures ran, so their latency
counts here even though they do not count toward uptime),
`healthcheck_sla_latency_checks` (gauge, how many latency
readings the current calendar month's
`healthcheck_sla_latency_p50_ms` / `_p95_ms` / `_p99_ms`
percentiles are based on, from the `checks` of the
`latency` in the same `sla_report` row the other SLA
gauges read, so the gauge and the SLA report can never
disagree, and a scrape can tell a p99 backed by 10,000
checks from one that is just the slowest of three, or
require a minimum sample size before trusting the month's
percentiles; always present, target or not — unlike the
percentiles, a count of 0 is itself the reading, no check
ran this month, exactly as the report's `latency` is null
there; it is not `healthcheck_sla_checks`, which counts
only the checks that count toward uptime, while this
counts every check that ran, so unconfirmed failures are
in this count even though they are not in that one, and
skipped and maintenance rounds are in neither),
and
`healthcheck_max_latency_ms` (gauge, the
endpoint's `max_latency_ms` latency budget itself — the
slowest a single check may answer before it counts as DOWN,
from the same config value `GET /api/status` reads as
`max_latency_ms`, so the gauge and the API can never
disagree; omitted when the endpoint sets no budget, since
there is no default to report, but present whenever one is
configured, even with no recorded latencies, since the
budget is config, not a reading — so a rule can compare a
latency series against it instead of hardcoding a copy of
each endpoint's config; it is a per-check budget, unlike the
windowed p95/p99 threshold gauges), and
`healthcheck_alert_cooldown_seconds` (gauge, the endpoint's
`alert_cooldown_s` re-page cooldown itself — the seconds
between pages while an outage stays DOWN, from the same
config value `GET /api/status` reads as `alert_cooldown_s`,
so the gauge and the API can never disagree; omitted when no
cooldown is configured, since there is no default to report
and no cooldown means one page per outage, but present
whenever one is configured, even with no checks recorded,
since the cooldown is config, not a reading — so a scrape
can see the re-page cadence in force instead of hardcoding a
copy of each endpoint's config; it names the configured
spacing only, not the countdown to the next page, which is
`alert_cooldown_remaining_s` in the API), and
`healthcheck_check_interval_seconds` (gauge, the endpoint's
own `check_interval_s` itself — the seconds between checks
of that endpoint when it runs on its own cadence instead of
the global `interval_seconds`, from the same config value
`GET /api/status` reads as `check_interval_s`, so the gauge
and the API can never disagree; omitted when the endpoint
sets no interval of its own, since it then uses the global
interval, which `/metrics` is not given, exactly as the API
reports `null` there, but present whenever one is
configured, even with no checks recorded, since the
interval is config, not a reading — so a scrape can see
which endpoints run off-cadence and how often instead of
hardcoding a copy of each endpoint's config; it names the
configured spacing only, not when the next check is due),
and `healthcheck_expect_status` (gauge, the endpoint's
`expect_status` itself — the exact HTTP status code a check
must return before it counts as UP, from the same config
value `GET /api/status` reads as `expect_status`, so the
gauge and the API can never disagree; omitted when the
endpoint sets no expected status, since it then accepts any
2xx/3xx and there is no single code to report, exactly as
the API reports `null` there — and for TCP endpoints, which
have no HTTP status at all — but present whenever one is
configured, even with no checks recorded, since the expected
code is config, not a reading — so a scrape can see which
endpoints assert on an exact code, e.g. 204, instead of
hardcoding a copy of each endpoint's config; it names the
expected code only, not the code the last check actually
returned),
and `healthcheck_status_code` (gauge, the actual HTTP
status code the most recent check returned, from the same
history entry `GET /api/status` reads as `status_code`, so
the gauge and the API can never disagree — and a rule can
compare it against `healthcheck_expect_status` in
Prometheus alone; unlike the expected code it is a reading,
not config, so it is omitted when the latest entry carries
no code — never checked, a TCP endpoint, a check that never
got a response, or a skipped / maintenance round, which
never ran — exactly as the API reports `null` there, since
no data is not a status, while a failed check that did get
a response, e.g. 500 or a code that mismatched
`expect_status`, still reports that code),
and `healthcheck_consecutive_failures` (gauge, how many failed
checks in a row the endpoint has right now — the same run
`down_since` starts from, so the gauge and the outage clock can
never disagree; always present, even at 0, so a Prometheus
server can alert when it reaches the endpoint's `alert_threshold`
— the flap threshold, 3 by default, when the endpoint sets none),
and `healthcheck_alert_threshold` (gauge, that threshold itself —
the endpoint's own `alert_threshold` when set, else the flap
threshold in effect, 3 by default, from the same fallback
`GET /api/status` reads as `alert_threshold`, so the gauge and
the API can never disagree; always present, like the
consecutive-failures gauge beside it, since the threshold is
config, not a reading — a never-checked endpoint still carries
it — so a rule can compare
`healthcheck_consecutive_failures >= healthcheck_alert_threshold`
instead of hardcoding a copy of each endpoint's config),
and `healthcheck_latency_p95_threshold_ms` (gauge, the endpoint's
`latency_p95_threshold_ms` itself — the threshold the
`healthcheck_latency_p95_alert` gauge is judged against, from
the same config value `GET /api/status` reads as
`latency_p95_threshold_ms`, so the gauge and the API can never
disagree; omitted when the endpoint sets no threshold, since
there is no default to report, but present whenever one is
configured, even with no recorded latencies in the window,
since the threshold is config, not a reading — so a rule can
compare `healthcheck_latency_ms{quantile="0.95"}` against it
instead of hardcoding a copy of each endpoint's config),
and `healthcheck_latency_p95_checks` (gauge, how many latency
readings the endpoint's windowed p95 is based on, from the
`checks` of the same `endpoint_latency_p95_alert` state the
alert gauge reads, over the same window — the endpoint's own
`latency_p95_window_hours` when it sets one, else the
configured default — so the gauge, the alert, and the
latency-p95 snapshot row (`GET /api/latency-p95`, the JSON/CSV
report, and the digest) can never disagree, and a scrape can
tell a p95 backed by 10,000 checks from one that is just the
slowest of three, or require a minimum sample size before
trusting the p95 alert; always present, threshold or not —
unlike the p95 and its alert, a count of 0 is itself the
reading, no check ran in the window, exactly as the snapshot's
`p95_ms` is null there, where `healthcheck_latency_ms_count`
is simply absent; skipped and maintenance rounds ran no check
and are excluded, a failed check ran so it counts),
and `healthcheck_latency_p99_threshold_ms` (gauge, the endpoint's
`latency_p99_threshold_ms` itself — the threshold the
`healthcheck_latency_p99_alert` gauge is judged against, from
the same config value `GET /api/status` reads as
`latency_p99_threshold_ms`, so the gauge and the API can never
disagree; omitted when the endpoint sets no threshold, since
there is no default to report, but present whenever one is
configured, even with no recorded latencies in the window,
since the threshold is config, not a reading — so a rule can
compare `healthcheck_latency_ms{quantile="0.99"}` against it
instead of hardcoding a copy of each endpoint's config),
and `healthcheck_latency_p99_checks` (gauge, how many latency
readings the endpoint's windowed p99 is based on, from the
`checks` of the same `endpoint_latency_p99_alert` state the
alert gauge reads, over the same window — the endpoint's own
`latency_p95_window_hours` when it sets one, else the
configured default, since the p99 is judged over the p95
window — so the gauge, the alert, and the latency-p99
snapshot row (`GET /api/latency-p99`, the JSON/CSV report,
and the digest) can never disagree, and a scrape can tell a
p99 backed by 10,000 checks from one that is just the
slowest of three, or require a minimum sample size before
trusting the p99 alert — the tail needs it most, since at
small counts the p99 is simply the slowest reading; always
present, threshold or not — unlike the p99 and its alert, a
count of 0 is itself the reading, no check ran in the
window, exactly as the snapshot's `p99_ms` is null there,
where `healthcheck_latency_ms_count` is simply absent;
skipped and maintenance rounds ran no check and are
excluded, a failed check ran so it counts),
and `healthcheck_latency_p95_window_hours` (gauge, the window
in hours the latency summary and both latency alert gauges are
judged over — the endpoint's own `latency_p95_window_hours`
when it sets one, else the configured default, 24 by default,
resolved through the same helper `GET /api/status` reads as
`latency_p95_window_hours`, so the gauge and the API can never
disagree; always present, since the window is config, not a
reading — a never-checked endpoint still carries it — so a
scrape can see which window is in force instead of assuming
the default). The same
exclusion rules apply as everywhere else: skipped and maintenance
checks never ran, so they are omitted from the up gauge and the
totals and carry no latency; a failure below the flap threshold
still shows UP and counts as a failure in the totals, since the
check did fail. An endpoint with no counted data in a window has
no series for that window — no data is not downtime.
`?endpoint=NAME` scopes the scrape to that endpoint alone — every
series served is one the unscoped scrape carries for it, and no
other endpoint's series leak in; an unknown name is a 400 with a
JSON error, and a blank `?endpoint=` is treated as absent.

## SLA report

`--sla-report [YYYY-MM]` prints one line per endpoint for a
calendar month (local time): the month's uptime % and how many
checks it is based on, against the endpoint's `sla_target`, and a
breach summary at the end. An endpoint with no target reports
"no target"; a month with no counted checks reports "no data" —
no data is not a breach. The same exclusion rules as uptime
everywhere else apply: skipped checks, unconfirmed failures below
the flap threshold, and maintenance rounds count neither for nor
against the month. With no month given, the current month is used.

```sh
python3 -m healthcheck.cli --config config.json --sla-report 2026-11
```

```
SLA report 2026-11
  example: 99.8% (412 checks) — BREACH target 99.9% (short 0.1pp)
  localhost-ssh: 100.0% (412 checks) — no target
1 breach: example
```

Export the same month as CSV or JSON instead, for a spreadsheet
or a script — the export adds per-endpoint incident counts,
downtime inside the month, and latency p50/p95/p99 over the
month (an incident is a run of consecutive confirmed-down
checks, like the status page's incident list, and its downtime
runs from the first down check to the first passing check after
it, clipped to the month; an incident still open at the month's
end accrues downtime to the month end):

```sh
python3 -m healthcheck.cli --config config.json --sla-report 2026-11 --sla-format csv
python3 -m healthcheck.cli --config config.json --sla-report 2026-11 --sla-format json --sla-out sla-2026-11.json
```

The CSV has one row per endpoint (`month, endpoint,
uptime_pct, checks, failed_checks, incidents, downtime_seconds,
latency_p50_ms, latency_p95_ms, latency_p99_ms, latency_checks,
sla_target, met, shortfall_pct` — `latency_checks` is how many
latency readings the percentiles are based on, 0 when no check
ran in the month); the JSON is `{"month", "endpoints": [...],
"breaches": [...]}` with the same fields per endpoint.

The same JSON is also served live while the monitor runs:
`GET /api/sla` on the dashboard server returns the current
month's report, and `GET /api/sla?month=2026-11` a past month
(a bad month is a 400 with a JSON error).
`GET /api/sla?month=2026-11&endpoint=api` filters to one
endpoint — only that row is served and the breaches list names
only it — and an unknown name is a 400 with a JSON error, like
the other `/api/*` reports. It is built from the
same computation as the export, so the two can never disagree.

A breach is also alerted, not just reported: while the monitor
runs, each check round re-evaluates the current month, and the
first time an endpoint falls below its target one webhook POST
goes out with the breach details (see `webhook_url` above — an
endpoint's own `webhook` wins, and with no webhook configured
nothing is sent). The breach and when it was alerted show on the
dashboard and in `GET /api/status`, and `--sla-alert [YYYY-MM]`
fires the same alerts once from the command line and exits, for
a cron job or a manual check.

## Incident export

`--incidents` exports the recorded incident history from the
persisted history (needs `history_file` in the config, or
`--history-file`) — every recorded outage per endpoint, newest
first, with per-endpoint incident counts and total downtime,
and totals across endpoints. An ongoing incident has `end`
`null` and its duration running to the export time. The export
is built from the same `History.recent_incidents()` the
dashboard, `GET /api/status`, `GET /api/incidents`, and the
static status page use, so it can never disagree with them.

```sh
python3 -m healthcheck.cli --config config.json --incidents
```

```
Incident report (generated 2026-11-24 09:01:11)
  api: 2 incidents (1 ongoing), 334661.1s total downtime
    2026-11-20 12:05:00 – ongoing (334571.1s, 1 check)
    2026-11-20 12:01:00 – 2026-11-20 12:02:30 (90.0s, 1 check)
2 incidents total (1 ongoing), 334661.1s total downtime
```

`--incidents-format csv` / `json` exports the same incidents
instead (with `--incidents-out PATH` to write it to a file).
`--endpoint NAME` exports only that endpoint's incidents and
`--limit N` caps the incidents per endpoint, newest first —
the same filters `GET /api/incidents` takes as `?endpoint=` and
`?limit=`, and an unknown endpoint or a non-positive limit is
an error (exit 2), not an empty report, so a typo does not
silently export nothing. The totals always sum the rows
actually exported, so a filtered export's totals are
consistent with its own rows.
The CSV has one row per incident (`endpoint, start, end,
ongoing, duration_s, checks`, with `end` empty for an ongoing
incident); the JSON is `{"generated_at", "endpoints": [...],
"totals": {...}}` with the full incident list and the
per-endpoint counts (`total_incidents`, `ongoing_incidents`,
`total_downtime_seconds`) plus the totals across endpoints. The
text report also prints a per-endpoint duration histogram after
each endpoint's incidents — log-spaced buckets over the same
incidents (`< 1m`, `1m – 5m`, `5m – 15m`, `15m – 1h`, `1h – 6h`,
`6h – 24h`, `> 24h`), so a glance shows whether outages are
mostly blips or mostly long ones; the same histogram is in each
JSON row (`duration_histogram`). An endpoint with no incidents
gets no histogram, and a filtered export's histogram covers only
the incidents actually exported.

## Tests

```sh
make test   # python3 -m unittest discover -s tests -v
```

## Roadmap

- [x] Configurable alert hooks (webhook URL) — done in 0.4.0.
- [x] HTTPS endpoints with custom CA / client certificates — done
  in 0.5.0.
- [x] Windowed uptime (24h / 7d) per endpoint — done in 0.6.0.
- [x] Dependent checks (skip when the dependency is not UP) — done
  in 0.7.0.
- [x] Flap detection: only alert after N consecutive failures, so a
  single blip does not page anyone — done in 0.8.0.
- [x] Response-body assertions for HTTP endpoints
  (`expect_body`, `expect_body_regex`) — done in 0.9.0.
- [x] Maintenance windows: scheduled windows per endpoint during
  which checks are paused, alerts suppressed, and uptime untouched,
  shown on the dashboard — done in 0.10.0.
- [x] Static status-page generator: render the persisted history as
  a self-contained HTML status page (status, uptime 24h/7d,
  sparkline, recent incidents) via `--status-page`, hostable
  anywhere with no server — done in 0.11.0.
- [x] JSON API for the dashboard: `GET /api/status` returns the
  live status, uptime, latency, and last check per endpoint as
  JSON, so scripts and other tools can consume it without scraping
  the HTML — done in 0.12.0.
- [x] SLA reporting: per-endpoint `sla_target` in the config, and
  `--sla-report [YYYY-MM]` prints a calendar month's uptime per
  endpoint against its target, with the breach list — done in
  0.13.0.
- [x] Config hot-reload: edit the config file and send SIGHUP;
  the new endpoints, interval, webhook, and flap threshold apply
  before the next check round, and the dashboard follows. A bad
  config is logged and the running one kept, so a bad edit never
  takes the monitor down — done in 0.14.0.
- [x] Alert digest: batch confirmed state changes into a periodic
  summary (default every 15 minutes) — the changes in the window,
  the endpoints currently down, and any flapping endpoints —
  POSTed as JSON to a webhook URL and/or rendered as a plain-text
  MIME email message (logged when no SMTP host is configured;
  SMTP delivery arrived in 0.16.0). An empty window sends
  nothing; a bad digest config is rejected at load — done in
  0.15.0.
- [x] SMTP delivery for the digest email: `smtp_host` /
  `smtp_port` / `smtp_user` / `smtp_password` / `smtp_starttls`
  in the `alert_digest` block (or the `HEALTHCHECK_SMTP_*` env
  vars, which win — credentials belong in the environment, not
  the config file), STARTTLS by default, implicit TLS on port
  465, login when a user is set, and a failed delivery is logged
  and never stops the monitor — done in 0.16.0.

- [x] Latency percentiles: p50/p95/p99 per endpoint over the
  last 24 hours of the persisted history, shown on the dashboard
  and in `GET /api/status` — done in 0.17.0.
- [x] Prometheus-style metrics export: `GET /metrics` emits
  Prometheus text format — a per-endpoint up/down gauge, uptime
  ratios (all-time, 24h, 7d), a latency summary with p50/p95/p99
  plus sum and count over the last 24 hours, and check totals by
  result — so a Prometheus server can scrape the monitor — done
  in 0.18.0.
- [x] Per-endpoint alert routing: an endpoint can set its own
  `webhook` URL, so its state-change alerts go to its own channel
  and its slice of the alert digest is POSTed there, while other
  endpoints fall back to the global `webhook_url` (or the digest
  block's `webhook_url`); a bad per-endpoint URL is rejected at
  config load — done in 0.19.0.
- [x] Second scrape target for the static status page: `--status-page-source LABEL=PATH`
  (repeatable) merges another healthcheck instance's persisted
  history file into the same `--status-page` output, under its own
  labelled section (the local history is labelled `local`), with
  the same status, uptime and incident-grouping rules per source —
  an endpoint with the same name in both sources is judged
  separately in each. A missing or corrupt second history logs a
  warning and renders empty instead of taking the page down —
  done in 0.20.0.
- [x] Scrape a remote healthcheck instance's `GET /api/status`
  over HTTP as a status-page source: `--status-page-source
  LABEL=URL` fetches the remote instance's status snapshot and
  renders it as a labelled section with the same status and uptime
  rules — no local history file needed for the second target. A
  snapshot has no per-check records, so a remote source has no
  latency sparkline and no incident list; an unreachable instance
  or bad JSON logs a warning and renders empty instead of taking
  the page down — done in 0.21.0.
- [x] `status_page_sources` in the config file: `{"label", "path"}`
  and `{"label", "url"}` entries so file and remote sources
  survive without repeating the flag every time, validated at
  load and on SIGHUP reload (a bad entry is warned about and
  skipped, never fatal); `--status-page-source` flags still work
  and replace a config entry with the same label. The dashboard
  and `GET /api/status` list the merged sources — done in
  0.22.0.
- [x] Per-endpoint expected HTTP status (`expect_status`,
  e.g. 204 for a health endpoint that never returns 200), so a
  check can assert on the exact status code instead of only
  accepting any 2xx/3xx. A mismatch is DOWN, with the expected
  and actual codes named, and goes through the same flap and
  alert rules as any other failure; an expected 4xx/5xx counts
  too. Set in the config file or with `--expect-status
  NAME=STATUS` (repeatable, flag wins), validated at load and
  on SIGHUP reload; the dashboard gains an HTTP status column
  and `GET /api/status` gains `expect_status` / `status_code`
  per endpoint — done in 0.23.0.
- [x] Per-endpoint latency budgets (`max_latency_ms`): a check
  that answers slower than the endpoint's budget is DOWN, with
  the actual latency and the budget named in the error, and goes
  through the same flap detection, alert, and uptime rules as any
  other failure; the slow latency is still recorded. Set in the
  config file or with `--max-latency NAME=MS` (repeatable, flag
  wins), validated at load and on SIGHUP reload; the dashboard
  gains a Latency budget column and `GET /api/status` gains
  `max_latency_ms` per endpoint — done in 0.24.0.
- [x] Dry-run mode (`--check [NAME]`): validate the config, run
  one check pass over every endpoint (or just the named one, with
  its dependencies), print the per-endpoint verdict (UP/DOWN with
  status and latency, the rule that failed the check named, SKIPPED
  with the dependency, MAINTENANCE with the window), and exit 0
  when all checked endpoints are up, 1 when any is down — no
  history written, no alert fired, no dashboard started, so it is
  safe from a deploy script or CI. A single failed check is DOWN
  (the flap threshold needs repeated rounds and does not apply to
  a one-shot pass); an unknown name is rejected at exit code 2 —
  done in 0.25.0.
- [x] Last error per endpoint: `History.last_error()` returns the
  error string of the endpoint's most recent failed check that
  actually ran (skipped and maintenance rounds do not count, and
  the error stays after a later success, so a recovered endpoint
  still shows why it last failed). The dashboard gains a Last
  error column (HTML-escaped, `-` when the endpoint never failed)
  and `GET /api/status` gains `last_error` per endpoint — done
  in 0.26.0.
- [x] Per-endpoint check intervals (`check_interval_s`): an
  endpoint can define its own check cadence in seconds instead of
  the global `interval_seconds`, which stays the default for
  endpoints without one. The scheduler checks each endpoint when
  it is due and sleeps until the next one is due, so a fast
  endpoint does not wait on a slow one; a dependent due while its
  dependency is not due this round is judged against the
  dependency's last recorded check. Set in the config file or
  with `--check-interval NAME=SECONDS` (repeatable, flag wins),
  validated at load and on SIGHUP reload; the dashboard gains a
  Check every column and `GET /api/status` gains
  `check_interval_s` per endpoint — done in 0.27.0.
- [x] Retry once before a failure counts (`retry_on_failure`):
  when a check fails it is immediately retried once, and only a
  second consecutive failure counts as DOWN for flap, alert, and
  uptime purposes; a blip that recovers on the retry is recorded
  as UP with the retry noted. On by default, disabled globally or
  per endpoint in the config or with `--no-retry-on-failure`; the
  retry is part of the same check round, so one history entry is
  recorded and the endpoint's next-due time is not reset. The
  dashboard gains a Retries column and `GET /api/status` gains
  `retries` / `retries_total` per endpoint; `--check` applies the
  same rule and prints "(retried once)" when a retry happened —
  done in 0.28.0.
- [x] SLA report CSV/JSON export (`--sla-format csv` / `json`,
  with `--sla-out PATH` to write it to a file): the same monthly
  report as CSV or JSON, adding per-endpoint incident counts,
  downtime inside the month, and latency p50/p95/p99 over the
  month — incident grouping and the uptime exclusions follow
  the same rules as the text report and the status page — done
  in 0.29.0.
- [x] SLA report over HTTP (`GET /api/sla` on the dashboard
  server): the same monthly SLA report as JSON — the month,
  one object per endpoint (uptime, checks, incidents,
  downtime, latency p50/p95/p99, target, met, shortfall), and
  the breach list — served live from the persisted history, so
  a script can poll it instead of re-running the export. With
  no query it serves the current month; `?month=YYYY-MM`
  names another month, and a bad month is a 400 with a JSON
  error. It reuses the export's payload builder, so the
  endpoint and `--sla-format json` can never disagree — done
  in 0.30.0.
- [x] Webhook alerting on SLA breach: while the monitor runs,
  each check round re-evaluates the current month's SLA report,
  and the first time an endpoint falls below its `sla_target`
  one webhook POST goes out with the breach details — the month,
  the month's uptime and checks, the target and the shortfall,
  incidents, downtime, and latency p50/p95/p99 — to the
  endpoint's own `webhook` when it has one, else the global
  `webhook_url`, reusing the state-change alert routing. One
  alert per endpoint per month (a new month starts fresh, and a
  SIGHUP reload does not re-fire one already sent); a failed
  delivery is logged and never stops the monitor. The breach
  and when it was alerted show on the dashboard (SLA breach
  column) and in `GET /api/status` (`sla_target`,
  `sla_breach`, `sla_shortfall_pct`, `sla_breach_alerted_at`),
  computed from the same report rows, so the live status and
  the report can never disagree. `--sla-alert [YYYY-MM]` fires
  the same alerts once from the command line and exits, for a
  cron job or a manual check — done in 0.31.0.
- [x] Down since / outage duration: the dashboard gains a Down
  since column showing how long the current outage has lasted
  ("12m 34s", `-` when not down), counted from the first failed
  check in the current run of failures — unconfirmed failures
  below the flap threshold count, so the clock starts when it
  first failed, not when the outage was confirmed; a success,
  skip, or maintenance round ends the run. `GET /api/status`
  gains `down_since` per endpoint (epoch seconds, or `null`
  when not down) and `GET /metrics` gains a
  `healthcheck_down_seconds` gauge (0 when up, omitted when
  never checked, skipped, or in maintenance), all computed from
  the same `History.down_since()` — done in 0.32.0.
- [x] Recent incidents in the JSON API: `GET /api/status` gains
  `recent_incidents` per endpoint (at most 5, newest first —
  each `{"start", "end", "checks", "ongoing", "duration_s"}`),
  so scripts consuming the API can see outage history without
  scraping the dashboard or regenerating the static status page.
  The grouping moved onto `History.recent_incidents()`, so the
  API, the static status page, and the SLA export all report the
  same incidents; the status page's `recent_incidents()` is now
  a thin wrapper over it. An ongoing incident has `end` `null`
  and its duration runs to the snapshot time — done in 0.33.0.
- [x] Recent incidents on the live dashboard: `GET /` gains a
  "Recent incidents" section below the endpoint table — one
  subsection per endpoint with recorded outages, newest first,
  at most 5, each with its start and end (or "ongoing", with the
  duration running to now), the duration, and how many failed
  checks it holds — from the same `History.recent_incidents()`
  the JSON API and the static status page use, so the three
  surfaces can never disagree. Endpoints with no incidents get
  no subsection, and with no incidents anywhere the section is
  omitted, so a quiet monitor's dashboard is unchanged — done
  in 0.34.0.
- [x] Recent incidents over HTTP (`GET /api/incidents` on the
  dashboard server): the same recent incidents per endpoint as
  JSON — newest first, at most 5 per endpoint, each `{"start",
  "end", "checks", "ongoing", "duration_s"}`, an ongoing
  incident's duration running to the request time — so a script
  can poll outage history without pulling the whole status
  snapshot. `?endpoint=NAME` filters to one endpoint and
  `?limit=N` caps the incidents per endpoint; an unknown
  endpoint or a bad limit is a 400 with a JSON error. It reuses
  `History.recent_incidents()`, so the endpoint, the dashboard,
  `GET /api/status`, and the static status page can never
  disagree — done in 0.35.0.
- [x] Incidents total in the Prometheus export: `GET /metrics`
  gains a `healthcheck_incidents_total` counter per endpoint —
  the total recorded incidents (runs of consecutive
  confirmed-down checks) from the same grouping the incident
  lists use, so the counter and the lists can never disagree;
  always present, even at 0 — done in 0.36.0.
- [x] `--incidents` CLI export: `--incidents` exports the
  recorded incident history — every recorded outage per
  endpoint, newest first, with per-endpoint incident counts and
  total downtime, and totals across endpoints — as plain text
  (default), CSV (one row per incident, `--incidents-format
  csv`), or JSON (`--incidents-format json`), with
  `--incidents-out PATH` to write it to a file. An ongoing
  incident has `end` `null` and its duration running to the
  export time. Built from the same `History.recent_incidents()`
  the dashboard, `GET /api/status`, `GET /api/incidents`, and
  the static status page use, so the export can never disagree
  with them — done in 0.37.0.
- [x] `--incidents` filters: `--endpoint NAME` exports only
  that endpoint's incidents and `--limit N` caps the incidents
  per endpoint, newest first — the same filters `GET
  /api/incidents` takes as `?endpoint=` and `?limit=`, reusing
  the same `History.recent_incidents()` helpers, so the CLI, the
  API, the dashboard, and the static page cannot disagree. An
  unknown endpoint or a non-positive limit is an error (exit 2),
  not an empty report; the totals always sum the rows actually
  exported — done in 0.38.0.
- [x] TLS certificate-expiry warnings: every HTTPS check reads
  the peer certificate's expiry (one extra short TLS handshake,
  since urllib does not expose the socket it used) and records
  it with the check, so the monitor can warn before the cert
  lapses. An expiring cert is a warning, not downtime — the
  endpoint stays UP. The dashboard gains a Cert expires column
  (whole days left, "(soon)" inside the warning window,
  "expired" once it has lapsed, "-" when no certificate was ever
  seen), `GET /api/status` gains `cert_expires_at` /
  `cert_expiry_days` / `cert_expiry_warn_days` /
  `cert_expiry_warning` per endpoint, and `GET /metrics` gains a
  `healthcheck_cert_expiry_days` gauge. An endpoint can set
  `cert_expiry_warn_days` (default 30, validated at load, `tcp`
  endpoints rejected); a check that cannot read the peer
  certificate reports no expiry instead of failing — done in
  0.39.0.
- [x] Webhook alerting on TLS certificate expiry: when an
  endpoint's certificate enters its warning window (its
  `cert_expiry_warn_days`, 30 by default), one webhook POST goes
  out with the expiry details (`type: "cert_expiry"`, the
  endpoint, `cert_expires_at`, `days_remaining`, `warn_days`,
  `checked_at`) — to the endpoint's own `webhook` when it has
  one, else the global `webhook_url`, reusing the state-change
  and SLA breach alert routing. One alert per certificate: the
  first check inside the window fires, later checks while the
  same certificate is still inside the window do not re-fire,
  and a renewed certificate fires again when it enters the
  window; a failed delivery is logged and the alert is still
  recorded as fired, so it is not re-sent. The alert never
  changes the endpoint's status — the endpoint stays UP — and a
  SIGHUP reload does not re-fire one already sent. The dashboard
  gains the alert time in the Cert expires column ("5d (soon)
  alerted 06:12") and `GET /api/status` gains
  `cert_expiry_alerted_at` per endpoint — done in 0.40.0.
- [x] Per-incident duration histogram in the `--incidents`
  text report: each endpoint's incidents are bucketed by
  duration into log-spaced buckets (`< 1m`, `1m – 5m`,
  `5m – 15m`, `15m – 1h`, `1h – 6h`, `6h – 24h`, `> 24h`),
  printed after the endpoint's incident lines (omitted when
  it has no incidents), from the same
  `History.recent_incidents()` / `_group_incidents()` data as
  the rest of the report — and the same `--endpoint` /
  `--limit` filters — so the histogram can never disagree
  with the incidents listed. The JSON export carries the same
  histogram per endpoint (`duration_histogram`) — done in
  0.41.0.
- [x] Duration histogram on the live dashboard: each endpoint's
  "Recent incidents" subsection shows the same per-endpoint
  duration histogram the `--incidents` report prints, from
  `History.incident_duration_histogram()` with the same limit
  of 5 as the incidents listed, so the dashboard, the text
  report, the JSON export and the API can never disagree —
  done in 0.42.0.
- [x] Duration histogram on the static status page: each
  endpoint's "Recent incidents" section shows the same
  per-endpoint duration histogram the `--incidents` report
  prints and the dashboard shows, from
  `History.incident_duration_histogram()` with the same limit
  of 5 as the incidents listed, so the static page, the
  dashboard, the text report, and the JSON export can never
  disagree — done in 0.43.0.
- [x] Duration histogram in the JSON API: `GET /api/status`
  gains `duration_histogram` per endpoint — the same 7
  log-spaced buckets the `--incidents` text report prints,
  from `History.incident_duration_histogram()` with the same
  limit of 5 as the `recent_incidents` listed, so the API, the
  dashboard, the static status page, the text report, and the
  JSON export can never disagree. All 7 buckets are always
  present, even at 0, so an endpoint with no incidents gets
  all zeroes instead of an omitted field — done in 0.44.0.
- [x] Duration histogram in the incidents API: `GET /api/incidents`
  gains `duration_histogram` per endpoint — the same 7
  log-spaced buckets the `--incidents` text report prints,
  from `History.incident_duration_histogram()` with the same
  `limit` as the `incidents` listed, so the API, the dashboard,
  the static status page, `GET /api/status`, the text report,
  and the JSON export can never disagree. All 7 buckets are
  always present, even at 0, so an endpoint with no incidents
  gets all zeroes instead of an omitted field — done in 0.45.0.
- [x] Uptime / SLA summary view: `GET /api/uptime` returns per
  endpoint the uptime % and total downtime over the last 24 hours,
  7 days, and 30 days (from `History.window_summary`, built on the
  same incident grouping the incident lists use — an outage that
  started before a window only counts the part inside it, and an
  ongoing outage accrues to the request time), with the endpoint's
  `sla_target` compared against the 30-day figure (`sla_met_30d`,
  `sla_shortfall_30d_pct`); `GET /api/status` gains
  `uptime_30d_pct` and `downtime_24h_seconds` /
  `downtime_7d_seconds` / `downtime_30d_seconds` per endpoint, and
  a remote status-page source reports its 30-day figure too —
  done in 0.46.0.
- [x] Uptime / SLA summary as a text export: `--uptime-report`
  prints the same per-endpoint summary `GET /api/uptime` returns
  — uptime %, total downtime, and counted checks over the last
  24 hours, 7 days, and 30 days, plus the `sla_target` verdict
  against the 30-day figure — as plain text, rendered from the
  same `uptime_snapshot` the API serves, so the text export and
  the API can never disagree. A window with no counted checks
  prints "no data" instead of a percentage, while its downtime
  is still shown; `--uptime-out PATH` writes the report to a
  file instead of printing it — done in 0.47.0.
- [x] 30-day uptime column on the dashboard and the static status
  page: the live dashboard gains a Uptime 30d column next to
  Uptime 24h / 7d, and the static status page (`--status-page`)
  gains one next to its Uptime 24h / 7d columns, so a slow
  degradation over the last month is visible at a glance next to
  the shorter windows. Both read the same figures `GET
  /api/uptime` and `--uptime-report` serve — the dashboard from
  `uptime_snapshot`, the static page from the same
  `uptime_pct_window` the API reports as `uptime_30d_pct` (a
  remote status-page source reports its own 30-day figure the
  same way, since it carries no per-check records for
  `window_summary` to work from) — so the two surfaces can never
  disagree with the API or the text export. A window with no
  counted checks shows `-`, like the 24h/7d columns — done in
  0.48.0.
- [x] 30-day uptime ratio gauge in `GET /metrics`:
  `healthcheck_uptime_ratio_30d` joins the all-time, 24h, and 7d
  uptime-ratio gauges, so a slow degradation over the last month
  is visible to Prometheus scrapers next to the shorter windows.
  It reads the same `uptime_pct_window` figure `GET /api/uptime`
  reports as `uptime_30d_pct`, so the gauge and the API can never
  disagree, and a check 10 days old shows up in the 30d gauge
  while the 24h/7d gauges omit it. A window with no counted
  checks has no series, like the 24h/7d gauges — done in 0.49.0.
- [x] Per-endpoint HTTP method (`method`, e.g. `HEAD` for a
  headers-only check or `POST` for a health endpoint that only
  answers to POST): the check sends that method with no body
  (GET by default), and the status, body assertions, flap, and
  alert rules judge the answer exactly like a GET. Only `GET`,
  `HEAD`, `POST`, `PUT`, `DELETE`, `PATCH`, and `OPTIONS` are
  accepted, case-insensitively and normalized to upper case; a
  bad method, a non-string value, or the key on a `tcp`
  endpoint is rejected at config load, and a HEAD check cannot
  be combined with `expect_body` / `expect_body_regex` since a
  HEAD response has no body. The dashboard gains a Method column
  and `GET /api/status` gains `method` per endpoint — done in
  0.50.0.
- [x] Per-endpoint custom request headers (`headers`, e.g.
  `{"Authorization": "Bearer ..."}` for a health endpoint behind
  auth, or `{"X-Api-Key": "..."}`): the check sends those headers
  with every request, verbatim, alongside the configured method;
  endpoints without `headers` behave exactly as before. A
  non-object value, a non-string header name or value, or the key
  on a `tcp` endpoint is rejected at config load. The values are
  secrets and are never shown: the dashboard gains a Headers
  column and `GET /api/status` gains `headers` per endpoint, both
  listing only the header names (sorted, `null` / `-` when the
  endpoint sends none) — done in 0.51.0.
- [x] Per-endpoint consecutive-failures counter: the current run
  of failed checks that actually ran, from the persisted history
  (unconfirmed failures below the flap threshold count, a success
  or a skipped / maintenance round ends the run, `0` when up or
  never checked) — shown as a Fail streak column on the dashboard
  and the static status page, and as `consecutive_failures` in
  `GET /api/status`, next to `down_since`, which starts from the
  same run, so the count and the outage clock can never disagree.
  An operator reads it against the configured `flap_threshold`
  (3 by default) to see how close a still-UP endpoint is to being
  confirmed down — done in 0.52.0.
- [x] Consecutive-failures gauge in `GET /metrics`:
  `healthcheck_consecutive_failures` exposes the same
  `consecutive_failures` streak per endpoint, so a Prometheus
  server can alert on it (e.g. when it reaches the configured
  `flap_threshold`) — always present, even at 0, and reading the
  same `History.consecutive_failures()` figure `GET /api/status`
  reports, so the gauge and the API can never disagree — done in
  0.53.0.
- [x] Per-endpoint alert threshold (`alert_threshold`): an
  endpoint can declare how many consecutive failures must pile
  up before its outage pages, independent of the flap threshold
  that flips it DOWN — a noisy endpoint can flip DOWN at 3
  failures but wait until 5 before it pages, and one that
  recovers before its threshold never pages at all (and no
  recovery alert follows, since it never paged). An endpoint
  without one alerts at confirmation, like before; a value at
  or below the flap threshold alerts at confirmation too. Must
  be a positive integer, validated at load and on SIGHUP reload;
  `--alert-threshold NAME=N` (repeatable, flag wins) sets it per
  endpoint. The dashboard gains an Alert at column and `GET
  /api/status` gains `alert_threshold` per endpoint, next to the
  Fail streak / `consecutive_failures` they are read against —
  done in 0.54.0.
- [x] Per-endpoint alert cooldown / re-alert interval
  (`alert_cooldown_s`): an endpoint that stays down pages again
  once that many seconds have passed since its last down alert —
  a long outage re-pages instead of going quiet after the first
  page, and the repeat page carries `"repeat": true` in its
  webhook payload. The first page of an outage is immediate, a
  recovery clears the cooldown state (so the next outage pages
  immediately and the recovery alert is never delayed), and an
  endpoint without one alerts exactly once per outage, like
  before. It can also be set globally in the config as the
  default for endpoints without their own. Must be a positive
  number of seconds, validated at load and on SIGHUP reload;
  `--alert-cooldown NAME=SECONDS` (repeatable, flag wins) sets
  it per endpoint. The dashboard gains a Cooldown column (with
  the time until the next page while the endpoint is DOWN) and
  `GET /api/status` gains `alert_cooldown_s`,
  `last_alerted_at`, and `alert_cooldown_remaining_s` per
  endpoint — done in 0.55.0.
- [x] Alert at / Cooldown columns on the static status page: the
  `--status-page` output gains the same Alert at and Cooldown
  columns the dashboard shows, right after the Fail streak — the
  endpoint's own `alert_threshold` (the flap threshold in effect
  when it sets none, resolved by the CLI before the page is
  written) and its `alert_cooldown_s` (`-` when it never
  re-pages). A static snapshot carries no alert records, so the
  page shows the configured cooldown, not the live re-alert
  countdown the dashboard appends while an endpoint is DOWN —
  done in 0.56.0.
- [x] Down since column on the static status page: the
  `--status-page` output gains the same Down since column the
  dashboard shows, right after Status and before the Fail
  streak — how long the current outage has lasted ("12m 34s",
  `-` when not down), counted from the first failed check in
  the current run of failures (unconfirmed failures included)
  to the page's generated time, from the same
  `History.down_since()` the dashboard reads, so the two can
  never disagree. A still-UP endpoint with failures below the
  flap threshold shows `-`, like the dashboard — its run is
  visible in the Fail streak instead — done in 0.57.0.
- [x] Cert expires, Method, Headers, and HTTP status columns on
  the static status page: the `--status-page` output gains the
  same four columns the dashboard shows, right after the Cooldown
  column and in the same order — the method the endpoint is
  checked with (`-` for the default GET and for TCP endpoints),
  the names of the extra request headers it sends (never the
  values, `-` when it sends none), the expected vs actual HTTP
  status (`-` when no status was ever returned), and whole days
  until the TLS certificate expires (`89d`, `12d (soon)` inside
  the warning window, `expired` once it has lapsed, `-` when no
  certificate was ever seen). The four computations moved into
  shared helpers the dashboard reads too, so the two pages can
  never disagree; a snapshot carries no alert records, so the
  page does not append the time a cert-expiry alert fired, and
  a remote source shows `-` for all four — done in 0.58.0.
- [x] Latency p50 / p95 / p99 column on the static status page: the
  `--status-page` output gains the same column the dashboard
  shows, right after Latency and before the latency sparkline —
  nearest-rank p50/p95/p99 over the last 24 hours of recorded
  latencies, from a shared `latency_percentiles_text` helper the
  dashboard reads too, so the two pages can never disagree. `-`
  when the endpoint has no recorded latencies in the window
  (never checked, only skips / maintenance), and for a remote
  source, whose snapshot carries no per-check records — done in
  0.59.0.
- [x] Latency budget, Check every, and Retries columns on the
  static status page: the `--status-page` output gains the same
  three columns the dashboard shows, right after Latency and
  before the latency percentiles, in the same order — the
  endpoint's `max_latency_ms` (`-` when it has none), its
  `check_interval_s` (`-` when it uses the global interval), and
  the retries spent on the most recent recorded check (`-` when
  never checked). The three computations moved into shared
  helpers the dashboard reads too, so the two pages can never
  disagree; a remote source shows `-` for all three, since its
  snapshot carries no endpoint config and no per-check records —
  done in 0.60.0.
- [x] Last error column on the static status page: the
  `--status-page` output gains the same column the dashboard
  shows, right after the latency sparkline and before Last check
  — the error string of the most recent failed check that
  actually ran (`-` when the endpoint never failed), from a
  shared `endpoint_last_error_text` helper the dashboard reads
  too, so the two pages can never disagree. It stays after a
  later success, so a recovered endpoint still shows why it last
  failed; a remote source shows `-`, since its snapshot carries
  no per-check records — done in 0.61.0.
- [x] SLA breach column on the static status page: the
  `--status-page` output gains the same column the dashboard
  shows, right after Last error and before Last check —
  `BREACH -X.Xpp` when the endpoint is below its `sla_target`
  in the page's calendar month (`-` when it has no target, no
  data in the month, or meets the target), from a shared
  `endpoint_sla_breach_text` helper the dashboard reads too, so
  the two pages can never disagree. A snapshot carries no alert
  records, so no "alerted" time is appended, unlike the live
  dashboard; an extra source's endpoints carry no config, so they
  have no target and always show `-` — done in 0.62.0.
- [x] Depends on / Maintenance columns on the static status page:
  the `--status-page` output gains the same two columns the
  dashboard shows, right after Cert expires and before Uptime —
  the name from `depends_on` (`-` when the endpoint has no
  dependency) and the endpoint's declared maintenance windows
  (`Sat 02:00–04:00`, several joined with `; `, `-` when it
  declares none), from shared `endpoint_depends_on_text` and
  `endpoint_maintenance_text` helpers the dashboard reads too, so
  the two pages can never disagree; an extra source's endpoints
  carry no config, so they show `-` for both — done in 0.63.0.
- [x] Downtime column on the static status page: the
  `--status-page` output gains a Downtime 30d column right after
  Uptime 30d — total outage time inside the last 30 days (`1h
  23m`, `-` when the endpoint recorded no downtime in the window),
  from a shared `endpoint_downtime_text` helper in server.py built
  on the same `History.downtime_seconds_window` the API reports
  as `downtime_30d_seconds`, so the page can never disagree with
  it. An outage that started before the window only counts the
  part inside it, and an ongoing outage accrues to the page's
  generated time; a remote source shows `-`, since its snapshot
  carries no per-check records, while a file source shows its
  recorded downtime, like a local one — done in 0.64.0.
- [x] Downtime column on the live dashboard: the dashboard gains
  the same Downtime 30d column the static status page shows,
  right after Uptime 30d — total outage time inside the last 30
  days (`1h 23m`, `-` when the endpoint recorded no downtime in
  the window), from the same shared `endpoint_downtime_text`
  helper in server.py the page reads, so the two can never
  disagree. An outage that started before the window only counts
  the part inside it, and an ongoing outage accrues to the page's
  render time — done in 0.65.0.
- [x] Downtime gauges in `GET /metrics`:
  `healthcheck_downtime_seconds_24h` / `_7d` / `_30d` expose the
  total outage time in seconds inside the last 24 hours / 7 days /
  30 days per endpoint, so a Prometheus server can alert on
  cumulative downtime (e.g. when the 30-day downtime passes a
  budget). Each reads the same `History.downtime_seconds_window`
  figure `GET /api/status` reports as `downtime_24h_seconds` /
  `downtime_7d_seconds` / `downtime_30d_seconds`, so the gauges
  and the API can never disagree — an outage that started before
  a window only counts the part inside it, and an ongoing outage
  accrues to the request time. Always present, even at 0, like
  `healthcheck_incidents_total` — done in 0.66.0.
- [x] Downtime report as a text export: `--downtime-report`
  prints the per-endpoint downtime over the last 24 hours / 7
  days / 30 days on its own, plus a total across endpoints per
  window, rendered from the same `uptime_snapshot` the API
  serves and `--uptime-report` prints, so the export can never
  disagree with either — an outage that started before a window
  only counts the part inside it, an ongoing outage accrues to
  the report time, and "0s" when an endpoint recorded no
  downtime in a window. `--downtime-out PATH` writes it to a
  file instead — done in 0.67.0.
- [x] Per-endpoint p95 latency alerts: an endpoint can declare a
  `latency_p95_threshold_ms`, and when the windowed p95 over the
  last 24 hours crosses it the endpoint is in a latency-alert
  state — advisory only, it stays UP. Set in the config file or
  with `--latency-p95-threshold NAME=MS` (repeatable, flag wins),
  validated at load and on SIGHUP reload; the dashboard gains a
  Latency p95 alert column and `GET /api/status` gains
  `latency_p95_threshold_ms` / `latency_p95_alert` per endpoint,
  both from the same shared `endpoint_latency_p95_alert` helper,
  so they can never disagree — done in 0.68.0. One webhook alert
  per crossing (a sustained breach pages exactly once, and a p95
  that falls back below the threshold re-arms) arrived in
  0.69.0, with `latency_p95_alerted_at` in `GET /api/status`
  and the alert time appended in the dashboard column.
- [x] Latency p95 alert column on the static status page: the
  `--status-page` output gains the same column the dashboard
  shows, right after the percentiles and before the latency
  sparkline — `ALERT 812.3 > 400 ms` when the windowed p95 over
  the last 24 hours crosses the endpoint's
  `latency_p95_threshold_ms`, `p95 210.0 / 400 ms` when it is
  inside it, `400 ms (no data)` when it has a threshold but no
  recorded latencies in the window, `-` when it has no threshold
  — from a shared `endpoint_latency_p95_alert_text` helper the
  dashboard reads too, so the two pages can never disagree. A
  snapshot carries no alert records, so no "alerted" time is
  appended, unlike the live dashboard; an extra source's
  endpoints carry no config, so they always show `-` — done in
  0.70.0. (The 0.69.0 changelog's "Next" named the p50 / p95 /
  p99 column, which had already shipped in 0.59.0; the p95 alert
  column was the column actually still missing from the page.)
- [x] `--latency-p95-alert` one-shot CLI: the flag fires the
  p95 breach alerts once from the command line and exits, like
  `--sla-alert` — it reads the persisted history and POSTs a
  `latency_p95_breach` payload for every endpoint whose windowed
  p95 over the last 24 hours is above its
  `latency_p95_threshold_ms` right now, to the endpoint's own
  `webhook` when it has one, else the global `webhook_url`; one
  alert per endpoint per run, since a fresh process carries no
  record of an earlier crossing, so a sustained breach pages
  again on the next run. With no webhook configured anywhere it
  prints a note and sends nothing, and with no breach it prints
  that too and exits 0 — done in 0.71.0.
- [x] `--cert-expiry-alert` one-shot CLI: the same one-shot
  shape as `--sla-alert` and `--latency-p95-alert` for the
  certificate-expiry warning — it reads the persisted history
  and fires the `cert_expiry` alert once from the command line
  for every endpoint whose certificate is inside its warning
  window, so a cron job can page on an expiring cert without
  running the monitor. It reuses the same shared
  `CertExpiryAlerter` the monitor loop runs, so the firing
  decision can never disagree with what the dashboard and `GET
  /api/status` show. One alert per endpoint per run, since a
  fresh process carries no record of an earlier alert, so a cert
  still inside its window pages again on the next run. With no
  webhook configured anywhere it prints a note and sends
  nothing, and with no cert in its window it prints that too
  and exits 0 — done in 0.72.0.
- [x] `--cert-expiry-report` one-shot text report: print every
  endpoint's certificate expiry from the persisted history —
  days left, the warning window, `expired` once it has lapsed,
  `-` when no certificate was ever seen — from the same shared
  `cert_expiry_days` / `cert_expiring_soon` helpers the
  dashboard reads, so the report can never disagree with it.
  The same shape as `--uptime-report` / `--downtime-report`
  (with `--cert-expiry-out PATH` to write it to a file), so an
  operator can see the whole cert estate at a glance without
  opening the dashboard. Sorted soonest first, with a summary
  line counting expired, expiring soon, ok, and unknown — done
  in 0.73.0.
- [x] Certificate-expiry section in the periodic digest: every
  digest that goes out carries every endpoint's certificate
  expiry — soonest first, expired first, no-certificate-seen
  last, with the summary counts — from the same shared
  `cert_expiry_snapshot` the `--cert-expiry-report` prints, so
  the digest can never disagree with it, in the webhook JSON
  payload and in the rendered email body. A certificate on its
  own never triggers a send — the section rides along on a
  digest that goes out for another reason, so a quiet window
  still sends nothing — done in 0.74.0.
- [x] SLA breach section in the periodic digest: every digest
  that goes out carries every endpoint's uptime in the current
  calendar month against its `sla_target` — breached first
  (worst shortfall first), with the summary counts (breached,
  met, no target, no data) — from the same shared `sla_snapshot`
  the `--sla-report` prints, so the digest can never disagree
  with it, in the webhook JSON payload and in the rendered email
  body. A breach on its own never triggers a send — the section
  rides along on a digest that goes out for another reason, so a
  quiet window still sends nothing — done in 0.75.0.
- [x] Latency-p95 alert section in the periodic digest: every
  digest that goes out carries every endpoint's windowed p95
  latency over the last 24 hours against its
  `latency_p95_threshold_ms` — alerting first (worst overage
  first), with the summary counts (alerting, within threshold,
  no data, no threshold) — from the same shared
  `latency_p95_snapshot` the dashboard's Latency p95 alert
  column reads, so the digest can never disagree with it, in the
  webhook JSON payload and in the rendered email body. A p95
  over its threshold on its own never triggers a send — the
  section rides along on a digest that goes out for another
  reason, so a quiet window still sends nothing — done in
  0.76.0.
- [x] `--latency-p95-report` one-shot text report: print every
  endpoint's windowed p95 latency over the last 24 hours
  against its `latency_p95_threshold_ms` from the persisted
  history — the same text the dashboard's Latency p95 alert
  column shows (`ALERT 812.3 > 400 ms`, `p95 210.0 / 400 ms`,
  `400 ms (no data)`, `-`), with the endpoint's threshold
  named — from the same shared `latency_p95_snapshot` the
  dashboard and the digest read, so the report can never
  disagree with them. The same shape as `--cert-expiry-report`
  (with `--latency-p95-out PATH` to write it to a file), so an
  operator can see the whole latency estate at a glance without
  opening the dashboard. Alerting first, worst overage first,
  with a summary line counting alerting, within threshold, no
  data, and no threshold — done in 0.77.0.
- [x] CSV/JSON export for `--latency-p95-report`: the same rows
  as the text report — from the same shared
  `latency_p95_snapshot` the dashboard and the digest read, so
  the export can never disagree with them — as CSV
  (`--latency-p95-format csv`: one row per endpoint, with the
  p95, threshold, and overage as numbers, the overage present
  only while the endpoint is alerting, like the SLA export's
  shortfall) or JSON (`--latency-p95-format json`: the full
  snapshot rows plus the summary counts), with
  `--latency-p95-out PATH` to write it to a file — done in
  0.78.0.
- [x] Latency-p95 report over HTTP (`GET /api/latency-p95` on
  the dashboard server): the same windowed p95 report as JSON —
  the generation time, one object per endpoint (p95, threshold,
  alert, the dashboard's text), and the summary counts —
  served live from the persisted history, so a script can poll
  it instead of re-running the export. `?endpoint=NAME`
  filters to one endpoint, and an unknown name is a 400 with a
  JSON error, like `GET /api/incidents`. It reuses the export's
  payload builder, so the endpoint and `--latency-p95-format
  json` can never disagree — done in 0.79.0.
- [x] Configurable lookback window for the p95 report:
  `?window_hours=N` on `GET /api/latency-p95` and
  `--latency-p95-window-hours N` for `--latency-p95-report` —
  both ride on the same shared `latency_p95_snapshot` (and
  `latency_p95_report_payload`), so the endpoint, the one-shot
  report, and the JSON export can never disagree about which
  window the p95 covers; the payload names the window
  (`window_hours`), and the text report prints it on its own
  line. A bad window is a 400 with a JSON error on the
  endpoint (like `?limit=N` on `GET /api/incidents`) and a
  usage error from the flag — done in 0.80.0.
- [x] Configured default p95 window: `latency_p95_window_hours`
  in the config (or `--latency-p95-default-window-hours HOURS`,
  which wins) sets the lookback window the dashboard's Latency
  p95 alert column, `GET /api/status`, the digest's latency-p95
  section, the live p95 breach alerts, and the static status
  page all read — 24 hours by default — so a short-window view
  is consistent everywhere, not just in the report and the
  endpoint. It is also the fallback window for
  `--latency-p95-report` and for `GET /api/latency-p95` when no
  per-call window is given, and the CSV export carries a
  `window_hours` column. A SIGHUP reload picks up a changed
  window from the next round, with no restart — done in 0.81.0.
- [x] Per-endpoint p95 window: `latency_p95_window_hours` on an
  endpoint (or `--latency-p95-window NAME=HOURS`, which wins)
  sets the lookback window that endpoint's p95 surfaces are
  judged over — the dashboard's percentiles and Latency p95
  alert columns, `GET /api/status`, the digest, the live breach
  alerts, `GET /metrics`, and the static status page — instead
  of the configured default, so a slow endpoint that only
  matters over the last hour can watch the last hour while the
  rest of the estate watches the last day. Every surface
  resolves its window through the same shared
  `endpoint_p95_window_hours` helper, so they can never
  disagree; the snapshot rows carry each endpoint's window, so
  the CSV export and the JSON payload name it per endpoint, and
  the text report and the digest name it on the row when it
  differs from the default. An explicit per-call window
  (`?window_hours=N`, `--latency-p95-window-hours N`) still
  wins over an override. A SIGHUP reload picks up a changed
  override from the next round, with no restart — done in
  0.83.0.
- [x] Per-endpoint p99 alert threshold: `latency_p99_threshold_ms`
  on an endpoint (or `--latency-p99-threshold NAME=MS`, which
  wins) sets the tail latency the endpoint's windowed p99 must
  stay within — the dashboard's new Latency p99 alert column,
  `GET /api/status` (which gains `latency_p99_threshold_ms`,
  `latency_p99_alert`, and `latency_p99_alerted_at` per
  endpoint), the digest's new latency-p99 section, the live
  p99 breach alerts (one webhook per crossing), the
  `healthcheck_latency_p99_alert` gauge in `GET /metrics`
  (whose HELP line names the threshold), and the static status
  page — all threaded through the one shared
  `endpoint_latency_p99_alert` helper, so the surfaces can never
  disagree, and judged over the same window as the p95, so the
  two alert columns can never disagree about the window either.
  A bad threshold — zero, negative, a string, or a bool — is
  rejected at config load and is a usage error from the flag,
  and a SIGHUP reload picks up a changed threshold from the
  next round, with no restart — done in 0.84.0.
- [x] `--latency-p99-report` one-shot report: print every
  endpoint's windowed p99 latency against its
  `latency_p99_threshold_ms` from the persisted history — the
  same text the dashboard's Latency p99 alert column shows
  (`ALERT 2012.3 > 1500 ms`, `p99 210.0 / 1500 ms`,
  `1500 ms (no data)`, `-`), with the endpoint's threshold
  named — from the same shared `latency_p99_snapshot` the
  dashboard and the digest read, so the report can never
  disagree with them. The same shape as `--latency-p95-report`
  (with `--latency-p99-out PATH` to write it to a file, and
  `--latency-p99-window-hours N` to look back N hours instead
  of the configured default window — an explicit per-call
  window wins over a per-endpoint override too), so an operator
  can see the whole tail-latency estate at a glance without
  opening the dashboard. Alerting first, worst overage first,
  with a summary line counting alerting, within threshold, no
  data, and no threshold. `--latency-p99-format csv` / `json`
  exports the same rows as CSV or JSON instead (the CSV adds
  the window, the p99, threshold, and overage as numbers; the
  JSON adds the full snapshot rows plus the summary counts) —
  done in 0.85.0.
- [x] Latency-p99 report over HTTP (`GET /api/latency-p99` on
  the dashboard server): the p99 twin of `GET /api/latency-p95`
  — the same windowed p99 report as JSON (the generation time,
  one object per endpoint with p99, threshold, alert, and the
  dashboard's text, and the summary counts), served live from
  the persisted history, so a script can poll the p99 state
  instead of re-running the export. `?endpoint=NAME` filters to
  one endpoint, and an unknown name is a 400 with a JSON error,
  like the p95 endpoint's. `?window_hours=N` looks back N hours
  instead of the configured default window — the same window
  the p95 is judged over, so the two endpoints can never
  disagree about the window — and an explicit per-call window
  wins over a per-endpoint override too, like the p95 endpoint's.
  A bad window is a 400 with a JSON error. It reuses the
  export's payload builder, so the endpoint and
  `--latency-p99-format json` can never disagree — done in
  0.86.0.
- [x] Downtime over HTTP (`GET /api/downtime` on the dashboard
  server): the same rolling-window downtime figures
  `--downtime-report` prints as text — per endpoint, plus a
  total across endpoints — as JSON, served live from the
  persisted history, so a script can poll the outage load
  instead of re-running the export. `?endpoint=NAME` filters to
  one endpoint, and an unknown name is a 400 with a JSON error,
  like `GET /api/incidents`; the total then sums only the rows
  served. It reuses the same `downtime_snapshot` the text
  report builds on, so the endpoint and the report can never
  disagree — done in 0.87.0.
- [x] Cert expiry over HTTP (`GET /api/cert-expiry` on the
  dashboard server): the same certificate-expiry figures
  `--cert-expiry-report` prints as text — per endpoint, plus
  the summary counts of expired, expiring soon, ok, and unknown
  — as JSON, served live from the persisted history, so a script
  can poll the cert estate instead of re-running the export.
  `?endpoint=NAME` filters to one endpoint, and an unknown name
  is a 400 with a JSON error, like `GET /api/incidents`; the
  summary then counts only the rows served. It reuses the same
  `cert_expiry_snapshot` the text report builds on, so the
  endpoint and the report can never disagree — done in 0.88.0.
- [x] CSV/JSON export for `--cert-expiry-report`: the same rows
  as the text report — from the same shared
  `cert_expiry_snapshot` the dashboard and the live endpoint
  read, so the export can never disagree with them — as CSV
  (`--cert-expiry-format csv`: one row per endpoint, with the
  expiry epoch and days remaining as numbers, the expiry empty
  when no certificate was ever seen) or JSON
  (`--cert-expiry-format json`: the full snapshot rows plus the
  summary counts, the same payload `GET /api/cert-expiry`
  serves), so the report can go into a spreadsheet or a script
  — done in 0.89.0.
- [x] CSV/JSON export for `--downtime-report`: the same rows
  as the text report — from the same shared
  `downtime_snapshot` the live endpoint reads, so the export can
  never disagree with it — as CSV (`--downtime-format csv`: one
  row per endpoint plus a Total row, with the downtime per
  window as numbers in seconds) or JSON (`--downtime-format
  json`: the full snapshot rows plus the total, the same payload
  `GET /api/downtime` serves), so the outage load can go into a
  spreadsheet or a script — done in 0.90.0.
- [x] CSV/JSON export for `--uptime-report`: the same rows
  as the text report — from the same shared
  `uptime_snapshot` the live endpoint reads, so the export can
  never disagree with it — as CSV (`--uptime-format csv`: one
  row per endpoint, with the uptime % and downtime per window as
  numbers, plus the SLA target, the 30-day verdict, and the
  shortfall) or JSON (`--uptime-format json`: the full snapshot
  rows, the same payload `GET /api/uptime` serves), so the
  uptime summary can go into a spreadsheet or a script — done in
  0.91.0.
- [x] `?endpoint=NAME` filter for `GET /api/uptime`: the same
  rolling-window uptime summary as JSON, filtered to one
  endpoint, so a script can poll one endpoint's uptime instead
  of the whole estate. An unknown name is a 400 with a JSON
  error, like `GET /api/downtime` and `GET /api/cert-expiry`.
  It reuses the shared `uptime_report_payload` the JSON export
  reads, so the endpoint, the CLI export, the text report, and
  the dashboard can never disagree — done in 0.92.0.
- [x] `--endpoint NAME` filter for the one-shot
  `--uptime-report`: the same rolling-window uptime summary
  as text, CSV, or JSON, filtered to one endpoint, so a
  script or an operator can scope the report to one endpoint
  the same way the live endpoint now can. An unknown name is
  a usage error (exit 2) naming the name, like `--incidents`.
  It scopes the shared `uptime_snapshot` the report builds
  on, so the text report, the CSV, and the JSON — built on
  the shared `uptime_report_payload` — all agree with each
  other and with the filtered live endpoint — done in 0.93.0.
- [x] `--endpoint NAME` filter for the one-shot
  `--downtime-report`: the same rolling-window downtime
  figures as text, CSV, or JSON, filtered to one endpoint,
  so a script or an operator can scope the report to one
  endpoint the same way the live endpoint now can. An unknown
  name is a usage error (exit 2) naming the name, like
  `--incidents`. It scopes the shared `downtime_snapshot`
  the report builds on, so the text report, the CSV, and the
  JSON — built on the shared `downtime_report_payload` — all
  agree with each other and with the filtered live endpoint,
  and the Total row sums only the rows actually served —
  done in 0.94.0.
- [x] `--endpoint NAME` filter for the one-shot
  `--cert-expiry-report`: the same certificate-expiry
  figures as text, CSV, or JSON, filtered to one endpoint,
  so a script or an operator can scope the report to one
  endpoint the same way the live endpoint now can. An unknown
  name is a usage error (exit 2) naming the name, like
  `--incidents`. It scopes the shared `cert_expiry_snapshot`
  the report builds on, so the text report, the CSV, and the
  JSON — built on the shared `cert_expiry_report_payload` — all
  agree with each other and with the filtered live endpoint,
  and the summary counts only the rows actually served —
  done in 0.95.0.
- [x] `--endpoint NAME` filter for the one-shot
  `--latency-p95-report`: the same windowed p95 figures as
  text, CSV, or JSON, filtered to one endpoint, so a script
  or an operator can scope the report to one endpoint the
  same way the live endpoint now can. An unknown name is a
  usage error (exit 2) naming the name, like `--incidents`.
  It scopes the shared `latency_p95_snapshot` the report
  builds on, so the text report, the CSV, and the JSON —
  built on the shared `latency_p95_report_payload` — all
  agree with each other and with the filtered live endpoint,
  and the summary counts only the rows actually served —
  done in 0.96.0.
- [x] `--endpoint NAME` filter for the one-shot
  `--latency-p99-report`: the same windowed p99 figures as
  text, CSV, or JSON, filtered to one endpoint, so a script
  or an operator can scope the report to one endpoint the
  same way the live endpoint now can. An unknown name is a
  usage error (exit 2) naming the name, like `--incidents`.
  It scopes the shared `latency_p99_snapshot` the report
  builds on, so the text report, the CSV, and the JSON —
  built on the shared `latency_p99_report_payload` — all
  agree with each other and with the filtered live endpoint,
  and the summary counts only the rows actually served —
  done in 0.97.0.
- [x] `GET /healthz` liveness endpoint: the dashboard server
  answers 200 with a small JSON payload — `status`, the running
  `version`, `started_at`, `uptime_seconds`, and the number of
  `endpoints` watched — while the monitor process is alive,
  whatever the monitored endpoints' state, so a supervisor, a
  load balancer, or a second monitor can probe the monitor
  itself — done in 0.98.0.
- [x] `--version` flag: print `healthcheck <version>` and exit 0,
  without reading a config file, starting the monitor, or running
  any report, so a deploy script can ask the installed healthcheck
  what version it is — done in 0.99.0.
- [x] `GET /readyz` readiness endpoint: the dashboard server
  answers 200 once the checker loop has completed at least one
  check cycle since the monitor started — every configured
  endpoint has a check recorded — and 503 before that, with the
  endpoints still waiting named, so a supervisor can tell a
  wedged checker loop from a live one, the one thing
  `GET /healthz` cannot say — done in 0.100.0.
- [x] Staleness-aware readiness: `GET /readyz` also goes
  not-ready when no check has completed recently (no check
  within three times the longest check interval), so a checker
  loop that wedges after its first cycle is detected too, not
  only one that never ran at all — done in 0.101.0.
- [x] One-shot readiness check: `--readyz` prints the same
  readiness payload `GET /readyz` serves and exits 0 when the
  monitor is ready, 1 when it is not, so a deploy script or CI
  can probe readiness without starting the monitor or scraping
  the dashboard — done in 0.102.0.
- [x] One-shot liveness check: `--healthz` prints the same
  liveness payload `GET /healthz` serves and exits 0 when the
  status is ok, 1 when it is not, so a deploy script or CI can
  ask for the liveness payload without starting the monitor or
  scraping the dashboard — done in 0.103.0.
- [x] One-shot status check: `--status` prints the same full
  status payload `GET /api/status` serves and exits 0 when every
  endpoint is UP or in MAINTENANCE, 1 when any is DOWN, SKIPPED,
  or UNKNOWN, so a script can read the full status without
  starting the monitor or scraping the dashboard — done in
  0.104.0.
- [x] `--endpoint NAME` scoping for `--status`: only that
  endpoint's row is printed and the exit code judges only that
  endpoint, the way the reports already scope; an unknown name
  is a usage error (exit 2) — done in 0.105.0.
- [x] `?endpoint=NAME` filtering for `GET /api/status`: only
  that endpoint's row is served, the live twin of
  `--status --endpoint NAME`; an unknown name is a 400 with a
  JSON error, like the other `/api/*` reports — done in
  0.106.0.
- [x] `?endpoint=NAME` filtering for `GET /api/sla`: only
  that endpoint's row is served and the breaches list names
  only it, so the live API scopes uniformly; an unknown name
  is a 400 with a JSON error — done in 0.107.0.
- [x] `--endpoint NAME` scoping for `--sla-report`: text,
  CSV, and JSON show only that endpoint and the breaches list
  names only it, the CLI twin of `GET /api/sla?endpoint=NAME`;
  an unknown name is a usage error (exit 2) — done in 0.108.0.
- [x] `--endpoint NAME` scoping for `--sla-alert`: only the
  named endpoint is evaluated, so a cron job can page for one
  service without alerting on the rest of the estate; an
  unknown name is a usage error (exit 2) — done in 0.109.0.
- [x] `--endpoint NAME` scoping for `--latency-p95-alert`:
  only the named endpoint is evaluated, so a cron job can page
  for one service without alerting on the rest of the estate;
  an unknown name is a usage error (exit 2) — done in 0.110.0.
- [x] `--endpoint NAME` scoping for `--latency-p99-alert`:
  only the named endpoint is evaluated, so a cron job can page
  for one service without alerting on the rest of the estate;
  an unknown name is a usage error (exit 2) — done in 0.111.0.
- [x] `--endpoint NAME` scoping for `--cert-expiry-alert`:
  only the named endpoint is evaluated, so a cron job can page
  for one service without alerting on the rest of the estate;
  an unknown name is a usage error (exit 2) — done in 0.112.0.
- [x] `--endpoint NAME` scoping for `--readyz`: only the named
  endpoint is judged — pending state, newest check, and a
  staleness window from its own interval — and the exit code
  judges only it, the probe twin of the report scoping; an
  unknown name is a usage error (exit 2) — done in 0.113.0.
- [x] `?endpoint=NAME` filtering for `GET /readyz`: only the
  named endpoint is judged and the status code judges only it,
  the live twin of `--readyz --endpoint NAME`; an unknown name
  is a 400 with a JSON error, like the `/api/*` reports — done
  in 0.114.0.
- [x] `?endpoint=NAME` filtering for `GET /metrics`: only the
  named endpoint's series are served, so a per-service
  Prometheus job can scrape just its own service; an unknown
  name is a 400 with a JSON error, like the `/api/*` reports —
  done in 0.115.0.
- [x] `?endpoint=NAME` filtering for the dashboard `GET /`:
  only the named endpoint's row and recent incidents are
  rendered, so a per-service bookmark shows one service; an
  unknown name is a 400 with a JSON error, like the `/api/*`
  reports — done in 0.116.0.
- [x] `healthcheck_latency_p95_alert` gauge in `GET /metrics`:
  1 when an endpoint's windowed p95 exceeds its
  `latency_p95_threshold_ms`, 0 when inside it, omitted with no
  threshold or no data — the p95 twin of the p99 alert gauge, so
  a Prometheus rule can watch both latency alerts — done in
  0.117.0.
- [x] `healthcheck_sla_breach` gauge in `GET /metrics`: 1 when
  an endpoint is below its `sla_target` in the current calendar
  month, 0 when it meets it, omitted with no target or no
  counted checks this month — the SLA twin of the latency alert
  gauges, so a Prometheus rule can watch the monthly breach the
  dashboard and `GET /api/status` show — done in 0.118.0.
- [x] `healthcheck_cert_expiry_warning` gauge in `GET /metrics`:
  1 when an endpoint's TLS certificate expires within its
  `cert_expiry_warn_days` window (30 by default; expired counts),
  0 when outside it, omitted with no recorded expiry — the
  boolean twin of the `healthcheck_cert_expiry_days` countdown,
  so a Prometheus rule can watch the warning state the dashboard
  and `GET /api/status` show without re-deriving each endpoint's
  window — done in 0.119.0.
- [x] `healthcheck_cert_expiry_warn_days` gauge in `GET /metrics`:
  each endpoint's `cert_expiry_warn_days` window (30 by default),
  omitted with no recorded expiry — the threshold twin of the
  warning gauge, so a scrape can see which window the warning
  state was judged against instead of assuming the default —
  done in 0.120.0.
- [x] `healthcheck_maintenance` gauge in `GET /metrics`: 1 when
  an endpoint's latest recorded round was a maintenance window,
  0 when it was up, down, or skipped, omitted when never
  checked — so a scrape can tell a deliberately paused endpoint
  (whose `healthcheck_up` series is omitted) from a skipped one
  or from no data — done in 0.121.0.
- [x] `healthcheck_skipped` gauge in `GET /metrics`: 1 when an
  endpoint's latest recorded round was skipped because its
  `depends_on` dependency was not UP, 0 when it was up, down, or
  maintenance, omitted when never checked — so a scrape can tell
  an endpoint blocked on a dependency (whose `healthcheck_up`
  series is omitted) from a paused one or from no data, and a
  rule can alert on the dependency instead of every dependent —
  done in 0.122.0.
- [x] `healthcheck_unconfirmed` gauge in `GET /metrics`: 1 when
  an endpoint's latest recorded round was a failed check below
  the flap threshold, 0 when it was up, confirmed down, skipped,
  or maintenance, omitted when never checked — so a scrape can
  see an endpoint accumulating unconfirmed failures while
  `healthcheck_up` still reads 1 — done in 0.123.0.
- [x] `healthcheck_alert_threshold` gauge in `GET /metrics`:
  each endpoint's effective `alert_threshold` (its own value
  when set, else the flap threshold, 3 by default), always
  present — the threshold twin of the consecutive-failures
  gauge, so a rule can compare the streak against it instead
  of hardcoding a copy of the config — done in 0.124.0.
- [x] `healthcheck_latency_p95_threshold_ms` gauge in
  `GET /metrics`: each endpoint's configured
  `latency_p95_threshold_ms`, omitted with no threshold but
  present even with no data in the window — the threshold twin
  of the p95 alert gauge, so a rule can compare the windowed
  p95 against it instead of hardcoding a copy of the config —
  done in 0.125.0.
- [x] `healthcheck_latency_p99_threshold_ms` gauge in
  `GET /metrics`: each endpoint's configured
  `latency_p99_threshold_ms`, omitted with no threshold but
  present even with no data in the window — the threshold twin
  of the p99 alert gauge, so a rule can compare the windowed
  p99 against it instead of hardcoding a copy of the config —
  done in 0.126.0.
- [x] `healthcheck_latency_p95_window_hours` gauge in
  `GET /metrics`: each endpoint's effective latency window
  (its own `latency_p95_window_hours`, else the configured
  default, 24 by default), always present — so a scrape can
  see which window the latency summary and both latency
  alerts are judged over instead of assuming the default —
  done in 0.127.0.
- [x] `healthcheck_sla_target` gauge in `GET /metrics`: each
  endpoint's configured `sla_target` percentage, omitted
  with no target but present even with no counted checks
  this month — the target twin of the SLA breach gauge, so
  a rule can compare the month's uptime against it instead
  of hardcoding a copy of the config — done in 0.128.0.
- [x] `healthcheck_max_latency_ms` gauge in `GET /metrics`:
  each endpoint's configured `max_latency_ms` latency
  budget, omitted with no budget but present even with no
  recorded latencies — so a rule can compare a latency
  series against the per-check budget instead of hardcoding
  a copy of the config — done in 0.129.0.
- [x] `healthcheck_alert_cooldown_seconds` gauge in
  `GET /metrics`: each endpoint's configured
  `alert_cooldown_s` re-page cooldown, omitted with no
  cooldown but present even with no checks recorded — so a
  scrape can see the re-page cadence in force instead of
  hardcoding a copy of the config — done in 0.130.0.
- [x] `healthcheck_check_interval_seconds` gauge in
  `GET /metrics`: each endpoint's own configured
  `check_interval_s`, omitted when it uses the global
  interval but present even with no checks recorded — so a
  scrape can see which endpoints run off-cadence and how
  often instead of hardcoding a copy of the config — done
  in 0.131.0.
- [x] `healthcheck_expect_status` gauge in `GET /metrics`:
  each endpoint's configured `expect_status`, omitted when
  it accepts any 2xx/3xx (and for TCP endpoints) but present
  even with no checks recorded — so a scrape can see which
  endpoints assert on an exact HTTP code instead of
  hardcoding a copy of the config — done in 0.132.0.
- [x] `healthcheck_status_code` gauge in `GET /metrics`:
  the actual HTTP code the most recent check returned,
  omitted when the latest entry carries no code (never
  checked, TCP, no response, skipped / maintenance) — so a
  rule can compare actual against `healthcheck_expect_status`
  in Prometheus alone — done in 0.133.0.
- [x] `healthcheck_retries_total` counter in `GET /metrics`:
  total retries spent across the recorded history, always
  present even at 0 — so a flapping endpoint's recovered
  blips stay visible to a scrape and a rule can `rate()` it
  — done in 0.134.0.
- [x] `healthcheck_last_checked_timestamp_seconds` gauge in
  `GET /metrics`: epoch seconds of the most recent recorded
  round, omitted only when never checked — so a rule can
  alert on a stale monitor that stopped checking while its
  last reading still shows UP — done in 0.135.0.
- [x] `healthcheck_retries` gauge in `GET /metrics`: retries
  spent on the most recent recorded check, omitted only when
  never checked — so a scrape can see whether the latest
  check only passed on its retry — done in 0.136.0.
- [x] `healthcheck_retry_on_failure` gauge in `GET /metrics`:
  whether retries are enabled for the endpoint (effective
  `retry_on_failure`, always present) — so a scrape can tell
  a clean `healthcheck_retries` 0 from a disabled one — done
  in 0.137.0.
- [x] `healthcheck_depends_on` info-style gauge in
  `GET /metrics`: 1 with a `depends_on` label naming the
  endpoint that must be UP for this one to be checked,
  omitted when none is declared but present even with no
  checks recorded — so a scrape seeing `healthcheck_skipped`
  1 can tell which dependency to blame — done in 0.138.0.
- [x] `healthcheck_method` info-style gauge in
  `GET /metrics`: 1 with a `method` label naming the HTTP
  method the endpoint is checked with, omitted when none
  is configured (default GET, and TCP endpoints) but
  present even with no checks recorded — so a scrape can
  tell a HEAD check from a GET one — done in 0.139.0.
- [x] `healthcheck_headers` info-style gauge in
  `GET /metrics`: 1 per extra request header an endpoint
  sends, with a `header` label naming it (names only,
  never values), omitted when it sends none but present
  even with no checks recorded — so a scrape can tell an
  authenticated check from a bare one — done in 0.140.0.
- [x] `healthcheck_type` info-style gauge in
  `GET /metrics`: 1 with a `type` label naming how an
  endpoint is checked (`http` or `tcp`, defaulting to
  `http` when unset, omitted for an unknown type), present
  even with no checks recorded — so a scrape can tell a
  bare TCP connect from an HTTP check — done in 0.141.0.
- [x] `healthcheck_maintenance_windows` gauge in
  `GET /metrics`: how many maintenance windows an endpoint
  declares (count only, never the days or times), always
  present including a true 0 — so a scrape can tell an
  endpoint with a weekly window from one with none — done
  in 0.142.0.
- [x] `healthcheck_webhook` gauge in `GET /metrics`:
  whether an endpoint declares its own `webhook` URL
  (presence only, never the URL, host, path, or token),
  always present including a true 0 — so a scrape can tell
  where an endpoint's alerts are routed — done in 0.143.0.
- [x] `healthcheck_expect_body` gauge in `GET /metrics`:
  whether an endpoint asserts on its response body
  (`expect_body` substring or `expect_body_regex` pattern;
  presence only, never the substring or pattern), always
  present including a true 0 — so a scrape can tell a
  body-checked endpoint from a status-only one — done in
  0.144.0.
- [x] `healthcheck_down_since_timestamp_seconds` gauge in
  `GET /metrics`: epoch seconds when an endpoint's current
  outage began (first failed check in the current run,
  unconfirmed included), omitted when not down — so a scrape
  can age an outage from its start timestamp — done in
  0.145.0.
- [x] `healthcheck_cert_expiry_timestamp_seconds` gauge in
  `GET /metrics`: epoch seconds when an endpoint's TLS
  certificate expires, omitted when no expiry was recorded —
  so a scrape can alert on an absolute expiry date — done in
  0.146.0.
- [x] `healthcheck_sla_shortfall_pct` gauge in `GET /metrics`:
  percentage points an endpoint's uptime this calendar month
  fell short of its `sla_target`, present only while
  breaching, omitted when met, untargeted, or no data — so a
  scrape can size an SLA breach, not just see it — done in
  0.147.0.
- [x] `healthcheck_sla_uptime_pct` gauge in `GET /metrics`:
  an endpoint's uptime percentage in the current calendar
  month to date, present whenever the month holds counted
  checks (target or not), omitted on no data — so a scrape
  can graph month-to-date uptime against
  `healthcheck_sla_target` — done in 0.148.0.
- [x] `healthcheck_sla_checks` gauge in `GET /metrics`: how
  many counted checks the current calendar month's uptime
  percentage is based on, always present (0 with no counted
  checks yet, target or not) — so a scrape can tell a thin
  early-month reading from a settled one — done in 0.149.0.
- [x] `healthcheck_sla_failed_checks` gauge in
  `GET /metrics`: how many of this calendar month's counted
  checks failed, always present (0 when none failed yet,
  target or not) — so a scrape can size the month's
  failures directly instead of back-solving from the
  rounded uptime percentage — done in 0.150.0.
- [x] `healthcheck_sla_incidents` gauge in `GET /metrics`:
  how many confirmed outages overlapped this calendar
  month, always present (0 when none yet, target or not)
  — so a scrape can tell one long outage from many short
  ones this month — done in 0.151.0.
- [x] `healthcheck_sla_downtime_seconds` gauge in
  `GET /metrics`: how much confirmed outage time fell
  inside this calendar month, always present (0 when
  none yet, target or not) — so a scrape can size this
  month's downtime directly — done in 0.152.0.
- [x] `healthcheck_sla_latency_p50_ms` gauge in
  `GET /metrics`: this calendar month's median check
  latency, present whenever a check ran this month
  (target or not), omitted when none ran — so a scrape
  can graph month-to-date latency on the window the SLA
  is judged on — done in 0.153.0.
- [x] `healthcheck_sla_latency_p95_ms` gauge in
  `GET /metrics`: this calendar month's p95 check
  latency, present whenever a check ran this month
  (target or not), omitted when none ran — so a scrape
  can graph month-to-date tail latency on the window
  the SLA is judged on — done in 0.154.0.
- [x] `healthcheck_sla_latency_p99_ms` gauge in
  `GET /metrics`: this calendar month's p99 check
  latency, present whenever a check ran this month
  (target or not), omitted when none ran — so a scrape
  can graph month-to-date extreme tail latency on the
  window the SLA is judged on — done in 0.155.0.
- [x] `healthcheck_sla_latency_checks` gauge in
  `GET /metrics`: how many latency readings this calendar
  month's p50/p95/p99 are based on, always present (0 when
  none ran, target or not) — so a scrape can tell a p99
  backed by 10,000 checks from the slowest of three — done
  in 0.156.0.
- [x] `latency_checks` column in the `--sla-format csv`
  export: how many latency readings the month's
  p50/p95/p99 are based on, right after the percentile
  columns — the count the JSON export and the
  `healthcheck_sla_latency_checks` gauge already carry,
  0 when no check ran in the month — so a spreadsheet
  can weight or filter the percentiles by sample size —
  done in 0.157.0.
- [x] Sample-size count on the latency-p95 report: `checks`
  on each snapshot row (so the JSON export, `GET
  /api/latency-p95`, and the digest carry it) and a `checks`
  column in the `--latency-p95-format csv` export, right
  after `p95_ms` — how many latency readings the windowed
  p95 is based on, 0 when none ran in the window — so a p95
  from three checks no longer reads like one from three
  thousand — done in 0.158.0.
- [x] Sample-size count on the latency-p99 report: `checks`
  on each snapshot row (so the JSON export, `GET
  /api/latency-p99`, and the digest carry it) and a `checks`
  column in the `--latency-p99-format csv` export, right
  after `p99_ms` — how many latency readings the windowed
  p99 is based on, 0 when none ran in the window — so a p99
  from three checks no longer reads like one from three
  thousand — done in 0.159.0.
- [x] `healthcheck_latency_p95_checks` gauge in
  `GET /metrics`: how many latency readings the windowed
  p95 is based on, always present (0 when none ran in the
  window, threshold or not) — so a scrape can weight the
  p95 alert by sample size — done in 0.160.0.
- [x] `healthcheck_latency_p99_checks` gauge in
  `GET /metrics`: how many latency readings the windowed
  p99 is based on, always present (0 when none ran in the
  window, threshold or not) — so a scrape can weight the
  tail alert by sample size — done in 0.161.0.
- [x] Sample-size count in the latency-p95/p99 text reports:
  each plain-text row ends in `(N checks)` — the snapshot
  row's own `checks`, the same count the CSV, JSON, digest,
  and both gauges carry, present threshold or not and 0 when
  none ran in the window — so a terminal reader can weight
  the percentile figure too — done in 0.162.0.
- [x] Sample-size count in the dashboard / static-page Latency
  p95/p99 alert columns: each cell ends in `(N checks)` — the
  alert state's own `checks`, through the same note the text
  reports use, `(0 checks)` on a no-data cell and a bare `-`
  when no threshold means no figure is shown — so a browser
  reader can weight the figure too, the last surface showing
  a percentile without its sample size — done in 0.163.0.
- [x] Sample-size count in the dashboard / static-page Latency
  p50 / p95 / p99 percentiles column: each cell ends in
  `(N checks)` — the summary's own `count`, through the same
  note the alert columns use, a bare `-` when no check ran in
  the window and bare figures for a remote source, whose
  snapshot carries no count — so a no-threshold endpoint's
  percentiles can be weighted from the page too — done in
  0.164.0.
- [x] Sample-size count in `GET /api/status` beside
  `latency_percentiles`: `latency_percentiles_checks`, the
  summary's own `count` over the same window, 0 when none ran
  in the window — so a script can weight the percentiles, and
  a remote status-page source scraping the payload shows the
  count in its percentiles column too (bare for an older
  snapshot that carries none) — done in 0.165.0.
- [x] Sample-size counts in `GET /api/status` beside the
  latency alert fields: `latency_p95_checks` and
  `latency_p99_checks`, each alert state's own `checks` over
  the same per-endpoint window, 0 when none ran in the window
  and present threshold or not — so a script can weight the
  alert booleans the same way it weights the percentiles —
  done in 0.166.0.
- [x] Integer tcp `port` (1–65535) at config load: the
  hardening 0.188.0 named next. Only the port's presence was
  checked, so a malformed port — zero, negative, above 65535,
  a float (including the `Infinity`/`NaN` literals Python's
  json parses), a string, a bool or `null` — loaded verbatim
  and surfaced only as a failed connect on every round: the
  endpoint sat DOWN and paged forever for a config typo,
  indistinguishable from the service actually being down. It
  is now an integer between 1 and 65535, like the global
  `history` before it; a bad one refuses startup, and a
  SIGHUP reload carrying one keeps the running config — done
  in 0.189.0.
- [x] Positive-integer global `history` at config load: the
  hardening 0.187.0 named next. The history bound was not
  validated at all — `null` handed each endpoint's deque
  `maxlen=None`, silently unbounded instead of the default
  100, zero discarded every check as it was recorded, `true`
  kept exactly one, and a float (including the
  `Infinity`/`NaN` literals Python's json parses), a string
  or a negative only failed later, when the first check was
  recorded, as a bare TypeError/ValueError from deque. It is
  now a positive integer when present, like the global
  `interval_seconds` before it; an absent setting still takes
  the default, a bad one refuses startup, and a SIGHUP reload
  carrying one keeps the running config — done in 0.188.0.
- [x] Finite/positive global `interval_seconds` at config
  load: the hardening 0.186.0 named next. The global interval
  was not validated at all — Python's json parses the
  `Infinity`/`NaN` literals, Infinity passes a positive check
  while NaN passes every comparison, so either loaded verbatim
  as an interval the scheduler could never sleep until (and a
  zero, negative, string, bool or `null` loaded just as
  freely, `null` handing the scheduler `None` instead of the
  default 30). It is now finite and positive when present,
  like the per-endpoint `check_interval_s` before it; an absent
  setting still takes the default, a bad one refuses startup,
  and a SIGHUP reload carrying one keeps the running config —
  done in 0.187.0.
- [x] Finite/positive `--check-interval` / `--max-latency`
  flag parsers and config-load validators: each requires a
  finite positive value, like the per-state numeric settings
  before them — they were only checked positive, and
  `float()` parses `inf`/`Infinity`/`nan` (an overflowing
  `1e999` becomes inf too) while Python's json parses the
  `Infinity`/`NaN` literals, Infinity passes a positive check
  while NaN passes every comparison, so both loaded verbatim
  from the command line or the config file; a non-finite
  interval or budget now refuses startup, exactly as a
  zero/negative one already did — done in 0.186.0.
- [x] Finite/positive CLI flag parsers for the per-state
  numeric settings: `--latency-p95-threshold`,
  `--latency-p99-threshold` and `--alert-cooldown` each
  require a finite positive value, like their config-load
  validators before them — they were only checked positive,
  and `float()` parses `inf`/`Infinity`/`nan` (an overflowing
  `1e999` becomes inf too), Infinity passes a positive check
  while NaN passes every comparison, so both loaded verbatim
  from the command line; a non-finite flag value now refuses
  startup, exactly as a zero/negative one already did —
  done in 0.185.0.
- [x] Validated config-load of the per-state numeric
  settings: the latency p95/p99 thresholds, the cert-expiry
  warning window and the re-page cooldown (per-endpoint and
  global) are each finite and positive at config load, like
  their remote read-back before them — they were only checked
  positive, and Infinity passes a positive check while NaN
  passes every comparison, so both loaded verbatim from a
  config Python's json parses; a non-finite setting now
  refuses startup, exactly as a zero/negative one already
  did — done in 0.184.0.
- [x] Validated remote read-back of the per-state numeric
  settings: the latency p95/p99 thresholds, the cert-expiry
  warning window and the re-page cooldown are each finite
  and positive on read-back, like the per-state stamps
  before them — they were only checked positive, and
  Infinity passes a positive check while NaN passes every
  comparison, so both read back verbatim; a non-finite
  setting now reports no state for its column, exactly as
  a zero/negative one already did — done in 0.183.0.
- [x] Validated remote read-back of the per-state stamps:
  the latency p95/p99, cert-expiry and SLA-breach
  alerted-at times, the cert expiry itself, the outage
  start (`down_since`) and the last-paged time are each a
  finite, positive epoch second on read-back, like
  `last_checked_at` / `generated_at` before them — they
  were only checked positive, and Infinity passes a
  positive check while NaN passes every comparison, so
  both read back verbatim (an infinite SLA alerted-at
  crashed the month check); a non-finite stamp now
  reports no state for its column, exactly as a
  zero/negative one already did — done in 0.182.0.
- [x] Validated remote read-back of the timestamps:
  `ApiStatusHistory` validates the scraped per-endpoint
  `last_checked_at` and the snapshot's `generated_at`
  (finite, positive epoch seconds, no bools) at load, like
  the uptime/latency figures before them — a non-finite
  figure (Python's json parses `Infinity`/`NaN`) or a
  zero/negative time is not a snapshot the generating
  instance emitted, so the source is rejected whole and
  renders empty instead of backing the checked-at fallback
  or the SLA month with an impossible stamp; explicit
  `null` and an older snapshot without the fields still
  pass — done in 0.181.0.
- [x] Validated remote read-back of the uptime / latency
  figures: `ApiStatusHistory` validates the scraped
  `uptime_pct` / `uptime_24h_pct` / `uptime_7d_pct` /
  `uptime_30d_pct` (finite percentages in [0, 100]) and
  `latency_ms` (finite, non-negative) at load, like their
  types always were — a bool, a non-finite figure (Python's
  json parses `Infinity`/`NaN`), 101% uptime or a negative
  latency is not a snapshot the generating instance emitted,
  so the source is rejected whole and renders empty instead
  of showing or re-serving the impossible figure; explicit
  `null` (no data yet) and an older snapshot without the
  fields still pass — done in 0.180.0.
- [x] Validated remote read-back of the latency percentiles:
  `ApiStatusHistory.latency_percentiles` validates the
  scraped dict's shape — exactly `{"p50", "p95", "p99"}`,
  finite non-negative numbers, p50 <= p95 <= p99 as
  nearest-rank percentiles of one sample always are — so a
  malformed dict reports no figures (the column stays `-`, a
  re-served row reports `null`, and no p95/p99 alert state is
  judged from it) instead of crashing the column's
  formatting or being re-served verbatim; an explicit `null`
  and an older snapshot without the field still read as no
  figures — done in 0.179.0.
- [x] Remote read-back of the latency window:
  `ApiStatusHistory` reads `latency_p95_window_hours` back,
  so a re-served `GET /api/status` row, the latency p95/p99
  snapshot rows and the `healthcheck_latency_p95_window_hours`
  gauge keep the window a remote endpoint's percentiles and
  alerts were judged over instead of the local default; an
  older snapshot without the field, or a malformed one (null,
  a bool, a string, a non-positive or non-finite number —
  the generating instance always emits the effective window
  as a positive number), falls back to that default, a
  caller naming its own per-endpoint window wins over the
  reported one, and an explicit per-call window still wins
  over both. This completes the read-back set: every field
  `GET /api/status` reports is now read back or derived from
  fields that are — done in 0.178.0.
- [x] Remote read-back of the last error:
  `ApiStatusHistory` reads `last_error` back, so a remote
  source's Last error column renders like a local
  endpoint's — the error string of its most recent failed
  check, staying after a later success — and a re-served
  `GET /api/status` row keeps the error it was scraped
  with; an older snapshot without the field, or a malformed
  or self-contradictory one (a non-string error, an error
  beside a never-checked UNKNOWN, or no error beside a DOWN
  status, a readable fail streak, or reported incidents),
  stays `-`, an explicit `null` is a reported state (never
  failed), and a SKIPPED / MAINTENANCE endpoint may carry an
  older error, since those rounds neither set nor clear it
  — done in 0.177.0.
- [x] Remote read-back of the downtime / incident
  aggregates: `ApiStatusHistory` reads
  `downtime_24h_seconds` / `downtime_7d_seconds` /
  `downtime_30d_seconds` / `recent_incidents` /
  `duration_histogram` back, so a remote source's Downtime
  column and recent-incidents list render like a local
  endpoint's — `40m 0s`, the outages with their histogram —
  and a re-served `GET /api/status` row and the downtime
  gauges keep the aggregates they were scraped with; an
  older snapshot without the fields, or a malformed or
  self-contradictory one (downtime outside its window or
  shrinking as the window grows, incidents past the
  payload's cap of 5 or out of order, a histogram that does
  not bucket the incidents beside it, a DOWN status with no
  ongoing incident), stays `-` / no incidents, the figures
  are as reported at scrape time (an ongoing incident does
  not accrue past it), and `healthcheck_incidents_total` is
  exact below the cap and omitted at it — done in 0.176.0.
- [x] Remote read-back of the endpoint `type`:
  `ApiStatusHistory` reads `type` back, so a re-served
  `GET /api/status` row and the `healthcheck_type` gauge keep
  the kind a remote endpoint was scraped with — `tcp` for a
  bare connect check — instead of the `http` a bare endpoint
  with no config defaults to; an older snapshot without the
  field, or a malformed one (anything but `http` / `tcp` /
  `null`), falls back to that same `http` default, an explicit
  `null` is a reported state and stays `null` (gauge omitted),
  a caller naming its own type wins, and HTTP-only fields
  beside a `tcp` kind are dropped by the states that read
  those back, not the kind — done in 0.175.0.
- [x] Remote read-back of the check-policy fields:
  `ApiStatusHistory` reads `retries_total` /
  `retry_on_failure` / `depends_on` / `maintenance_windows`
  back, so a remote source's Depends on / Maintenance cells
  render like a local endpoint's — `db`, `Sat 02:00–04:00` —
  and a re-served row keeps the retries total and effective
  retry setting it was scraped with instead of an invented
  `0` / on; a negative or non-integer total, a non-boolean
  retry setting, a dependency that is not another endpoint in
  the snapshot or that cycles back, a window list config load
  would reject, a total beside a never-checked status, or a
  total smaller than the last check alone spent is
  self-contradictory and stays `-` (unknown total is `null`,
  never an invented 0), a caller naming its own dependency /
  windows / retry setting wins field by field, and the
  retries-total / retry / dependency / window-count gauges
  carry the reported policy too — done in 0.174.0.
- [x] Remote read-back of the check fields:
  `ApiStatusHistory` reads `check_interval_s` /
  `max_latency_ms` / `retries` / `status_code` back, so a
  remote source's Latency budget / Check every / Retries cells
  render like a local endpoint's — `500 ms`, `60 s`, `1` — and
  its HTTP status cell shows the actual code (`expected 204,
  got 204`); a non-positive interval or budget, retries
  outside 0/1, a code outside 100-599, retries or a code
  beside a status no check ran for, or a code beside a `tcp`
  or unknown `type` is self-contradictory and stays `-`
  (unknown retries is never an invented 0), a caller naming
  its own interval or budget wins field by field, and a
  re-served `GET /api/status` row (and the budget / interval /
  status-code / retries gauges) keeps the check settings and
  last result it was scraped with — done in 0.173.0.
- [x] Remote read-back of the HTTP request fields:
  `ApiStatusHistory` reads `method` / `headers` /
  `expect_status` back, so a remote source's Method / Headers
  cells render like a local endpoint's — `HEAD`,
  `Authorization, X-Api-Key` (names only, as the payload
  carries) — and its HTTP status cell shows the expected code
  (`expected 204, got -`; the actual code is a per-check fact
  and is not read back yet); request config beside a `tcp` or
  unknown `type`, a method outside the allowed set, a bad
  header list, or an expected status outside 100-599 is
  self-contradictory and stays `-`, a caller naming its own
  method / headers / expected status wins field by field, and
  a re-served `GET /api/status` row keeps the request config
  it was scraped with — done in 0.172.0.
- [x] Remote read-back of the down-alert fields:
  `ApiStatusHistory` reads `down_since` /
  `consecutive_failures` / `alert_threshold` /
  `alert_cooldown_s` / `last_alerted_at` back, so a remote
  source's Down since / Fail streak / Alert at / Cooldown cells
  render like a local endpoint's — `300 s (re-alert in 3m 0s)`;
  the paged-time field is optional (an older snapshot without
  it shows the cooldown bare), a paged time beside no outage or
  before the outage started is self-contradictory and stays
  unjudged (a still-UP endpoint's unconfirmed failure run reads
  back, as a local one does), a caller naming its own threshold
  or cooldown wins over the reported one while the paged time
  still counts, and a re-served `GET /api/status` row keeps the
  outage start, streak, threshold, cooldown and paged time it
  was scraped with — done in 0.171.0.
- [x] Remote read-back of the SLA breach fields:
  `ApiStatusHistory` reads `sla_target` / `sla_breach` /
  `sla_shortfall_pct` / `sla_breach_alerted_at` back, so a
  remote source's SLA breach cell renders like a local
  endpoint's — `BREACH -9.9pp alerted 12:30`; the alerted-at
  field is optional (an older snapshot without it shows the
  breach bare), the figures are judged only for the snapshot's
  own month, an alerted time beside no target or outside that
  month is self-contradictory and stays `-` (one beside a
  recovered breach still counts, as a local record does), a
  caller naming a different target wins and stays `-` for want
  of monthly records to re-judge, and a re-served
  `GET /api/status` row keeps the target, breach, shortfall
  and time it was scraped with — done in 0.170.0.
- [x] Remote read-back of the cert-expiry fields:
  `ApiStatusHistory` reads `cert_expires_at` /
  `cert_expiry_warn_days` / `cert_expiry_alerted_at` back, so a
  remote source's Cert expires cell renders like a local
  endpoint's — `5d (soon) alerted 06:12`, the reported warning
  window deciding "(soon)"; the window and alerted-at fields
  are optional (an older snapshot without them shows the days
  bare, the window defaulted), an alerted time beside no
  certificate is self-contradictory and stays `-`, a caller
  naming its own window wins for "(soon)" but keeps the
  reported time (the record is per certificate), and a
  re-served `GET /api/status` row keeps the expiry, window and
  time it was scraped with — done in 0.169.0.
- [x] Remote read-back of the latency alerted-at fields:
  `ApiStatusHistory` also reads `latency_p95_alerted_at` /
  `latency_p99_alerted_at` back, so a remote source's firing
  alert cell appends `alerted HH:MM` before the sample size,
  like the live dashboard's; the field is optional (an older
  snapshot without it, or a null, shows the alert bare), a
  fired time beside a non-firing alert is self-contradictory
  and stays `-`, a caller re-judging against its own threshold
  drops the reported time, and a re-served `GET /api/status`
  row keeps the time it was scraped with — done in 0.168.0.
- [x] Remote read-back of the latency alert fields:
  `ApiStatusHistory` reads `latency_p95_threshold_ms` /
  `latency_p95_alert` / `latency_p95_checks` (and the p99
  twins) back out of a scraped `GET /api/status` snapshot, so
  a remote source's Latency p95/p99 alert columns render like
  a local endpoint's — `ALERT 812.3 > 400 ms (3 checks)`,
  `p99 2012.3 / 2500 ms (3 checks)`, `400 ms (no data)
  (0 checks)` — instead of a bare `-` for want of endpoint
  config; an older snapshot without the fields, or a malformed
  or self-contradictory one, stays `-` — done in 0.167.0.

## Changelog

- **0.192.0** — http `url` validated at config load: the
  hardening 0.191.0 named next. Only the URL's presence was
  checked before, so a malformed URL — a bare host with no
  scheme, a non-http scheme, no host, a non-numeric or
  out-of-range port, whitespace or control characters, a
  number, a bool or `null` — loaded verbatim and surfaced
  only as a failed request on every round: the endpoint sat
  DOWN and paged forever for what is really a config typo,
  indistinguishable from the service actually being down.
  The URL must now be an absolute `http://` or `https://`
  URL with a valid hostname or IP address (the same syntax
  rules as a tcp endpoint's `host`, IPv6 bracketed as URLs
  require) and, when given, a port between 1 and 65535 —
  syntax only, no DNS lookup or request at load, so a name
  that does not resolve yet still loads and reports DOWN.
  A malformed setting refuses startup rather than running
  degraded, and a SIGHUP reload carrying one keeps the
  running config. Honest limits: an endpoint's `name` and
  `type` are still only checked for presence — an unknown
  `type` loads and only fails when its check is dispatched
  — the next hardening step.

- **0.191.0** — tcp `host` validated at config load: the
  hardening 0.190.0 named next. Only the host's presence was
  checked before, so a malformed host — empty or
  whitespace-padded, a URL or `host:port` pasted where a bare
  host belongs, a bracketed IPv6 literal, a malformed IPv4
  address, a number, a bool or `null` — loaded verbatim and
  surfaced only as a failed connect on every round: the
  endpoint sat DOWN and paged forever for what is really a
  config typo, indistinguishable from the service actually
  being down. The host must now be a bare hostname or IP
  address (syntax only, no DNS lookup at load, so a name that
  does not resolve yet still loads and reports DOWN). A
  malformed setting refuses startup rather than running
  degraded, and a SIGHUP reload carrying one keeps the running
  config. Honest limits: an `http` endpoint's `url` is still
  only checked for presence — the next hardening step.

- **0.190.0** — per-endpoint `timeout` wired and validated at
  config load: the hardening 0.189.0 named next. The `timeout`
  key shown in the example config was never read before, so
  every check used the fixed 5-second timeout whatever the
  operator configured. An endpoint's own `timeout` (either
  type) now bounds its HTTP request / TCP connect, endpoints
  without one keep the 5-second default, and a malformed value
  — zero, negative, `Infinity`/`NaN` (the literals Python's
  json parses), a string, a bool or `null` — is refused at
  config load; a SIGHUP reload carrying one keeps the running
  config. Honest limits: a tcp endpoint's `host` is still only
  checked for presence — the next hardening step.

- **0.189.0** — integer tcp `port` (1–65535) at config load:
  the hardening 0.188.0 named next. Only the port's presence
  was checked before, so a malformed port — zero, negative,
  above 65535, a float (including the `Infinity`/`NaN`
  literals Python's json parses), a string, a bool or
  `null` — loaded verbatim and surfaced only as a failed
  connect on every round: the endpoint sat DOWN and paged
  forever for what is really a config typo,
  indistinguishable from the service actually being down.
  The port is now an integer between 1 and 65535, like the
  global `history` before it. A malformed setting refuses
  startup rather than running degraded, and a SIGHUP reload
  carrying one keeps the running config. Honest limits: a
  tcp endpoint's `host` is still only checked for presence,
  and the per-endpoint `timeout` key shown in the example
  config is still not read at all (every check uses the
  fixed 5-second timeout) — the next hardening steps.

- **0.188.0** — positive-integer global `history` at config
  load: the hardening 0.187.0 named next. The history bound
  (checks kept per endpoint, default 100) was not validated
  at all — `null` handed each endpoint's deque
  `maxlen=None`, silently unbounded instead of the default,
  zero discarded every check as it was recorded, `true` kept
  exactly one, and a float (including the `Infinity`/`NaN`
  literals Python's json parses), a string or a negative only
  failed later, when the first check was recorded, as a bare
  TypeError/ValueError from deque. The bound is now a
  positive integer when present, like the global
  `interval_seconds` before it. A malformed setting refuses
  startup rather than running degraded, and a SIGHUP reload
  carrying one keeps the running config. Honest limits: an
  absent setting still takes the default 100, exactly as
  before, and the other unvalidated numeric config keys
  (e.g. a tcp endpoint's `port`) are still taken as-is — the
  next hardening step.

- **0.187.0** — finite/positive global `interval_seconds` at
  config load: the hardening 0.186.0 named next. The global
  check interval was not validated at all — Python's json
  parses the `Infinity`/`NaN` literals, Infinity passes a
  positive check while NaN passes every comparison, so either
  loaded verbatim as an interval the scheduler could never
  sleep until, even though the per-endpoint `check_interval_s`
  was already refused. A zero, negative, string, bool or
  `null` loaded just as freely (`null` handed the scheduler
  `None`, not the default 30). The global interval is now
  finite and positive when present, like the per-endpoint
  interval before it. A malformed setting refuses startup
  rather than running degraded, and a SIGHUP reload carrying
  one keeps the running config. Honest limits: an absent
  setting still takes the default 30, exactly as before, and
  the other unvalidated numeric config keys (e.g. `history`)
  are still taken as-is — the next hardening step.

- **0.186.0** — finite/positive `--check-interval` /
  `--max-latency` flag parsers and config-load validators:
  the hardening 0.185.0 named next. The per-endpoint check
  interval (`check_interval_s`) and latency budget
  (`max_latency_ms`) were only checked positive, on the
  command line and at config load alike — and `float()`
  parses `inf`, `Infinity` and `nan` (an overflowing
  literal like `1e999` becomes inf too) while Python's json
  parses the `Infinity`/`NaN` literals, Infinity passes a
  positive check while NaN passes every comparison, so
  either loaded verbatim as an interval the monitor could
  never schedule or a budget it could never judge. Each is
  now finite and positive, like the per-state numeric
  settings before it. A malformed flag or config setting
  refuses startup rather than running degraded, exactly as
  a zero/negative one already did. Honest limits: an absent
  setting and an explicit `null` still pass, exactly as
  before, and the global `interval_seconds` is still not
  validated at config load — the next hardening step.

- **0.185.0** — finite/positive CLI flag parsers for the
  per-state numeric settings: the hardening 0.184.0 named
  next. `--latency-p95-threshold`, `--latency-p99-threshold`
  and `--alert-cooldown` were only checked positive — and
  `float()` parses `inf`, `Infinity` and `nan` (an
  overflowing literal like `1e999` becomes inf too),
  Infinity passes a positive check while NaN passes every
  comparison, so either loaded verbatim from the command
  line as a threshold or cooldown the monitor could never
  judge or wait out, even though the same figure in the
  config file was already refused at load. Each flag value
  is now finite and positive, like the config-load
  validators before it. A malformed flag refuses startup
  rather than running degraded, exactly as a zero/negative
  one already did. Honest limits: the other numeric flag
  parsers (`--check-interval`, `--max-latency`) and their
  config-load validators are still only checked positive —
  the next hardening step.

- **0.184.0** — validated config-load of the per-state
  numeric settings: the hardening 0.183.0 named next. The
  latency p95/p99 thresholds, the cert-expiry warning window
  (`cert_expiry_warn_days`) and the re-page cooldown
  (`alert_cooldown_s`, per-endpoint and global) were only
  checked positive at config load — and Infinity passes a
  positive check while NaN passes every comparison, so a
  config carrying either (Python's json parses
  `Infinity`/`NaN`) loaded verbatim as a threshold, window
  or cooldown the monitor could never judge or wait out,
  even though the same figure arriving in a scraped remote
  snapshot was already refused on read-back. Each is now
  finite and positive, no bools, like the remote read-back
  before it. A malformed setting refuses startup rather
  than running degraded, exactly as a zero/negative one
  already did. Honest limits: an absent setting and an
  explicit `null` still pass, exactly as before, and the
  CLI flag parsers for these same settings
  (`--latency-p95-threshold`, `--latency-p99-threshold`,
  `--alert-cooldown`) are still only checked positive —
  the next hardening step.

- **0.183.0** — validated remote read-back of the per-state
  numeric settings: the hardening 0.182.0 named next. The
  latency p95/p99 thresholds, the cert-expiry warning window
  (`cert_expiry_warn_days`) and the re-page cooldown
  (`alert_cooldown_s`) were only checked positive on
  read-back — and Infinity passes a positive check while
  NaN passes every comparison, so a scraped snapshot
  carrying either (Python's json parses `Infinity`/`NaN`)
  rendered and re-served it verbatim as a setting no
  generating instance could have configured. Each is now
  finite and positive, no bools, like the per-state stamps
  before them. A malformed setting reports no state for its
  column rather than rejecting the snapshot whole, exactly
  as a zero/negative one already did — the rest of the
  endpoint still renders. Honest limits: an explicit `null`
  and an older snapshot without the fields still pass,
  exactly as before, and the config-load validators for
  these same settings are still only checked positive —
  the next hardening step.

- **0.182.0** — validated remote read-back of the per-state
  stamps: the hardening 0.181.0 named next. The latency
  p95/p99, cert-expiry and SLA-breach alerted-at times, the
  cert expiry itself, the outage start (`down_since`) and
  the last-paged time were only checked positive on
  read-back — and Infinity passes a positive check while
  NaN passes every comparison, so a scraped snapshot
  carrying either (Python's json parses `Infinity`/`NaN`)
  rendered and re-served it verbatim; an infinite SLA
  alerted-at crashed the month check in `time.localtime`
  outright. Each stamp is now a finite, positive epoch
  second, no bools, like `last_checked_at` /
  `generated_at` before them. A malformed stamp reports no
  state for its column rather than rejecting the snapshot
  whole, exactly as a zero/negative one already did — the
  rest of the endpoint still renders. Honest limits: an
  explicit `null` and an older snapshot without the fields
  still pass, exactly as before, and the per-state numeric
  settings beside the stamps (latency thresholds, the
  cert warning window, the re-page cooldown) are still
  only checked positive — the next hardening step.

- **0.181.0** — validated remote read-back of the
  timestamps: the hardening 0.180.0 named next.
  `last_checked_at` was read back from a scraped snapshot
  from the start, but only checked numeric at load — a
  bool, a non-finite figure (Python's json parses
  `Infinity`/`NaN`), or a zero/negative epoch rendered and
  re-served verbatim — and `generated_at` was not checked
  at all, even though it backs the synthesised entry's
  checked-at fallback and the SLA month.
  `ApiStatusHistory` now validates both at load like the
  figures before them: each a finite, positive epoch
  second, no bools. A malformed stamp rejects the snapshot
  whole, so the source renders empty rather than showing
  an impossible time beside the endpoints that were fine.
  Honest limits: an explicit `null` (never checked / no
  stamp) and an older snapshot without the fields still
  pass, exactly as before, and the per-state alerted-at /
  down-since / cert-expiry stamps are still only checked
  positive — the next hardening step.

- **0.180.0** — validated remote read-back of the uptime /
  latency figures: the hardening 0.179.0 named next. The
  uptime percentages and `latency_ms` were read back from a
  scraped snapshot from the start, but only checked numeric
  at load — 101% uptime, a negative latency, a bool, or a
  non-finite figure (Python's json parses `Infinity`/`NaN`)
  rendered on the status page and re-served verbatim.
  `ApiStatusHistory` now validates them at load like their
  types always were: each uptime a finite percentage in
  [0, 100], `latency_ms` a finite, non-negative number, no
  bools. A malformed figure rejects the snapshot whole, so
  the source renders empty rather than showing an impossible
  number beside the endpoints that were fine. Honest limits:
  an explicit `null` (no data / no check yet) and an older
  snapshot without the fields still pass, exactly as before,
  and `last_checked_at` / `generated_at` are still only
  checked numeric — the next hardening step.

- **0.179.0** — validated remote read-back of the latency
  percentiles: the hardening 0.178.0 promised. The
  percentiles were read back from a scraped snapshot from
  the start, but without validation — any dict was returned
  as-is, so a missing key or a string value crashed the
  percentiles column's formatting and a re-served
  `GET /api/status` row carried the malformed dict verbatim.
  `ApiStatusHistory.latency_percentiles` now validates the
  dict's shape like every field read back since: exactly
  `{"p50", "p95", "p99"}`, each a finite, non-negative
  number (no bools, strings, nulls, negatives or
  non-finite figures), in order — nearest-rank percentiles
  of one sample always satisfy p50 <= p95 <= p99. A
  malformed dict reports no figures at all: the column
  stays `-`, a re-served row reports `null`, and the
  p95/p99 alert read-back judges no state from it, since
  its figure now comes through the same validated
  read-back. Honest limits: an explicit `null` (no readings
  in the window) and an older snapshot without the field
  still read as no figures, exactly as before, and the
  figures are still as reported over the remote instance's
  own window — a snapshot carries no per-check records to
  re-judge them. Next: the same hardening for the other
  figures always read back without validation — the uptime
  percentages and `latency_ms` are only checked numeric at
  load, not finite or in range.

- **0.178.0** — remote read-back of the latency window: the
  follow-up 0.177.0 promised, the last reported field a
  remote snapshot carried but did not read back. A remote
  endpoint's percentiles and p95/p99 alerts were judged over
  its `latency_p95_window_hours`, but a re-served
  `GET /api/status` row, the latency snapshot rows and the
  `healthcheck_latency_p95_window_hours` gauge all showed
  the local default a bare endpoint reads as — a 1-hour p95
  re-served as a 24-hour one. `ApiStatusHistory` now reads
  it back into a reported state (`latency_window_state`; a
  locally recorded history has no reported state, its window
  still resolved from config), and
  `endpoint_p95_window_hours` resolves a bare endpoint
  against it before the local default, so every surface that
  judges or names the window — dashboard, static status
  page, `GET /api/status`, the latency snapshots, metrics,
  the live alerts — keeps the window the figures were
  scraped with. Honest limits: an older snapshot without
  the field, or a malformed one (null, a bool, a string, a
  non-positive or non-finite number — the generating
  instance always emits the effective window as a positive
  number, fractions included, so null is malformed here,
  not a reported state), reports no state and falls back to
  the local default, like the fields before it; a caller
  naming its own per-endpoint window wins over the reported
  one, and an explicit per-call window
  (`?window_hours=N`, `--latency-p95-window-hours`) still
  wins over both, exactly as it wins over a per-endpoint
  override. This completes the read-back set: every field
  `GET /api/status` reports is now read back or derived
  from fields that are (`cert_expiry_days` / warning, the
  remaining cooldown). Next: harden the figures that were
  always read back without validation — a malformed
  `latency_percentiles` dict is still returned as-is.

- **0.177.0** — remote read-back of the last error: the
  follow-up 0.176.0 promised, the next reported field a
  remote snapshot carried but did not read back. A remote
  source's Last error column still showed `-` — its history
  has no per-check records — though the scraped payload
  carried `last_error` all along. `ApiStatusHistory` now
  reads it back into a reported state (`last_error_state`,
  with `last_error` answering from the same state; a
  locally recorded history has no reported state, its most
  recent failure still judged from its checks), so a remote
  source's Last error column renders exactly as a local
  endpoint's — the error stays after a later success, so a
  recovered endpoint still shows why it last failed — a
  re-served `GET /api/status` row keeps the error it was
  scraped with, and a DOWN endpoint's synthesised current
  entry carries it like a recorded failed check. The string
  is opaque and carried verbatim, an empty one included (a
  check whose exception stringified empty records exactly
  that, and the column shows `-` for it either way).
  Honest limits: an older snapshot without `last_error`, or
  a malformed or self-contradictory one (a non-string
  error, an error beside a never-checked UNKNOWN status,
  or no error beside a DOWN status, a readable fail streak,
  or reported incidents — a failed check always records its
  error, so a failure the snapshot itself reports cannot
  sit beside no error at all), reports no state and falls
  back to `-`, like the fields before it; an explicit
  `null` is a reported state (the remote endpoint never
  failed) and shows `-` for that reason instead; and a
  SKIPPED or MAINTENANCE endpoint may carry an older error,
  since those rounds never ran and neither set nor clear
  it, exactly as a local history keeps it across them.
  Next: the remaining reported field a remote snapshot does
  not read back (the latency window) beside its columns.

- **0.176.0** — remote read-back of the downtime / incident
  aggregates: the follow-up 0.175.0 promised, the last
  reported fields a remote snapshot carried but did not read
  back. A remote source's Downtime column still showed `-`
  and its incident list "No incidents recorded." — its
  history has no per-check records — though the scraped
  payload carried `downtime_24h_seconds`,
  `downtime_7d_seconds`, `downtime_30d_seconds`,
  `recent_incidents` and `duration_histogram` all along.
  `ApiStatusHistory` now reads those back into a reported
  state (`downtime_incident_state`, with
  `downtime_seconds_window` / `recent_incidents` /
  `incident_duration_histogram` / `incidents_total`
  answering from the same state; a locally recorded history
  has no reported state, its aggregates still judged from
  its checks), so a remote source's Downtime column and
  incident list render exactly as a local endpoint's —
  `40m 0s`, the outages with their duration histogram — a
  re-served `GET /api/status` row keeps the aggregates it
  was scraped with, and the `healthcheck_downtime_seconds_*`
  gauges carry them too. Honest limits: an older snapshot
  without the fields, or a malformed or self-contradictory
  one (downtime outside its window or shrinking as the
  window grows, more incidents than the payload's cap of 5,
  an incident whose end / ongoing flag / duration disagree,
  incidents out of order or overlapping, a histogram that
  does not bucket the incidents beside it, downtime beside
  no incidents, an ongoing incident beside an UP status,
  incidents beside a never-checked UNKNOWN, or a DOWN
  status with no ongoing incident), reports no state and
  falls back to `-` / no incidents / all-zero histogram,
  like the fields before it; the figures are as reported at
  scrape time — an ongoing incident's duration and the
  downtime windows do not accrue past it, and a window the
  snapshot does not carry (anything but 24h / 7d / 30d)
  reports 0, since a snapshot has no per-check records to
  re-judge either from; the downtime windows sum every
  recorded incident, not just the recent five, so they may
  exceed the listed incidents' durations; and
  `healthcheck_incidents_total` is exact below the cap of 5
  and omitted at it, where the total past the cap is
  unknown rather than an invented 5, exactly as an
  unreported retries total is omitted. Next: the remaining
  reported fields a remote snapshot does not read back
  (`last_error`, the latency window) beside their columns.

- **0.175.0** — remote read-back of the endpoint `type`: the
  follow-up 0.174.0 promised, the next reported field a remote
  snapshot carried but did not read back. A remote source's
  endpoints carry no config, so a re-served `GET /api/status`
  row and the `healthcheck_type` gauge reported every remote
  endpoint as the bare-endpoint default `http` — a TCP connect
  check included — though the scraped payload carried `type`
  all along. `ApiStatusHistory` now reads it back into a
  reported state (`endpoint_type_state`; a locally recorded
  history has no reported state, its kind still coming from
  the endpoint's config, defaulting to `http` exactly as the
  checker dispatches an endpoint that sets none), and
  `endpoint_type` falls back to the reported kind where the
  caller names none of its own, so a re-served row and gauge
  keep the kind they were scraped with. A caller naming its
  own type — even an unknown one — wins over the reported
  kind. Honest limits: an older snapshot without `type`, or a
  malformed one (an unknown or differently-cased kind, a
  non-string), reports no state and falls back to the `http`
  default, like the retry setting falls back to on; an
  explicit `null` is a reported state — the generating
  instance reports it for a type the checker would reject as
  unknown — so the re-served row stays `null` and the gauge
  stays omitted, exactly as the scraped payload had them; and
  HTTP-only fields beside a `tcp` kind (a method, an expected
  or actual status code) are refused by the states that read
  those back, so the re-served row drops them rather than the
  kind. Next: the remaining reported fields a remote snapshot
  does not read back (the downtime / incident aggregates)
  beside their columns.

- **0.174.0** — remote read-back of the check-policy fields:
  the follow-up 0.173.0 promised, the remaining reported
  fields beside their columns. A remote source's Depends on
  and Maintenance cells still showed `-`, and a re-served
  `GET /api/status` row reported an invented `retries_total`
  of 0 and `retry_on_failure` on — its endpoints carry no
  config and its history no per-check records — though the
  scraped payload carried `retries_total`,
  `retry_on_failure`, `depends_on` and `maintenance_windows`
  all along. `ApiStatusHistory` now reads those back into a
  reported state (`check_policy_state`, with `retries_total`
  answering from the same state and the synthesised current
  entry carrying the reported dependency like a recorded
  skip; a locally recorded history has no reported state, its
  total still summed from its checks and its policy still
  coming from the endpoint's config), so the
  dashboard/static-page text helpers render a remote source's
  cells exactly as a local endpoint's — `db`,
  `Sat 02:00–04:00` — a re-served row keeps the total, retry
  setting, dependency and windows it was scraped with, and
  the `healthcheck_retries_total` /
  `healthcheck_retry_on_failure` / `healthcheck_depends_on` /
  `healthcheck_maintenance_windows` gauges carry the reported
  policy too. A caller naming its own dependency, windows or
  retry setting wins field by field over the reported one.
  Honest limits: a malformed field (a negative or non-integer
  total, a non-boolean retry setting, a dependency that is
  not another endpoint in the snapshot or that cycles back, a
  window list config load would reject), a total beside a
  never-checked status, or a total smaller than the retries
  the most recent check alone spent makes the whole reported
  state unreadable and the cells stay `-`, like the check
  fields — unknown total is `null`, never an invented 0, and
  its gauge is omitted, while the retry setting falls back to
  its default on, like the alert threshold; explicit null /
  empty values are a reported state (no dependency, no
  windows); and retries already spent beside retries now off,
  or a SKIPPED / MAINTENANCE round beside no dependency /
  windows after a reload, are not contradictions, exactly as
  a local row reports them. Next: the remaining reported
  fields a remote snapshot does not read back (`type`, then
  the downtime / incident aggregates) beside their columns.

- **0.173.0** — remote read-back of the check fields: the
  follow-up 0.172.0 promised, the last fields a remote
  snapshot carried but did not read back. A remote source's
  Latency budget, Check every and Retries cells still showed
  `-`, and its HTTP status cell `expected 204, got -` — its
  endpoints carry no config and its history no per-check
  records — though the scraped payload carried
  `check_interval_s`, `max_latency_ms`, `retries` and
  `status_code` all along. `ApiStatusHistory` now reads those
  back into a reported state (`check_state`, with the
  synthesised current entry carrying the reported retries and
  status code like a recorded check; a locally recorded
  history has no reported state, its interval and budget still
  coming from the endpoint's config and its retries and code
  from its checks), so the dashboard/static-page text helpers
  render a remote source's cells exactly as a local
  endpoint's — `500 ms`, `60 s`, `1`, `expected 204, got 204`
  — a re-served `GET /api/status` row keeps the interval,
  budget, retries and code it was scraped with, and the
  `healthcheck_max_latency_ms` /
  `healthcheck_check_interval_seconds` /
  `healthcheck_status_code` / `healthcheck_retries` gauges
  carry the reported figures too. A caller naming its own
  interval or budget wins field by field over the reported
  one, and a recorded check's retries and code win over the
  reported ones. Honest limits: a malformed field (a
  non-positive or non-finite interval or budget, retries
  outside 0/1, a status code outside 100-599), retries or a
  code beside a status no check ran for (UNKNOWN / SKIPPED /
  MAINTENANCE), a retry beside a skipped or maintenance
  round, or a code beside a `tcp` or unknown `type` makes the
  whole reported state unreadable and the cells stay `-`,
  like the request fields — unknown retries is `null` / `-`,
  never an invented 0, and its gauge is omitted; explicit
  nulls are a reported state (global interval, no budget, no
  code returned). Next: the remaining reported fields a
  remote snapshot does not read back (`retries_total`,
  `retry_on_failure`, `depends_on`, `maintenance_windows`)
  beside their columns.

- **0.172.0** — remote read-back of the HTTP request fields:
  the follow-up 0.171.0 promised, starting with the request
  config. A remote source's Method, Headers and HTTP status
  cells still showed `-` — its endpoints carry no config —
  though the scraped payload carried `method`, `headers` (the
  names only; values never leave the generating instance's
  config) and `expect_status` all along. `ApiStatusHistory`
  now reads those back into a reported state
  (`http_request_state`; a locally recorded history has no
  reported state, its request config still coming from the
  endpoint's config), so the dashboard/static-page text
  helpers render a remote source's cells exactly as a local
  endpoint's — `HEAD`, `Authorization, X-Api-Key`,
  `expected 204, got -` — and a re-served `GET /api/status`
  row keeps the method, header names and expected status it
  was scraped with. A caller naming its own method, headers
  or expected status wins field by field over the reported
  one. Honest limits: a malformed field (a method outside the
  allowed set, an empty / blank / repeated header name, an
  expected status outside 100-599) or request config beside a
  `tcp` or unknown `type` — which config load rejects — makes
  the whole reported state unreadable and the cells stay `-`,
  like the down-alert fields; explicit nulls are a reported
  state (default GET, no extra headers, any 2xx/3xx); and the
  actual `status_code` is not read back yet, so the HTTP
  status cell still shows `got -`. Next: the remaining fields
  a remote snapshot carries but does not read back (check
  interval, latency budget, retries, actual status code)
  beside their columns.

- **0.171.0** — remote read-back of the down-alert fields: the
  follow-up 0.170.0 promised, the last alerted-at field. A
  remote source's Down since cell still showed `-`, its Fail
  streak 0, its Alert at the default threshold and its Cooldown
  `-` — its endpoints carry no config and its history has no
  per-check records to judge an outage from — though the scraped
  payload carried `down_since`, `consecutive_failures`,
  `alert_threshold`, `alert_cooldown_s` and `last_alerted_at`
  all along. `ApiStatusHistory` now reads those back into a
  reported state (`down_alert_state`, with `down_since` /
  `consecutive_failures` answering from the same state; a
  locally recorded history has no reported state, its outage
  still judged live from its checks and its paged time from the
  alerter's records), so the dashboard/static-page text helpers
  render a remote source's cells exactly as a local endpoint's —
  `300 s (re-alert in 3m 0s)`, the countdown derived from the
  reported cooldown and paged time — and a re-served
  `GET /api/status` row keeps the outage start, streak,
  threshold, cooldown and paged time it was scraped with (the
  alerter's own record still wins where one exists). The
  paged-time field is optional: an older snapshot without it, or
  a null beside a down endpoint, reads back with no paged time
  rather than failing the whole state. A caller naming its own
  threshold or cooldown wins over the reported one, the paged
  time still counting, since the record is per outage. Honest
  limits: a malformed field (a non-positive threshold or
  cooldown, a bad streak or paged time), a streak beside no
  outage start or the reverse, a failure run beside a SKIPPED /
  MAINTENANCE / UNKNOWN status, or a paged time beside no
  outage or before the outage started — which contradicts the
  per-outage record — makes the whole reported state unreadable
  and the cells stay as they were, like the SLA fields; a
  still-UP endpoint's unconfirmed failure run reads back, as a
  local one does; and `alert_cooldown_remaining_s` is not read
  back but re-derived, so it can never disagree with the
  cooldown and paged time beside it. Next: the remaining fields
  a remote snapshot carries but does not read back (method,
  headers, expected status, check interval, latency budget,
  retries) beside their columns.

- **0.170.0** — remote read-back of the SLA breach fields: the
  follow-up 0.169.0 promised, starting with the SLA breach
  alerted time. A remote source's SLA breach cell still showed
  `-` — its endpoints carry no config and its history has no
  per-check records to judge a month from — though the scraped
  payload carried `sla_target`, `sla_breach`,
  `sla_shortfall_pct` and `sla_breach_alerted_at` all along.
  `ApiStatusHistory` now reads those back into a reported state
  (`sla_breach_alert_state`, with the snapshot's own month; a
  locally recorded history has no reported state, its breach
  still judged live from its checks and its fired time from the
  alerter's records), so the dashboard/static-page text helper
  renders a remote cell exactly as a local one —
  `BREACH -9.9pp alerted 12:30` — and a re-served
  `GET /api/status` row keeps the target, breach, shortfall and
  time it was scraped with (the alerter's own record still wins
  where one exists). The alerted-at field is optional: an older
  snapshot without it, or a null beside a breach, reads back
  with no fired time rather than failing the whole state. The
  figures describe the snapshot's own month and are not judged
  against a later one; a caller naming a different target wins
  over the reported one and stays `-`, since there are no
  monthly records to re-judge against it. Honest limits: a
  malformed field (a target outside (0, 100], a non-boolean
  breach, a bad alerted time), a shortfall beside no breach or
  none beside a breach, or an alerted time beside no target or
  outside the snapshot's month — which contradicts the
  per-month record — makes the whole reported state unreadable
  and the cell stays `-`, like the cert-expiry fields; an
  alerted time beside a recovered breach still counts, as a
  local record does; and `last_alerted_at` is still not read
  back, so a remote source's down cell shows no alerted time.
  Next: read that back the same way, beside the remote Down
  since / Alert at columns.

- **0.169.0** — remote read-back of the cert-expiry fields: the
  follow-up 0.168.0 promised, starting with the cert-expiry
  alerted time. A remote source's Cert expires cell still
  showed `-` — its history has no per-check records to read an
  expiry from — though the scraped payload carried
  `cert_expires_at`, `cert_expiry_warn_days` and
  `cert_expiry_alerted_at` all along. `ApiStatusHistory` now
  reads those back into a reported state
  (`cert_expiry_alert_state`, with `cert_expiry` answering from
  the same state; a locally recorded history has no reported
  state, its expiry still coming from its checks and its fired
  time from the alerter's records), so the dashboard/static-page
  text helper renders a remote cell exactly as a local one —
  `5d (soon) alerted 06:12`, the reported warning window
  deciding "(soon)" rather than the 30-day default — and a
  re-served `GET /api/status` row keeps the expiry, window and
  time it was scraped with (the alerter's own record still wins
  where one exists). The warning-window and alerted-at fields
  are optional: an older snapshot without them, or a null
  alerted-at beside a warning, reads back with the window
  defaulted and no fired time rather than failing the whole
  state. A caller naming its own warning window wins for
  "(soon)" but keeps the reported time, since the record is per
  certificate, not per window. Honest limits: a malformed field
  (a non-positive expiry or window, a bad alerted time), or an
  alerted time beside no certificate at all — which contradicts
  the per-certificate record — makes the whole reported state
  unreadable and the cell stays `-`, like the latency fields;
  the other alerted-at fields (`sla_breach_alerted_at`,
  `last_alerted_at`) are still not read back, so a remote
  source's SLA/down cells show no alerted time. Next: read
  those back the same way, starting with the SLA breach
  alerted time beside the remote SLA breach column.

- **0.168.0** — remote read-back of the latency alerted-at
  fields: the follow-up 0.167.0 promised. The threshold, alert
  and sample size read back, but a remote source's firing alert
  cell still showed no "alerted" time, though the scraped
  payload carried `latency_p95_alerted_at` /
  `latency_p99_alerted_at` all along. `ApiStatusHistory` now
  reads those back into the alert state (`alerted_at`, the same
  shape the shared `endpoint_latency_p95_alert` /
  `endpoint_latency_p99_alert` return — a locally judged state
  carries `None`, its fired time still coming from the
  alerter's records), so the dashboard/static-page text helpers
  append `alerted HH:MM` before the sample size for a remote
  source exactly as for a local endpoint, and a re-served
  `GET /api/status` row keeps the time it was scraped with
  (the alerter's own record still wins where one exists). The
  field is optional: an older snapshot without it, or a null
  beside a firing alert, reads back with no fired time rather
  than failing the whole state. A caller naming its own
  threshold re-judges the figure and drops the reported time,
  since that breach fired against the other threshold. Honest
  limits: a malformed alerted-at (not a positive epoch second),
  or a fired time beside a non-firing alert — which contradicts
  the re-arm rule — makes the whole reported state unreadable
  and the cell stays `-`, like the other alert fields; the
  other alerted-at fields (`cert_expiry_alerted_at`,
  `sla_breach_alerted_at`, `last_alerted_at`) are still not
  read back, so a remote source's cert/SLA/down cells show no
  alerted time. Next: read those back the same way, starting
  with the cert-expiry alerted time beside the remote Cert
  expires column.

- **0.167.0** — remote read-back of the latency alert fields:
  the read-back 0.166.0 promised. `GET /api/status` carried the
  threshold, alert and sample size for both percentiles, but a
  remote status-page source scraping that payload still showed
  `-` in its Latency p95/p99 alert columns: its endpoints carry
  no config, so no threshold, and its history has no per-check
  records to judge a summary from. `ApiStatusHistory` now reads
  `latency_p95_threshold_ms` / `latency_p95_alert` /
  `latency_p95_checks` (and the p99 twins) back out of the
  snapshot, with the figure itself from `latency_percentiles`,
  through `latency_p95_alert_state` / `latency_p99_alert_state`
  — the same state shape the shared
  `endpoint_latency_p95_alert` / `endpoint_latency_p99_alert`
  return, which now fall back to the reported state when a
  history has no summary to judge from, so the columns, the
  text helpers and a re-served `GET /api/status` row (whose
  threshold fields now come from the alert state, the threshold
  the alert beside them was judged against) all agree. An
  explicit null threshold is a reported state (no threshold,
  `-` for that reason); a caller naming its own threshold wins
  over the reported one, the figure re-judged against it; a
  recorded history has no reported state and judges live,
  unchanged. The tests pin alerting / inside / no-threshold /
  no-data for both percentiles, the rendered page, and a full
  round trip through a snapshot this code generated. Honest
  limits: an older snapshot without the alert fields, or a
  malformed or self-contradictory one, stays `-` rather than
  inventing a state; the figures are as reported over the
  remote instance's own window, like its percentiles already
  were; and `latency_p95_alerted_at` / `latency_p99_alerted_at`
  are not read back yet, so a remote alert cell still shows no
  "alerted" time. Next: read the alerted-at fields back so a
  remote source's alert columns append the time the breach
  alert fired, like the live dashboard's.

- **0.166.0** — sample-size counts in `GET /api/status` beside
  the latency alert fields: the counts 0.165.0 promised. The
  percentiles gained `latency_percentiles_checks`, but the
  `latency_p95_alert` / `latency_p99_alert` booleans beside
  them still came with no sample size, so a script could not
  weight an alert from three checks against one from three
  thousand. Each endpoint now also carries
  `latency_p95_checks` and `latency_p99_checks`: each alert
  state's own `checks` — the same figures the dashboard alert
  columns end in and the `healthcheck_latency_p95_checks` /
  `healthcheck_latency_p99_checks` gauges carry — over the
  same per-endpoint window, 0 when no latency readings fall
  in the window, and present threshold or not, which the
  tests pin against the alert states and the percentiles
  count directly, across window changes, with skips /
  maintenance / out-of-window checks excluded, and over real
  HTTP. Honest limits: a remote source's p95/p99 alert
  columns still cannot be judged from its snapshot — the
  payload now carries the counts, but the remote history
  does not read the alert fields back yet. Next: read the
  alert fields (threshold, alert, checks) back in the
  remote history so a remote source's alert columns render
  like a local endpoint's.

- **0.165.0** — sample-size count in `GET /api/status` beside
  `latency_percentiles`: the count 0.164.0 promised. The
  dashboard / static-page percentiles column gained
  `(N checks)`, but the JSON payload still carried just the
  figures, so a script could not weight them — and a remote
  status-page source, which scrapes exactly this payload, had
  to leave its figures bare. Each endpoint now also carries
  `latency_percentiles_checks`: the `count` of the same
  `History.latency_summary` behind the percentiles, over the
  same per-endpoint window, 0 when no latency readings fall in
  the window (beside a `null` `latency_percentiles`), through a
  shared `History.latency_percentiles_checks` the tests pin
  against the summary directly, across window changes, and with
  skips / maintenance / out-of-window checks excluded. The
  remote history reads the count back out of the snapshot, so a
  remote source's percentiles column now ends in `(N checks)`
  too; an older snapshot without the field (or a malformed
  count) stays bare rather than inventing one — never
  `(0 checks)` behind figures that are right there. Honest
  limits: a snapshot still carries no latency sum, so a remote
  source has no `latency_summary` and its p95/p99 alert columns
  still cannot be judged from the snapshot. Next: carry
  `latency_p95_checks` / `latency_p99_checks` in
  `GET /api/status` beside the alert fields, so a script can
  weight the alert booleans the same way.

- **0.164.0** — sample-size count in the dashboard / static-page
  Latency p50 / p95 / p99 percentiles column: the count 0.163.0
  promised. The alert columns gained `(N checks)`, but the
  percentiles column itself still showed just the figures, so
  a no-threshold endpoint's percentiles could not be weighted
  from the page. Each cell now ends in `(N checks)` (`(1
  check)` singular) — the `count` of the same
  `History.latency_summary` behind the figures, appended by
  the shared `latency_percentiles_text` helper through the
  same note the alert columns and text reports use, so no
  surface can disagree, which the tests pin against the
  summary directly, across window changes, and with skips /
  maintenance / out-of-window checks excluded. A no-data cell
  stays a bare `-`, as no figure is shown to weight. Honest
  limits: a remote source's snapshot carries the percentiles
  but no count of the readings behind them, so its figures
  stay bare rather than inventing one (and are never reported
  as `(0 checks)`). Next: carry the count in `GET /api/status`
  beside `latency_percentiles`, so a remote source can show it
  too.

- **0.163.0** — sample-size count in the dashboard / static-page
  Latency p95/p99 alert columns: the count 0.162.0 promised,
  closing the last reader-facing gap. The snapshot rows, JSON,
  CSV, digest, both gauges, and the plain-text report rows
  carried how many latency readings the windowed percentile is
  based on, but the two HTML alert columns showed just the
  figure, so a browser reader could not weight a p95 from
  three checks against one from three thousand. Each cell now
  ends in `(N checks)` (`(1 check)` singular) — the alert
  state's own `checks`, appended by the shared alert-text
  helpers behind a `sample_size` flag only the dashboard and
  static page set, through the same note the text reports
  use, so no surface can disagree, which the tests pin
  against the alert state directly. A no-data cell reads
  `400 ms (no data) (0 checks)` — a count of 0 is itself the
  reading — an alerted time still precedes the count, and a
  no-threshold endpoint stays a bare `-`, as no figure is
  shown to weight. The snapshot `text` is unchanged, so the
  text report's own note is never printed twice. Honest
  limits: the Latency p50 / p95 / p99 percentiles column
  still shows its figures without a count, so a no-threshold
  endpoint's percentiles cannot be weighted from the page
  yet. Next: the sample-size count in that percentiles
  column.

- **0.162.0** — sample-size count in the latency-p95/p99 text
  reports: the count 0.161.0 promised, closing the last
  reader-facing gap. The snapshot rows, JSON, CSV, digest,
  and both `healthcheck_latency_p95_checks` /
  `healthcheck_latency_p99_checks` gauges carried how many
  latency readings the windowed percentile is based on, but
  the plain-text report rows showed just the figure, so a
  terminal reader could not weight a p95 from three checks
  against one from three thousand. Each row of
  `--latency-p95-report` and `--latency-p99-report` now ends
  in `(N checks)` (`(1 check)` singular) — the snapshot
  row's own `checks`, read through one shared helper, so the
  text can never disagree with the CSV, JSON, or gauge,
  which the tests pin row by row against the snapshot. It
  is present threshold or not (a no-threshold row still has
  readings behind its hidden percentile) and `(0 checks)`,
  not omitted, when none ran in the window — a count of 0
  is itself the reading, exactly as in the CSV and gauges.
  A per-endpoint window note still precedes it, so the
  count reads as scoped by that window. Honest limits: the
  dashboard and static-page Latency p95/p99 alert columns
  still show just the figure, so a browser reader cannot
  weight it yet. Next: the sample-size count in those
  dashboard / static-page alert columns — the last surface
  showing a percentile without its sample size.

- **0.161.0** — `healthcheck_latency_p99_checks` gauge in
  `GET /metrics`: the gauge 0.160.0 promised, closing the
  identical gap on the tail. The p99 sample-size count rode
  the latency-p99 snapshot row, so the JSON export,
  `GET /api/latency-p99`, the CSV, and the digest carried
  it, but no Prometheus series did, so a scrape could not
  weight the p99 alert by sample size — and the tail needs
  it most, since at small counts the p99 is simply the
  slowest reading. The gauge is that count: the `checks` of
  the same `endpoint_latency_p99_alert` state the alert
  gauge reads, over the same window — the endpoint's own
  `latency_p95_window_hours` when it sets one, else the
  configured default, since the p99 is judged over the p95
  window — so the gauge, the alert, and the snapshot row
  can never disagree, which the tests pin against the
  snapshot directly. Always present, threshold or not —
  unlike the p99 and its alert, a count of 0 is itself the
  reading (no check ran in the window, exactly as the
  snapshot's `p99_ms` is null there), where
  `healthcheck_latency_ms_count` is simply absent.
  `?endpoint=NAME` scopes it like every other series.
  Honest limits: while data exists it duplicates both
  `healthcheck_latency_ms_count` and
  `healthcheck_latency_p95_checks` — the same summary count
  over the same window — and earns its place by the
  explicit 0, the threshold-or-not presence, and naming
  the p99 it backs; skipped and maintenance rounds are
  excluded while a failed check counts, inheriting
  `History.latency_summary`'s rules. Next: the sample-size
  count in the latency-p95/p99 text reports — the snapshot,
  JSON, CSV, digest, and now both gauges carry it, but the
  plain-text report rows still show just the percentile
  figure, so a terminal reader cannot weight it either.

- **0.160.0** — `healthcheck_latency_p95_checks` gauge in
  `GET /metrics`: the gauge 0.159.0 promised. The p95
  sample-size count rode the latency-p95 snapshot row, so
  the JSON export, `GET /api/latency-p95`, the CSV, and
  the digest carried it, but no Prometheus series did, so
  a scrape could not weight the p95 alert by sample size.
  The gauge is that count: the `checks` of the same
  `endpoint_latency_p95_alert` state the alert gauge
  reads, over the same window — the endpoint's own
  `latency_p95_window_hours` when it sets one, else the
  configured default — so the gauge, the alert, and the
  snapshot row can never disagree, which the tests pin
  against the snapshot directly. Always present,
  threshold or not — unlike the p95 and its alert, a
  count of 0 is itself the reading (no check ran in the
  window, exactly as the snapshot's `p95_ms` is null
  there), where `healthcheck_latency_ms_count` is simply
  absent. `?endpoint=NAME` scopes it like every other
  series. Honest limits: while data exists it duplicates
  `healthcheck_latency_ms_count` — the same summary count
  — and earns its place by the explicit 0, the threshold-
  or-not presence, and naming the p95 it backs; skipped
  and maintenance rounds are excluded while a failed
  check counts, inheriting `History.latency_summary`'s
  rules. Next: a `healthcheck_latency_p99_checks` gauge —
  the p99 count rides its snapshot, JSON, CSV, and digest
  the same way, but no series carries it either, so a
  scrape still cannot weight the tail alert by sample
  size.

- **0.159.0** — sample-size count on the latency-p99 report:
  the count 0.158.0 promised, closing the identical gap on
  the tail. The report's snapshot rows, CSV, and JSON
  carried the windowed p99 but not how many readings it is
  based on, so a p99 from three checks read like one from
  three thousand. `endpoint_latency_p99_alert` now reads
  `History.latency_summary` (the summary behind the
  percentiles) and carries `checks` beside `p99_ms`; each
  snapshot row carries it too, so the JSON export, `GET
  /api/latency-p99`, and the digest's latency-p99 section
  get it from the same row, and the CSV gains a `checks`
  column right after `p99_ms` reading that same count, so
  none of them can disagree. It is 0, not empty or null,
  when no check ran in the window — unlike the p99, which
  stays empty/null there, a count of 0 is itself the
  reading — and present threshold or not, which the tests
  pin, along with the exclusion rules: readings outside
  the endpoint's window, skipped, and maintenance rounds
  do not count, a failed check does (it really ran), and
  the per-endpoint `latency_p95_window_hours` window the
  p99 is judged over — or an explicit uniform window
  winning over it — scopes the count exactly as it scopes
  the p99. Honest limits: the text report and the
  dashboard column still show just the p99 figure, and
  there is no Prometheus series for either count yet.
  Next: a `healthcheck_latency_p95_checks` gauge in
  `GET /metrics` — the p95 count now rides the snapshot,
  JSON, CSV, and digest, but no series carries it, so a
  scrape still cannot weight the p95 alert by sample
  size.

- **0.158.0** — sample-size count on the latency-p95 report:
  the count 0.157.0 promised. The report's snapshot rows, CSV,
  and JSON carried the windowed p95 but not how many readings
  it is based on, so a p95 from three checks read like one
  from three thousand. `endpoint_latency_p95_alert` now reads
  `History.latency_summary` (the summary behind the
  percentiles) and carries `checks` beside `p95_ms`; each
  snapshot row carries it too, so the JSON export, `GET
  /api/latency-p95`, and the digest's latency-p95 section get
  it from the same row, and the CSV gains a `checks` column
  right after `p95_ms` reading that same count, so none of
  them can disagree. It is 0, not empty or null, when no check
  ran in the window — unlike the p95, which stays empty/null
  there, a count of 0 is itself the reading — and present
  threshold or not, which the tests pin, along with the
  exclusion rules: readings outside the endpoint's window,
  skipped, and maintenance rounds do not count, a failed check
  does (it really ran), and a per-endpoint window — or an
  explicit uniform window winning over it — scopes the count
  exactly as it scopes the p95. Honest limits: the text
  report and the dashboard column still show just the p95
  figure, and there is no Prometheus series for the count yet.
  Next: the same sample-size count on the latency-p99 report
  — its snapshot rows, CSV, and JSON have the identical gap
  for the tail.

- **0.157.0** — `latency_checks` column in the
  `--sla-format csv` export: the column 0.156.0
  promised. The JSON export and the
  `healthcheck_sla_latency_checks` gauge carried how
  many latency readings the month's p50/p95/p99 are
  based on, but the CSV had only the three percentile
  columns, so a spreadsheet could not weight or filter
  them by sample size. The column sits right after
  `latency_p99_ms` and is the `checks` of the same
  `sla_report` row's `latency` the JSON and the gauge
  read, so the three can never disagree. It is 0, not
  empty, when no check ran in the month — unlike the
  percentiles, which stay empty there, a count of 0 is
  itself the reading — and present target or not,
  which the tests pin, along with the exclusion rules:
  unconfirmed failures count (they really ran) even
  though they are not in the uptime `checks` column,
  skipped and maintenance rounds count in neither,
  inheriting `monthly_detail`'s rules. Honest limits:
  this completes the CSV's parity with the report row
  — every field the JSON carries now has a column —
  but it is still month-to-date, so early in the month
  the count is small by construction, which is the
  point. Next: a sample-size count on the latency-p95
  report — its snapshot rows, CSV, and JSON carry the
  windowed p95 but not how many readings it is based
  on, so a p95 from three checks reads like one from
  three thousand.

- **0.156.0** — `healthcheck_sla_latency_checks` gauge
  in `GET /metrics`: the gauge 0.155.0 promised. The SLA
  latency gauges carried this calendar month's p50, p95,
  and p99 check latency, but no series — and not even the
  `sla_report` row — carried how many latency readings
  those percentiles are based on, so a scrape could not
  tell a p99 backed by 10,000 checks from one that is
  just the slowest of three. `monthly_detail`'s `latency`
  now carries `checks` beside the percentiles (so the
  JSON export, `GET /api/sla`, and the SLA breach payload
  carry it too), and the gauge is that count: the
  `checks` of the `latency` in the same `sla_report` row
  the other SLA gauges read, month pinned by `now`, so
  the gauge and the SLA report can never disagree.
  Always present, target or not — unlike the percentiles,
  a count of 0 is itself the reading (no check ran this
  month, exactly as the report's `latency` is null
  there), which the tests pin. `?endpoint=NAME` scopes it
  like every other series. Honest limits: it is not
  `healthcheck_sla_checks` — that counts only the checks
  that count toward uptime, while this counts every check
  that ran, so unconfirmed failures are in this count
  even though they are not in that one, and skipped and
  maintenance rounds are in neither, inheriting
  `monthly_detail`'s rules; and it is month-to-date, so
  early in the month it is small by construction, which
  is the point. Next: a `latency_checks` column in the
  `--sla-format csv` export — the JSON now carries the
  reading count but the CSV still has only the three
  percentile columns, so a spreadsheet cannot weight or
  filter the month's percentiles by sample size.

- **0.155.0** — `healthcheck_sla_latency_p99_ms` gauge
  in `GET /metrics`: the gauge 0.154.0 promised. This
  calendar month's p99 check latency was in the
  `sla_report` row but no series carried it, so a scrape
  could see the month's median and p95 latency
  (`healthcheck_sla_latency_p50_ms` and
  `healthcheck_sla_latency_p95_ms`) but could not graph
  month-to-date extreme tail latency on the window the
  SLA is judged on — the rolling-window latency series
  judge different windows. The gauge is that p99: the
  `p99` of the `latency` in the same `sla_report` row
  the other SLA gauges read, month pinned by `now`, so
  the gauge and the SLA report can never disagree.
  Present whenever a check ran this month, target or not
  and whether the checks passed or failed (a failed
  check still ran), and omitted — not 0 — when none ran,
  exactly as the report's `latency` is null there, which
  the tests pin: no reading is not a 0ms p99.
  `?endpoint=NAME` scopes it like every other series.
  Honest limits: it is a nearest-rank p99 over the
  checks that ran, so skipped and maintenance rounds
  are excluded while unconfirmed failures count here
  even though they do not count toward uptime,
  inheriting `monthly_detail`'s rules; and it is
  month-to-date, so early in the month a handful of
  checks set it (with fewer than 100 readings it is
  simply the slowest). Next: a
  `healthcheck_sla_latency_checks` gauge — how many
  latency readings this calendar month's p50/p95/p99
  are based on, so a scrape can tell a p99 backed by
  10,000 checks from one that is just the slowest of
  three.

- **0.154.0** — `healthcheck_sla_latency_p95_ms` gauge
  in `GET /metrics`: the gauge 0.153.0 promised. This
  calendar month's p95 check latency was in the
  `sla_report` row but no series carried it, so a scrape
  could see the month's median latency
  (`healthcheck_sla_latency_p50_ms`) but could not graph
  month-to-date tail latency on the window the SLA is
  judged on — the rolling-window latency series judge
  different windows. The gauge is that p95: the `p95`
  of the `latency` in the same `sla_report` row the
  other SLA gauges read, month pinned by `now`, so the
  gauge and the SLA report can never disagree. Present
  whenever a check ran this month, target or not and
  whether the checks passed or failed (a failed check
  still ran), and omitted — not 0 — when none ran,
  exactly as the report's `latency` is null there, which
  the tests pin: no reading is not a 0ms p95.
  `?endpoint=NAME` scopes it like every other series.
  Honest limits: it is a nearest-rank p95 over the
  checks that ran, so skipped and maintenance rounds
  are excluded while unconfirmed failures count here
  even though they do not count toward uptime,
  inheriting `monthly_detail`'s rules; and it is
  month-to-date, so early in the month a handful of
  checks set it (with fewer than 20 readings it is
  simply the slowest). Next: a
  `healthcheck_sla_latency_p99_ms` gauge — this calendar
  month's p99 check latency is in the same `sla_report`
  row but no series carries it, so a scrape cannot graph
  month-to-date extreme tail latency on the window the
  SLA is judged on.

- **0.153.0** — `healthcheck_sla_latency_p50_ms` gauge
  in `GET /metrics`: the gauge 0.152.0 promised. This
  calendar month's median check latency was in the
  `sla_report` row but no series carried it, so a scrape
  could see the month's uptime, checks, failures,
  incidents, and downtime but could not graph
  month-to-date latency on the window the SLA is judged
  on — the rolling-window latency series judge different
  windows. The gauge is that median: the `p50` of the
  `latency` in the same `sla_report` row the other SLA
  gauges read, month pinned by `now`, so the gauge and
  the SLA report can never disagree. Present whenever a
  check ran this month, target or not and whether the
  checks passed or failed (a failed check still ran),
  and omitted — not 0 — when none ran, exactly as the
  report's `latency` is null there, which the tests pin:
  no reading is not a 0ms median. `?endpoint=NAME`
  scopes it like every other series. Honest limits: it
  is a nearest-rank median over the checks that ran, so
  skipped and maintenance rounds are excluded while
  unconfirmed failures count here even though they do
  not count toward uptime, inheriting
  `monthly_detail`'s rules; and it is month-to-date, so
  early in the month a handful of checks set it. Next: a
  `healthcheck_sla_latency_p95_ms` gauge — this calendar
  month's p95 check latency is in the same `sla_report`
  row but no series carries it, so a scrape cannot graph
  month-to-date tail latency on the window the SLA is
  judged on.

- **0.152.0** — `healthcheck_sla_downtime_seconds` gauge
  in `GET /metrics`: the gauge 0.151.0 promised. How much
  outage time fell inside this calendar month was in the
  `sla_report` row but no series carried it, so a scrape
  could count this month's incidents
  (`healthcheck_sla_incidents`) but could not size their
  duration on the calendar month the SLA is judged on —
  the rolling-window `healthcheck_downtime_seconds_*`
  series judge different windows. The gauge is that
  duration: the `downtime_seconds` of the same
  `sla_report` row the other SLA gauges read, month
  pinned by `now`, so the gauge and the SLA report can
  never disagree. Always present, target or not — 0 is
  itself the reading (no outage time fell inside this
  month yet, exactly as the report's `downtime_seconds`
  is 0.0 there, not null), which the tests pin — so a
  rule can alert on any downtime this month without
  first checking whether the series exists.
  `?endpoint=NAME` scopes it like every other series.
  Honest limits: an outage that began last month counts
  only its overlap with this month, and one still open
  accrues to the month's end rather than to the scrape
  time, inheriting `sla_report`'s clipping — so an open
  outage's gauge already includes the rest of the month;
  skipped, unconfirmed, and maintenance rounds neither
  start nor end an outage. Next: a
  `healthcheck_sla_latency_p50_ms` gauge — this calendar
  month's median check latency is in the same
  `sla_report` row but no series carries it, so a scrape
  cannot graph month-to-date latency on the window the
  SLA is judged on.

- **0.151.0** — `healthcheck_sla_incidents` gauge in
  `GET /metrics`: the gauge 0.150.0 promised. How many
  confirmed outages overlapped this calendar month was in
  the `sla_report` row but no series carried it, so a
  scrape could see the month's failed checks
  (`healthcheck_sla_failed_checks`) but could not tell one
  long outage from many short ones this month —
  `healthcheck_incidents_total` counts the whole recorded
  history, not the month the SLA is judged on. The gauge
  is that count: the `incidents` of the same `sla_report`
  row the other SLA gauges read, month pinned by `now`, so
  the gauge and the SLA report can never disagree. Always
  present, target or not — a count of 0 is itself the
  reading (no confirmed outage overlapped this month yet,
  exactly as the report's `incidents` is 0 there, not
  null), which the tests pin — so a rule can alert on any
  incident this month without first checking whether the
  series exists. `?endpoint=NAME` scopes it like every
  other series. Honest limits: it counts outages that
  overlapped the month, so one that began last month and
  recovered (or is still open) this month counts here
  even with no failed check this month, and a still-open
  outage counts again in each month it overlaps;
  consecutive confirmed-down checks are one incident, and
  skipped, unconfirmed, and maintenance rounds neither
  start nor end one, inheriting `sla_report`'s grouping;
  and it says how many outages, not how long they lasted.
  Next: a `healthcheck_sla_downtime_seconds` gauge — how
  much outage time fell inside this calendar month is in
  the same `sla_report` row but no series carries it, so a
  scrape cannot size this month's downtime directly (the
  rolling-window `healthcheck_downtime_seconds_*` series
  judge different windows than the calendar month).

- **0.150.0** — `healthcheck_sla_failed_checks` gauge in
  `GET /metrics`: the gauge 0.149.0 promised. How many of
  this month's counted checks failed was in the
  `sla_report` row but no series carried it, so a scrape
  could see the month's uptime
  (`healthcheck_sla_uptime_pct`) and its sample size
  (`healthcheck_sla_checks`) but could only back-solve the
  failure count from the rounded percentage — exact for a
  handful of checks, lossy once the month is large. The
  gauge is that count: the `failed_checks` of the same
  `sla_report` row the other SLA gauges read, month pinned
  by `now`, so the gauge and the SLA report can never
  disagree, and paired with `healthcheck_sla_checks` it
  gives the exact up/down split. Always present, target
  or not — a count of 0 is itself the reading (no counted
  check failed yet this month, exactly as the report's
  `failed_checks` is 0 there, not null), which the tests
  pin — so a rule can alert on any failure this month
  without first checking whether the series exists.
  `?endpoint=NAME` scopes it like every other series.
  Honest limits: it counts counted checks only (skipped,
  unconfirmed, and maintenance rounds are excluded,
  inheriting `sla_report`'s rules), it counts failed
  checks, not incidents — one long outage is many failed
  checks but one incident — and it resets at the month
  boundary with the uptime it splits. Next: a
  `healthcheck_sla_incidents` gauge — how many confirmed
  outages overlapped this calendar month is in the same
  `sla_report` row but no series carries it, so a scrape
  cannot tell one long outage from many short ones this
  month (`healthcheck_incidents_total` counts the whole
  recorded history, not the month the SLA is judged on).


- **0.149.0** — `healthcheck_sla_checks` gauge in
  `GET /metrics`: the gauge 0.148.0 promised. How many
  counted checks this month's uptime percentage is based on
  was in the `sla_report` row but no series carried it, so a
  scrape could graph month-to-date uptime
  (`healthcheck_sla_uptime_pct`) against the target but
  could not tell a thin early-month reading — a handful of
  checks, swinging on each one — from a settled one. The
  gauge is that sample size: the `checks` of the same
  `sla_report` row the other SLA gauges read, month pinned
  by `now`, so the gauge and the SLA report can never
  disagree. Always present, target or not — unlike the
  uptime percentage, a count of 0 is itself the reading (no
  counted checks yet this month, exactly as the report's
  `checks` is 0 there, not null), which the tests pin — so
  a rule can require a minimum sample size before trusting
  the month's uptime. `?endpoint=NAME` scopes it like every
  other series. Honest limits: it counts counted checks
  only (skipped, unconfirmed, and maintenance rounds are
  excluded, inheriting `sla_report`'s rules), it says
  nothing about how those checks split up vs down beyond
  what the uptime percentage already implies, and it resets
  at the month boundary with the uptime it sizes. Next: a
  `healthcheck_sla_failed_checks` gauge — how many of this
  month's counted checks failed is in the same `sla_report`
  row but no series carries it, so a scrape cannot size the
  month's failures directly instead of back-solving from
  the rounded uptime percentage and the sample size.


- **0.148.0** — `healthcheck_sla_uptime_pct` gauge in
  `GET /metrics`: the gauge 0.147.0 promised. The current
  calendar month's uptime percentage itself was in the
  `sla_report` row but no series carried it, so a scrape
  could see the target (`healthcheck_sla_target`), whether
  it breached (`healthcheck_sla_breach`), and by how much
  (`healthcheck_sla_shortfall_pct`, only while breaching),
  but could not graph month-to-date uptime against the
  target — the rolling-window `healthcheck_uptime_ratio`
  series judge a different window than the calendar month
  the SLA is judged on. The gauge is that uptime: a
  percentage (90.0, not a 0-1 ratio) from the `uptime_pct`
  of the same `sla_report` row the other SLA gauges read,
  month pinned by `now`, so the gauge and the SLA report
  can never disagree. Present whenever the month holds
  counted checks — breaching, meeting its target (exactly
  meeting it included), or with no target at all, since the
  month's uptime is a reading either way and a target can
  be adopted later against the history already scraped —
  and omitted only with no counted checks this month,
  exactly as the report's `uptime_pct` is `null` there: no
  data is not 0% uptime, which the tests pin.
  `?endpoint=NAME` scopes it like every other series.
  Honest limits: it is month-to-date, so early in a month
  it swings on a handful of checks and is not a forecast
  of the month-end verdict, it inherits `sla_report`'s
  one-decimal rounding and its exclusions (skipped,
  unconfirmed, and maintenance rounds count neither for
  nor against), and it carries no sample size — a 90.0
  from 10 checks reads the same as one from 10,000. Next:
  a `healthcheck_sla_checks` gauge — how many counted
  checks this month's uptime is based on is in the same
  `sla_report` row but no series carries it, so a scrape
  cannot tell a thin early-month reading from a settled
  one.

- **0.147.0** — `healthcheck_sla_shortfall_pct` gauge in
  `GET /metrics`: the gauge 0.146.0 promised. How far short
  of its `sla_target` an endpoint fell this month was in
  `GET /api/status` as `sla_shortfall_pct` but no series
  carried it, so a scrape could see that an SLA breached
  (`healthcheck_sla_breach`) but not by how much. The gauge
  is that shortfall: percentage points (9.9, not a 0-1
  ratio) from the `shortfall_pct` of the same `sla_report`
  row the API reads, month pinned by `now`, so the gauge and
  the API can never disagree, and a rule can fire on the
  size of a breach as `healthcheck_sla_shortfall_pct > 1`.
  Present only while breaching: omitted when the endpoint
  meets its target (exactly meeting it included), has no
  target, or has no counted checks this month, exactly as
  the API reports `null` there — meeting the target is not
  a 0 shortfall reading, and `healthcheck_sla_breach` (0 vs
  omitted) already tells met apart from no data, which the
  tests pin. `?endpoint=NAME` scopes it like every other
  series. Honest limits: it is the current calendar month
  to date, so early in a month a few failures make a large
  shortfall that later checks can still shrink or erase —
  it is not a forecast of the month-end verdict — and it
  inherits `sla_report`'s rounding (uptime and shortfall to
  one decimal), so a breach smaller than 0.05pp reads as
  the rounded figure. Next: a `healthcheck_sla_uptime_pct`
  gauge — the current calendar month's uptime percentage
  itself is in the same `sla_report` row but no series
  carries it (`healthcheck_uptime_ratio` is rolling
  windows, not the calendar month the SLA is judged on), so
  a scrape cannot graph month-to-date uptime against
  `healthcheck_sla_target`.

- **0.146.0** — `healthcheck_cert_expiry_timestamp_seconds`
  gauge in `GET /metrics`: the gauge 0.145.0 promised. When
  the certificate expires was in `GET /api/status` as
  `cert_expires_at` but no series carried it, so a scrape
  could not alert on an absolute expiry date or show the
  exact lapse moment, only on whole days remaining
  (`healthcheck_cert_expiry_days`). The gauge is that moment:
  epoch seconds of the recorded expiry, from the same
  `History.cert_expiry()` the API reads, so the gauge and the
  API can never disagree, and a rule can fire as
  `healthcheck_cert_expiry_timestamp_seconds - time() < 7 *
  86400`. An already-expired certificate still reports its
  (past) expiry — it is the recorded reading, not hidden —
  and a renewed certificate replaces it on the next check,
  which the tests pin. Omitted when no expiry was recorded —
  plain http / tcp, never checked, or a check that could not
  read the peer certificate — exactly as the API reports
  `null` there; no data is not an expiry, and a 0 would read
  as expired in 1970. `?endpoint=NAME` scopes it like every
  other series. Honest limits: it is the expiry from the most
  recent recorded check, so a certificate renewed since then
  reads stale until the next round, and it says nothing about
  the warning window — read
  `healthcheck_cert_expiry_warning` and
  `healthcheck_cert_expiry_warn_days` for that. Next: a
  `healthcheck_sla_shortfall_pct` gauge — how far short of its
  `sla_target` an endpoint fell this month is in
  `GET /api/status` as `sla_shortfall_pct` but no series
  carries it, so a scrape can see that an SLA breached
  (`healthcheck_sla_breach`) but not by how much.

- **0.145.0** — `healthcheck_down_since_timestamp_seconds`
  gauge in `GET /metrics`: the gauge 0.144.0 promised. When
  the current outage began was in `GET /api/status` as
  `down_since` but no series carried it, so a scrape could
  not age an outage from its absolute start or alert on
  outages older than a threshold from the start timestamp
  itself (`healthcheck_down_seconds` gives only the age at
  scrape time, and `healthcheck_consecutive_failures` counts
  rounds, not time). The gauge is that start: epoch seconds
  of the first failed check in the current run, unconfirmed
  failures included — the clock starts when it first failed,
  not when the flap threshold confirmed it — from the same
  `History.down_since()` the API reads, so the gauge and the
  API can never disagree. Present only while an outage is in
  progress; omitted when the endpoint is up, was never
  checked, or its latest round was skipped or in maintenance,
  exactly as the API reports `null` there — no outage is not
  a timestamp, and a 0 would read as down since 1970, which
  the tests pin. `?endpoint=NAME` scopes it like every other
  series. Honest limits: it names the start of the current
  run still in the bounded history, so an outage older than
  the retained rounds reads from the oldest retained failure,
  and it says nothing about past outages — read
  `healthcheck_incidents_total` and the downtime gauges for
  those. Next: a
  `healthcheck_cert_expiry_timestamp_seconds` gauge — when
  the certificate expires is in `GET /api/status` as
  `cert_expires_at` but no series carries it, so a scrape
  cannot alert on an absolute expiry date, only on whole
  days remaining.

- **0.144.0** — `healthcheck_expect_body` gauge in
  `GET /metrics`: the gauge 0.143.0 promised. Whether an
  endpoint asserts on its response body was config no series
  carried, so a scrape could not tell a body-checked endpoint
  from a status-only one without hardcoding a copy of the
  config. The gauge is presence alone, from the new
  `endpoint_has_body_assertion` helper: 1 when the endpoint
  declares a non-empty `expect_body` substring or
  `expect_body_regex` pattern — either one makes a 200
  serving the wrong body count as DOWN, so both count — 0
  when it declares neither, TCP endpoints included, or only
  an empty substring/pattern, which every body satisfies and
  so asserts nothing. Always present, even with no checks
  recorded and even when the value is 0, since it is config,
  not a reading; omitted only for a declaration config load
  rejects (a non-string value, explicit `null` included, a
  regex that does not compile, either key on a non-http
  endpoint, or either key beside a HEAD method, which carries
  no response body), which is never reported as body-checked.
  Only the presence is emitted, never the substring or the
  pattern — either can carry a token or other secret, so
  neither must reach a scrape any more than it reaches the
  dashboard or the API, neither of which shows it, which the
  tests pin. `?endpoint=NAME` scopes it like every other
  series. Honest limits: 1 does not say which assertion form
  is configured, or whether the last body satisfied it — read
  it beside `healthcheck_up` for that — and it names the
  assertion configured now, not the one the most recent check
  ran under. Next: a
  `healthcheck_down_since_timestamp_seconds` gauge — when the
  current outage began is in `GET /api/status` as `down_since`
  but no series carries it, so a scrape cannot age an outage
  (`healthcheck_consecutive_failures` counts rounds, not time)
  without hardcoding a copy of the config.

- **0.143.0** — `healthcheck_webhook` gauge in
  `GET /metrics`: the gauge 0.142.0 promised. Whether an
  endpoint pages its own webhook URL or falls back to the
  global one was config no series carried, so a scrape
  could not tell where an endpoint's alerts go without
  hardcoding a copy of the config. The gauge is presence
  alone, from the new `endpoint_has_own_webhook` helper:
  1 when the endpoint declares its own `webhook`, the same
  routing `endpoint_webhooks` builds for the alerters, 0
  when it declares none. Always present, even with no
  checks recorded and even when the value is 0, since it
  is config, not a reading, and 0 is the true routing
  exactly as an absent `webhook` key configures it;
  omitted only for a value config load rejects (not a
  non-empty http(s) string), which is never reported as
  paging anywhere. Only the presence is emitted, never
  the URL, host, path, or any token in it — a webhook URL
  often carries a secret, so it must not reach a scrape
  any more than it reaches the dashboard or the API,
  neither of which shows it, which the tests pin.
  `?endpoint=NAME` scopes it like every other series.
  Honest limits: 0 does not say whether a global
  `webhook_url` is configured — the metrics renderer is
  not given it — so 0 means "global if set, log lines
  only if not", and the gauge names the routing
  configured now, not whether the last alert delivered.
  Next: a `healthcheck_expect_body` gauge — whether an
  endpoint asserts on its response body is config no
  series carries, so a scrape cannot tell a body-checked
  endpoint from a status-only one (presence only, never
  the substring or pattern).

- **0.142.0** — `healthcheck_maintenance_windows` gauge in
  `GET /metrics`: the gauge 0.141.0 promised. How many
  maintenance windows an endpoint declares was config no
  series carried — `healthcheck_maintenance` only says
  whether the latest round fell in one — so a scrape could
  not tell an endpoint with a weekly window, where a
  missing check is planned, from one with none without
  hardcoding a copy of the config. The gauge is the count:
  the length of the same `maintenance_windows` list
  `GET /api/status` reports, from the same
  `endpoint_maintenance_window_count` helper, so the gauge
  and the API can never disagree. Always present, even
  with no checks recorded and even when the count is 0,
  since it is config, not a reading, and 0 is the true
  count exactly as the API reports `[]` there; omitted
  only for a non-list value, which config load rejects.
  Only the count is emitted, never the days or times —
  those say when an endpoint is left unchecked, and a
  scrape does not need them, which the tests pin.
  `?endpoint=NAME` scopes it like every other series.
  Honest limits: it counts windows, not coverage — one
  daily window and seven weekly ones can cover the same
  hours and read very differently — and it names the
  windows configured now, not whether the endpoint is in
  one; read it beside `healthcheck_maintenance` for that.
  Next: a `healthcheck_webhook` gauge — whether an
  endpoint pages its own webhook URL or the global one is
  config no series carries, so a scrape cannot tell where
  an endpoint's alerts go (presence only, never the URL).

- **0.141.0** — `healthcheck_type` info-style gauge in
  `GET /metrics`: the gauge 0.140.0 promised. Whether an
  endpoint is checked over HTTP or TCP was config no series
  carried, so a scrape could not tell a bare TCP connect
  from an HTTP check without hardcoding a copy of the
  config. The kind is not a number, so — like
  `healthcheck_method` — it rides in a label: the gauge is
  1 with a `type` label naming the check kind. The type was
  not in `GET /api/status` either, so the API gains `type`
  per endpoint from the same `endpoint_type` helper the
  gauge reads, and the two can never disagree. Present even
  with no checks recorded: it is config, not a reading. An
  endpoint that sets no type reads as `http`, exactly as
  the checker dispatches it; a type the checker would
  reject as unknown (or `null`, or empty) is omitted,
  exactly as the API reports `null` there — an arbitrary
  config string is never echoed into a label, and only the
  kind is emitted, never the URL, host, or port it is
  checked at, which the tests pin. `?endpoint=NAME` scopes
  it like every other series. Honest limits: it names the
  configured kind, not the kind of the most recent check —
  a history recorded under a different type still reads
  under today's — and it says nothing about what the check
  asserts; read it beside `healthcheck_method` and
  `healthcheck_expect_status` for that. Next: a
  `healthcheck_maintenance_windows` gauge — how many
  maintenance windows an endpoint declares is config no
  series carries (`healthcheck_maintenance` only says
  whether the latest round fell in one), so a scrape
  cannot tell an endpoint with a weekly window from one
  with none without hardcoding the config.

- **0.140.0** — `healthcheck_headers` info-style gauge in
  `GET /metrics`: the gauge 0.139.0 promised. Which extra
  request headers an endpoint sends was config no series
  carried, so a scrape could not tell an authenticated
  check from a bare one without hardcoding a copy of the
  config. Header names are not numbers, so — like
  `healthcheck_method` — they ride in a label: the gauge
  is 1 per configured header, with a `header` label naming
  it, one series per header in sorted name order, from the
  same names `GET /api/status` reads as `headers`, so the
  gauge and the API can never disagree (and a rule can
  `count by (name)` to size an endpoint's header set).
  Only names are ever emitted, never values: a header
  value is often a secret, so it must not reach a scrape
  any more than it reaches the dashboard or the API — the
  tests pin that no configured value appears anywhere in
  the exposition. Present whenever headers are configured,
  even with no checks recorded: it is config, not a
  reading. Omitted when the endpoint sends none, exactly
  as the API reports `null` there — there is no header to
  name, and an empty label would read as one;
  `?endpoint=NAME` scopes it like every other series.
  Honest limits: it names the headers configured now, not
  the headers the most recent check actually sent — a
  history recorded under different headers still reads
  under today's — and a name says a header is sent, not
  that its value is still valid; a rotated-out token
  reads exactly like a good one until the check itself
  fails. Next: a `healthcheck_type` info-style gauge —
  whether an endpoint is checked over HTTP or TCP is
  config no series carries, so a scrape cannot tell a
  bare TCP connect from an HTTP check without hardcoding
  the config.


- **0.139.0** — `healthcheck_method` info-style gauge in
  `GET /metrics`: the gauge 0.138.0 promised. Which HTTP
  method an endpoint is checked with was config no series
  carried, so a scrape could not tell a HEAD check, where
  no body is ever read, from a GET one without hardcoding
  a copy of the config. A method is not a number, so —
  like `healthcheck_depends_on` — it rides in a label: the
  gauge is 1 with a `method` label naming the configured
  method, the same config value `GET /api/status` reads as
  `method`, so the gauge and the API can never disagree.
  Present whenever a method is configured, even with no
  checks recorded: it is config, not a reading. Omitted
  when none is set, exactly as the API reports `null`
  there — the endpoint then uses the default GET, and TCP
  endpoints have no method at all, so an invented
  `method="GET"` label would claim a setting nobody
  configured; an explicitly configured GET does render,
  as the API reports it, so explicit and default GET stay
  distinguishable. `?endpoint=NAME` scopes it like every
  other series. Honest limits: it names the configured
  method, not the method of the most recent check — a
  history recorded under a different method still reads
  under today's — and absence means "no method configured"
  (default GET for HTTP, none for TCP), which a rule has
  to know to read. Next: a `healthcheck_headers`
  info-style gauge — the names of the extra request
  headers an endpoint sends (never the values, which are
  often secrets) are config no series carries, so a scrape
  cannot tell an authenticated check from a bare one
  without hardcoding the config.

- **0.138.0** — `healthcheck_depends_on` info-style gauge in
  `GET /metrics`: the gauge 0.137.0 promised. Which endpoint
  each endpoint depends on was config no series carried, so a
  scrape seeing `healthcheck_skipped` 1 knew a dependency was
  not UP but could not tell which one to blame without
  hardcoding a copy of the config. The gauge is 1 with a
  `depends_on` label naming the dependency — the same config
  value `GET /api/status` reads as `depends_on`, so the gauge
  and the API can never disagree, and a rule can join it
  against the dependency's own `healthcheck_up` /
  `healthcheck_skipped` series to follow a skip chain. Present
  whenever a dependency is configured, even with no checks
  recorded: it is config, not a reading. Omitted when the
  endpoint declares none, exactly as the API reports `null`
  there — there is no dependency to name, and an empty label
  would read as one; `?endpoint=NAME` scopes it like every
  other series. Honest limits: it names the declared
  dependency, not whether that dependency is currently up —
  read it beside `healthcheck_skipped` and the dependency's
  own series for that — and it is the config in force now, so
  a history recorded under a different dependency still reads
  under today's. Next: a `healthcheck_method` info-style
  gauge — the HTTP method an endpoint is checked with is
  config no series carries, so a scrape cannot tell a HEAD
  check from a GET one without hardcoding the config.

- **0.137.0** — `healthcheck_retry_on_failure` gauge in
  `GET /metrics`: the gauge 0.136.0 promised. A
  `healthcheck_retries` 0 was ambiguous — a clean first
  attempt with retries armed, or retries switched off so no
  retry was ever going to run — because whether retries are
  enabled was config no series carried. The gauge reports the
  endpoint's effective `retry_on_failure` (1 enabled, 0
  disabled): its own setting over the config's global one over
  the default on, with `--no-retry-on-failure` winning. The
  global and the flag never reach `render_metrics`, so the
  effective value is resolved onto each endpoint at startup
  and on SIGHUP reload (the same `retry_enabled` rule the
  checker loop applies), and `GET /api/status` now reports it
  as `retry_on_failure` from the same value, so the gauge and
  the API can never disagree. Always present, even with no
  checks recorded: it is config, not a reading, and there is
  a default to report; `?endpoint=NAME` scopes it like every
  other series. Honest limits: it says retries are armed,
  not that they help — read it beside `healthcheck_retries`
  and `healthcheck_retries_total` for that — and it is the
  setting in force now, so a history recorded under a
  different setting still reads under today's. Next: a
  `healthcheck_depends_on` info-style gauge — which endpoint
  each endpoint depends on is config no series carries, so a
  scrape seeing `healthcheck_skipped` 1 cannot tell which
  dependency to blame without hardcoding the config.

- **0.136.0** — `healthcheck_retries` gauge in `GET /metrics`:
  the gauge 0.135.0 promised. Retries spent on the most recent
  check is a reading the API reports (`retries` in
  `GET /api/status`) but, unlike its
  `healthcheck_retries_total` twin, no series carried, so a
  scrape could not see whether the latest check only passed
  on its retry while `healthcheck_up` still reads 1. The gauge
  carries the most recent entry's `retries` itself — 1 when a
  first-attempt failure was retried, whether the retry
  recovered (recorded UP) or failed too (recorded DOWN), 0
  when the first attempt decided it — from the same history
  entry the API reads, so the gauge and the API can never
  disagree. It is the latest check only, not the running sum;
  that stays `healthcheck_retries_total`. Present for every
  recorded round, skipped and maintenance included at 0 (no
  check ran, so no retry was spent), exactly as the API
  reports `retries` for them, and omitted only when never
  checked, exactly as the API reports `null` there, since no
  data is not a clean first attempt; entries recorded before
  retries existed read as 0, and `?endpoint=NAME` scopes it
  like every other series. Honest limits: it says nothing
  about whether retries are even enabled for the endpoint —
  a 0 can mean a clean first attempt or retries switched off
  — and with at most one retry per check it is a 0/1 reading,
  not a count of attempts. Next: a
  `healthcheck_retry_on_failure` gauge — whether retries are
  enabled for the endpoint (its effective `retry_on_failure`,
  per-endpoint over global over the default, with
  `--no-retry-on-failure` winning) is config no series
  carries, so a scrape cannot tell a clean 0 from a disabled
  one.


- **0.135.0** — `healthcheck_last_checked_timestamp_seconds`
  gauge in `GET /metrics`: the gauge 0.134.0 promised. When
  the most recent check ran is a reading the API reports
  (`last_checked_at` in `GET /api/status`) but no series
  carried, so a scrape could not alert on a stale monitor
  that stopped checking an endpoint while its last reading
  still shows UP. The gauge carries the most recent entry's
  `checked_at` itself, from the same history entry the API
  reads, so the gauge and the API can never disagree, and a
  rule can alert on
  `time() - healthcheck_last_checked_timestamp_seconds`
  growing past a few check intervals (compare
  `healthcheck_check_interval_seconds`). Present for every
  recorded round, skipped and maintenance included, exactly
  as the API reports `last_checked_at` for them — the round
  was recorded even though the check itself never ran — and
  omitted only when never checked, exactly as the API
  reports `null` there, since no data is not a timestamp and
  a 0 would read as checked in 1970; `?endpoint=NAME` scopes
  it like every other series. Honest limits: it timestamps
  the recorded round, not a successful probe, so a skipped
  or maintenance endpoint keeps a fresh timestamp while no
  real check runs — read it beside `healthcheck_skipped` /
  `healthcheck_maintenance`. Next: a `healthcheck_retries`
  gauge — retries spent on the most recent check is a
  reading the API reports (`retries`) but, unlike its
  `healthcheck_retries_total` twin, no series carries, so a
  scrape cannot see whether the latest check only passed on
  its retry.

- **0.134.0** — `healthcheck_retries_total` counter in
  `GET /metrics`: the counter 0.133.0 promised. Retries spent
  across the recorded history is a reading the API reports
  (`retries_total` in `GET /api/status`) but no series
  carried, so a scrape could not see a flapping endpoint's
  blips — first attempt failed, retry recovered, check
  recorded UP, `healthcheck_up` still 1 — or `rate()` rising
  flakiness before it confirms down. The counter carries
  the same `History.retries_total()` sum the API reads, so
  the counter and the API can never disagree. Always
  present, even at 0, like `healthcheck_checks_total` beside
  it: a never-checked endpoint is 0, so the series is safe
  to alert on; `?endpoint=NAME` scopes it like every other
  series. Honest limits: the bounded history can truncate a
  very long past, so it counts the retries still recorded
  (like `healthcheck_incidents_total`), and it does not split
  recovered blips from retries that failed too — that split
  is still only in the persisted history. Next: a
  `healthcheck_last_checked_timestamp_seconds` gauge — when
  the most recent check ran is a reading the API reports
  (`last_checked_at`) but no series carries, so a scrape
  cannot alert on a stale monitor that stopped checking.

- **0.133.0** — `healthcheck_status_code` gauge in
  `GET /metrics`: the gauge 0.132.0 promised, the natural
  twin of `healthcheck_expect_status`. The expected code
  had a series but the code the last check actually
  returned (`status_code` in `GET /api/status`) did not, so
  a scrape could not see what an endpoint really answered
  — 200 vs 204 vs a 500 behind a DOWN — or compare actual
  against expected without leaving Prometheus. The gauge
  carries the most recent entry's code itself, from the
  same history entry the API reads, so the gauge and the
  API can never disagree. Unlike the expected code it is a
  reading, not config: omitted when the latest entry
  carries no code — never checked, a TCP endpoint, a check
  that never got a response (connection error, timeout), or
  a skipped / maintenance round, which never ran — exactly
  as the API reports `null` there, since no data is not a
  status; a failed check that did get a response still
  reports its code, including one that mismatched
  `expect_status`; `?endpoint=NAME` scopes it like every
  other series. Honest limits: it is the latest entry only,
  so a skipped / maintenance round hides the previous code
  (matching the API), and it carries no history — how often
  each code occurred is still only in the persisted
  history. Next: a `healthcheck_retries_total` counter —
  retries spent across the recorded history is a reading
  the API reports (`retries_total`) but no series carries.

- **0.132.0** — `healthcheck_expect_status` gauge in
  `GET /metrics`: the gauge 0.131.0 promised. An endpoint
  can assert on an exact HTTP status (`expect_status`, e.g.
  204 for a health endpoint that never returns 200), and
  `GET /api/status` reports it, but no series carried it,
  so a scrape could not see which endpoints assert on an
  exact code, or which code, without hardcoding a copy of
  each endpoint's config, which drifts the moment the
  config changes. The gauge carries the configured code
  itself, matching the value `GET /api/status` reads as
  `expect_status`, so the gauge and the API can never
  disagree. Omitted when the endpoint sets no expected
  status — it then accepts any 2xx/3xx, so there is no
  single code to report, exactly as the API reports `null`
  there, and for TCP endpoints, which have no HTTP status
  at all — but present whenever one is configured, even
  with no checks recorded: the expected code is config, not
  a reading, like `healthcheck_check_interval_seconds`, so
  the assertion is visible from the first scrape;
  `?endpoint=NAME` scopes it like every other series.
  Honest limits: it names the expected code only — the code
  the last check actually returned (`status_code` in the
  API) is not a series of its own yet, so a rule cannot yet
  compare expected against actual in Prometheus alone.
  Next: a `healthcheck_status_code` gauge — the actual
  code is a reading the API reports but no series carries
  either, and it is the natural twin of this one.

- **0.131.0** — `healthcheck_check_interval_seconds` gauge in
  `GET /metrics`: the gauge 0.130.0 promised. An endpoint
  with its own `check_interval_s` runs on its own cadence
  instead of the global `interval_seconds`, and
  `GET /api/status` reports it, but no series carried it,
  so a scrape could not see which endpoints run off-cadence
  or how often without hardcoding a copy of each endpoint's
  config, which drifts the moment the config changes. The
  gauge carries the configured interval itself, matching the
  value `GET /api/status` reads as `check_interval_s`, so
  the gauge and the API can never disagree. Omitted when
  the endpoint sets no interval of its own — it then uses
  the global interval, which `/metrics` is not given,
  exactly as the API reports `null` there — but present
  whenever one is configured, even with no checks recorded:
  the interval is config, not a reading, like
  `healthcheck_alert_cooldown_seconds`, so the cadence is
  visible from the first scrape; `?endpoint=NAME` scopes it
  like every other series. Honest limits: endpoints on the
  global interval carry no series (the global value is not
  plumbed into `/metrics`), and the gauge names the
  configured spacing only, not when the next check is due.
  Next: a `healthcheck_expect_status` gauge — the expected
  HTTP status is config the API reports but no series
  carries either.

- **0.130.0** — `healthcheck_alert_cooldown_seconds` gauge in
  `GET /metrics`: the gauge 0.129.0 promised. The re-page
  cooldown (`alert_cooldown_s`) decides how often a
  still-down endpoint pages again, and `GET /api/status`
  reports it, but no series carried it, so a scrape could
  not see the re-page cadence in force without hardcoding a
  copy of each endpoint's config, which drifts the moment
  the config changes. The gauge carries the configured
  cooldown itself, matching the value `GET /api/status`
  reads as `alert_cooldown_s` (its own, else the config's
  global one, already resolved onto the endpoint), so the
  gauge and the API can never disagree. Omitted when no
  cooldown is configured — there is no default to report,
  and no cooldown means one page per outage — but present
  whenever one is configured, even with no checks recorded:
  the cooldown is config, not a reading, like
  `healthcheck_max_latency_ms`, so the cadence is visible
  from the first scrape; `?endpoint=NAME` scopes it like
  every other series. Honest limits: it names the
  configured spacing only — the countdown to the next page
  is not a series (that is `alert_cooldown_remaining_s` in
  the API, a reading that moves with the clock), and how
  many pages an outage actually sent is not counted either.
  Next: a `healthcheck_check_interval_seconds` gauge — the
  per-endpoint check interval is config the API reports but
  no series carries either.

- **0.129.0** — `healthcheck_max_latency_ms` gauge in
  `GET /metrics`: the gauge 0.128.0 promised. The
  per-endpoint latency budget (`max_latency_ms`) decides
  whether a single slow check counts as DOWN, and
  `GET /api/status` reports it, but no series carried it,
  so a Prometheus rule had to hardcode a copy of each
  endpoint's budget, which drifts the moment the config
  changes. The gauge carries the configured budget itself,
  matching the value `GET /api/status` reads as
  `max_latency_ms`, so the gauge and the API can never
  disagree. Omitted when the endpoint sets no budget —
  there is no default to report — but present whenever one
  is configured, even with no recorded latencies: the
  budget is config, not a reading, like
  `healthcheck_latency_p95_threshold_ms`, so the comparison
  has its right-hand side from the first scrape;
  `?endpoint=NAME` scopes it like every other series.
  Honest limits: it names the per-check budget only — how
  often checks actually breached it is not a series of its
  own (a breach is a failed check, counted in
  `healthcheck_checks_total`), and it is not a windowed
  percentile like the p95/p99 thresholds. Next: a
  `healthcheck_alert_cooldown_seconds` gauge — the
  re-page cooldown is config the API reports but no series
  carries either.

- **0.128.0** — `healthcheck_sla_target` gauge in
  `GET /metrics`: the gauge 0.127.0 promised.
  `healthcheck_sla_breach` says whether the endpoint is
  below its target in the current calendar month, but the
  target itself was not a series, so a Prometheus rule had
  to hardcode a copy of each endpoint's `sla_target`, which
  drifts the moment the config changes. The gauge carries
  the configured percentage itself — 99.9, not a 0-1 ratio,
  matching the value `GET /api/status` reads as
  `sla_target`, so the gauge and the API can never
  disagree. Omitted when the endpoint sets no target —
  there is no default to report — but present whenever one
  is configured, even with no counted checks this month:
  the target is config, not a reading, like
  `healthcheck_latency_p95_threshold_ms`, so the comparison
  has its right-hand side from the first scrape even while
  the breach gauge beside it is omitted for no data;
  `?endpoint=NAME` scopes it like every other series.
  Honest limits: it names the target only — the month's
  uptime itself is still not a series (the
  `healthcheck_uptime_ratio` gauges are rolling windows,
  not the calendar month the SLA is judged over). Next: a
  `healthcheck_max_latency_ms` gauge — the per-endpoint
  latency budget is config the API reports but no series
  carries either.

- **0.127.0** — `healthcheck_latency_p95_window_hours` gauge in
  `GET /metrics`: the gauge 0.126.0 promised. The threshold
  gauges say what the windowed p95/p99 are judged against,
  but the window they are judged over was not a series, so a
  scrape could not tell whether a latency series covered the
  default 24 hours, a configured default, or an endpoint's
  own `latency_p95_window_hours` override. The gauge carries
  the effective window — the endpoint's override when it sets
  one, else the configured default — resolved through the
  same `endpoint_p95_window_hours` helper `GET /api/status`
  reads as `latency_p95_window_hours`, so the gauge and the
  API can never disagree. Always present, like
  `healthcheck_alert_threshold`: the window is config, not a
  reading, so a never-checked endpoint still carries it;
  `?endpoint=NAME` scopes it like every other series. Honest
  limits: it names the window only — how many samples fell
  inside it is the summary's `_count`. Next: a
  `healthcheck_sla_target` gauge — `healthcheck_sla_breach`
  says whether the endpoint is below its target, but the
  target itself has no series either.

- **0.126.0** — `healthcheck_latency_p99_threshold_ms` gauge in
  `GET /metrics`: the gauge 0.125.0 promised.
  `healthcheck_latency_p99_alert` says whether the windowed p99
  breached, and `healthcheck_latency_ms{quantile="0.99"}` says
  what the p99 is, but the `latency_p99_threshold_ms` they are
  judged against was not a series, so a Prometheus rule had to
  hardcode a copy of each endpoint's config, which drifts the
  moment the config or a `--latency-p99-threshold` override
  changes. The gauge carries the configured threshold, from
  the same config value `GET /api/status` reads as
  `latency_p99_threshold_ms`, so the gauge and the API can
  never disagree, and a rule can fire on
  `healthcheck_latency_ms{quantile="0.99"} >
  healthcheck_latency_p99_threshold_ms`. Omitted when the
  endpoint sets no threshold — there is no default to report —
  but present whenever one is configured, even with no
  recorded latencies in the window: the threshold is config,
  not a reading, like `healthcheck_latency_p95_threshold_ms`,
  so the comparison has its right-hand side from the first
  scrape; `?endpoint=NAME` scopes it like every other series.
  Honest limits: it names the threshold only — the window it
  is judged over is still not a series. Next: a
  `healthcheck_latency_p95_window_hours` gauge — the window
  both latency alerts are judged over has no series either,
  so a rule still cannot see which window is in force.

- **0.125.0** — `healthcheck_latency_p95_threshold_ms` gauge in
  `GET /metrics`: the gauge 0.124.0 promised.
  `healthcheck_latency_p95_alert` says whether the windowed p95
  breached, and `healthcheck_latency_ms{quantile="0.95"}` says
  what the p95 is, but the `latency_p95_threshold_ms` they are
  judged against was not a series, so a Prometheus rule had to
  hardcode a copy of each endpoint's config, which drifts the
  moment the config or a `--latency-p95-threshold` override
  changes. The gauge carries the configured threshold, from
  the same config value `GET /api/status` reads as
  `latency_p95_threshold_ms`, so the gauge and the API can
  never disagree, and a rule can fire on
  `healthcheck_latency_ms{quantile="0.95"} >
  healthcheck_latency_p95_threshold_ms`. Omitted when the
  endpoint sets no threshold — there is no default to report —
  but present whenever one is configured, even with no
  recorded latencies in the window: the threshold is config,
  not a reading, like `healthcheck_alert_threshold`, so the
  comparison has its right-hand side from the first scrape;
  `?endpoint=NAME` scopes it like every other series. Honest
  limits: it names the threshold only — the window it is
  judged over is still not a series, and the p99 threshold
  has no gauge yet. Next: the
  `healthcheck_latency_p99_threshold_ms` twin — the p99 alert
  gauge has the same missing threshold.

- **0.124.0** — `healthcheck_alert_threshold` gauge in
  `GET /metrics`: the gauge 0.123.0 promised.
  `healthcheck_consecutive_failures` says how long the current
  failure streak is, and its docs say to alert when it reaches
  the endpoint's `alert_threshold` — but the threshold itself
  was not a series, so a Prometheus rule had to hardcode a copy
  of each endpoint's config, which drifts the moment the
  config, an `--alert-threshold` override, or the flap
  threshold behind the default changes. The gauge carries the
  effective threshold — the endpoint's own `alert_threshold`
  when set, else the flap threshold in effect, 3 by default —
  from the same fallback `GET /api/status` reads as
  `alert_threshold`, so the gauge and the API can never
  disagree, and a rule can fire on
  `healthcheck_consecutive_failures >=
  healthcheck_alert_threshold`. Always present, like the
  consecutive-failures gauge beside it: the threshold is
  config, not a reading, so a never-checked endpoint still
  carries it and the comparison has both sides from the first
  scrape; `?endpoint=NAME` scopes it like every other series.
  Honest limits: it names when the down alert fires, not when
  the endpoint flips DOWN — an `alert_threshold` below the flap
  threshold still cannot page before confirmation, and the
  flap threshold itself is not a separate series. Next: the
  `healthcheck_latency_p95_threshold_ms` gauge — the p95 alert
  gauge says whether the windowed p95 breached, but the
  threshold it was judged against is not a series either.


- **0.123.0** — `healthcheck_unconfirmed` gauge in
  `GET /metrics`: the gauge 0.122.0 promised. Maintenance and
  skipped completed the non-up/down states, but one state was
  still invisible to a scrape: a failed check below the flap
  threshold is recorded unconfirmed and still reads UP, so
  `healthcheck_up` is 1 for an endpoint accumulating failures
  exactly as for a genuinely healthy one, and no Prometheus
  rule could warn before the threshold confirms it down. The
  gauge reads the same `unconfirmed` flag on the latest
  recorded round that `GET /api/status` still reads as status
  UP — 1 when unconfirmed, 0 when the latest round was up,
  confirmed down, skipped, or maintenance — so the gauge and
  the API can never disagree, and crossing the threshold (or
  recovering) flips it back to 0. Omitted when the endpoint was
  never checked — no data is not unconfirmed, and not an
  all-clear either, same as the other boolean gauges;
  `?endpoint=NAME` scopes it like every other series. Honest
  limits: it is the latest recorded round's state, like the
  dashboard status — no flap-threshold series naming how many
  failures confirm the endpoint down, and no
  unconfirmed-since timestamp; the run length stays in
  `healthcheck_consecutive_failures` and `GET /api/status`.
  Next: the `healthcheck_alert_threshold` gauge — the
  consecutive-failures gauge says to alert when it reaches the
  endpoint's threshold, but the threshold itself is not a
  series, so a rule has to hardcode a copy of each endpoint's
  config.

- **0.122.0** — `healthcheck_skipped` gauge in `GET /metrics`:
  the twin 0.121.0 promised, completing the boolean-state audit.
  Up, the latency p95/p99 alerts, SLA breach, cert expiry
  warning, and maintenance all had gauges, but SKIPPED — the
  last non-up/down endpoint state — had none: `healthcheck_up`
  is omitted for a skipped endpoint exactly as for a maintenance
  or never-checked one, so a scrape could not tell an endpoint
  blocked on a down dependency from a deliberately paused one
  or from no data at all, and no Prometheus rule could alert on
  the dependency instead of paging for every dependent behind
  it. The gauge reads the same `skipped` flag on the latest
  recorded round that `GET /api/status` reads as status
  SKIPPED — 1 when skipped, 0 when the latest round was up,
  down, or maintenance — so the gauge and the API can never
  disagree, and the first real check after the dependency
  recovers flips it back to 0. Omitted when the endpoint was
  never checked — no data is not skipped, and not an all-clear
  either, same as the other boolean gauges; `?endpoint=NAME`
  scopes it like every other series. Honest limits: it is the
  latest recorded round's state, like the dashboard status —
  no `depends_on` label naming the blocking dependency and no
  skipped-since timestamp series; those stay in
  `GET /api/status`. Next: the `healthcheck_unconfirmed` gauge —
  a failure below the flap threshold still reads UP in
  `healthcheck_up`, so a scrape cannot see an endpoint
  accumulating unconfirmed failures before it confirms down.

- **0.121.0** — `healthcheck_maintenance` gauge in
  `GET /metrics`: auditing the boolean states for gauge coverage
  (up, latency p95/p99 alerts, SLA breach, cert expiry warning
  all have one) left the two non-up/down endpoint states with
  none: `healthcheck_up` is omitted for a MAINTENANCE endpoint
  exactly as for a SKIPPED or never-checked one, so a scrape
  could not tell a deliberately paused endpoint from a skipped
  one or from no data at all, and no Prometheus rule could
  suppress or annotate alerts during a maintenance window. The
  gauge reads the same `maintenance` flag on the latest recorded
  round that `GET /api/status` reads as status MAINTENANCE —
  1 in maintenance, 0 when the latest round was up, down, or
  skipped — so the gauge and the API can never disagree, and
  the first real check after the window flips it back to 0.
  Omitted when the endpoint was never checked — no data is not
  maintenance, and not an all-clear either, same as the other
  boolean gauges. Honest limits: it is the latest recorded
  round's state, like the dashboard status — an endpoint whose
  window has started but whose next round has not run yet still
  reads 0 until that round records it; no window schedule
  series. Next: the `healthcheck_skipped` twin, completing the
  boolean-state audit.

- **0.120.0** — `healthcheck_cert_expiry_warn_days` gauge in
  `GET /metrics`: auditing the boolean states for gauge coverage
  (up, latency p95/p99 alerts, SLA breach, and — since 0.119.0 —
  cert expiry warning all have one) left the cert threshold
  itself invisible to a scrape: the countdown and the warning
  were series, but not the `cert_expiry_warn_days` window the
  warning is judged against, so a Prometheus rule comparing
  `healthcheck_cert_expiry_days` against a threshold had to
  hardcode a copy of each endpoint's config and could drift
  from the window the monitor actually alerts on. The gauge
  renders the window in force (30 by default; fractional
  windows render as configured) beside the days and warning
  gauges, with the same omission rule — no recorded expiry
  (plain http/tcp, never checked, unreadable peer certificate)
  means no threshold series either, even when a window is
  configured. Honest limits: it is the configured threshold
  only — no alerted-at timestamp series; that stays in
  `GET /api/status` and `--cert-expiry-report`. Next: propose
  the next real thing from the project's purpose (not
  `GET /healthz` filtering — liveness is about the monitor,
  not an endpoint).

- **0.119.0** — `healthcheck_cert_expiry_warning` gauge in
  `GET /metrics`: the latency p95/p99 alerts and the SLA breach
  all had boolean Prometheus gauges (1 when breaching, 0 when
  inside), and cert expiry had the raw
  `healthcheck_cert_expiry_days` countdown, but the warning state
  itself — inside the endpoint's own `cert_expiry_warn_days`
  window, the boolean `GET /api/status` reports as
  `cert_expiry_warning` and the webhook pages on — had no series,
  so a Prometheus rule had to re-derive each endpoint's window
  from the days gauge and could drift from the window the monitor
  actually alerts on. The gauge reads the same
  `cert_expiring_soon` the API reads, with the same per-endpoint
  window (30 by default; an already-expired certificate counts,
  and exactly at the window edge warns), so the gauge and the
  API can never disagree. Omitted when no expiry was recorded —
  plain http/tcp, never checked, or an unreadable peer
  certificate — no data is not a warning, and not an all-clear
  either, same as the days gauge beside it. Honest limits: it is
  the current warning state only, like the other alert gauges —
  no warn-days or alerted-at timestamp series; those stay in
  `GET /api/status` and `--cert-expiry-report`. Next: propose
  the next real thing from the project's purpose (not
  `GET /healthz` filtering — liveness is about the monitor,
  not an endpoint).

- **0.118.0** — `healthcheck_sla_breach` gauge in
  `GET /metrics`: the p95 and p99 latency alerts both had
  Prometheus gauges (1 when breaching, 0 when inside), but the
  SLA breach — the oldest alert of the three, shown on the
  dashboard and in `GET /api/status`, sectioned in the digest,
  and paged by webhook — had no series at all, so a Prometheus
  rule could watch a latency breach while the monthly SLA
  breach was invisible to a scrape. The gauge reads the same
  `sla_report` row the API reports as `sla_breach`, for the
  calendar month pinned by the scrape time (the same rule
  `endpoint_sla_breach_text` uses), so the gauge and the API
  can never disagree. Omitted when the endpoint has no
  `sla_target` or no counted checks this month — no data is
  not a breach, same as the latency gauges, and last month's
  breach does not carry into this month's series. Honest
  limits: it is the current month's breach state only, like
  the latency gauges — no shortfall series and no
  alerted-at timestamp series; the shortfall stays in
  `GET /api/status` and `--sla-report`. Next: propose the
  next real thing from the project's purpose (not
  `GET /healthz` filtering — liveness is about the monitor,
  not an endpoint).

- **0.117.0** — `healthcheck_latency_p95_alert` gauge in
  `GET /metrics`: the p99 latency alert had a Prometheus gauge
  (1 when breaching, 0 when inside) but the older p95 alert did
  not, so a Prometheus rule could watch the tail breach while
  the p95 breach the dashboard and `GET /api/status` show was
  invisible to a scrape. The gauge reads the same
  `endpoint_latency_p95_alert` the API reports as
  `latency_p95_alert`, over the same per-endpoint window (its
  own `latency_p95_window_hours`, else the configured default),
  so the gauge and the API can never disagree. Omitted when the
  endpoint has no threshold or no recorded latencies in the
  window — no data is not a breach, same as the p99 gauge.
  Honest limits: it is the current breach state only, like the
  p99 gauge — no alerted-at timestamp series, and a scrape
  between crossings sees whatever state holds then. Next:
  propose the next real thing from the project's purpose (not
  `GET /healthz` filtering — liveness is about the monitor,
  not an endpoint).

- **0.116.0** — `?endpoint=NAME` filtering for the dashboard
  `GET /`: `GET /?endpoint=api` renders only that endpoint's
  table row and recent incidents, the last live surface that
  still showed the whole estate at once (deliberately not
  `GET /healthz` — liveness is about the monitor, not an
  endpoint), so a per-service bookmark or incident link shows
  one service without scrolling past the rest. The dashboard
  route matched the raw path, so any query string 404'd; it now
  matches the parsed path and takes the scoped endpoint from
  the shared `_scoped_endpoints` the `/api/*` reports,
  `GET /readyz`, and `GET /metrics` use, handed to the shared
  `render_dashboard`, so the row served is the same row the
  unfiltered dashboard carries and no other endpoint's row or
  incidents leak in. The status page sources section still
  lists what the static page merges, like the sources list a
  scoped `GET /api/status` keeps. An unknown name is a 400
  with a JSON error, like the other scoped endpoints, never an
  empty page a typo could read as "nothing configured".
  Honest limits: one endpoint at a time, no comma list, and a
  blank `?endpoint=` is treated as absent (the same `parse_qs`
  rule as the `/api/*` reports), so it renders every endpoint.
  The roadmap is exhausted again; every live surface that
  judges or renders endpoints now takes an endpoint name.
  Next: propose the next real thing from the project's purpose
  (not `GET /healthz` filtering — liveness is about the
  monitor, not an endpoint).

- **0.115.0** — `?endpoint=NAME` filtering for `GET /metrics`:
  `GET /metrics?endpoint=api` serves only that endpoint's
  Prometheus series. The 0.114.0 audit claimed every scoped live
  endpoint took an endpoint name, but `/metrics` still matched
  the raw path, so any query string 404'd and a per-service
  Prometheus job had to ingest (and pay cardinality for) the
  whole estate to watch one service. The scoped endpoint comes
  from the shared `_scoped_endpoints` the `/api/*` reports and
  `GET /readyz` use, handed to the shared `render_metrics`, so
  every series served is byte-identical to the one the unscoped
  scrape carries for that endpoint and no other endpoint's
  series leak in. An unknown name is a 400 with a JSON error,
  like the other scoped endpoints, never an empty scrape a typo
  could silently alert on nothing with. Honest limits: one
  endpoint at a time, no comma list, and a blank `?endpoint=`
  is treated as absent (the same `parse_qs` rule as the
  `/api/*` reports), so it serves every endpoint. Next:
  `?endpoint=NAME` filtering for the dashboard `GET /`, the
  last live surface that still judges the whole estate at once
  (deliberately not `GET /healthz` — liveness is about the
  monitor, not an endpoint).

- **0.114.0** — `?endpoint=NAME` filtering for `GET /readyz`:
  `GET /readyz?endpoint=api` judges only that endpoint's
  readiness, the live twin of the `--readyz --endpoint NAME`
  scoping (0.113.0), so a load balancer or supervisor can gate
  on one service being checked and fresh without another
  endpoint's pending first check — or its stale loop — failing
  the gate, and another endpoint's fresh check cannot mask the
  named one's staleness. The scoped endpoint comes from the
  shared `_scoped_endpoints` the `/api/*` reports use, handed
  to the shared `readyz_payload`, so the payload shape is
  unchanged and `endpoints` / `checked_endpoints` count only
  the endpoint named; the pending list, `last_check_at`, and
  the staleness window all judge it alone — the window is
  three times its own check interval (its `check_interval_s`,
  else the global), not three times the estate's longest. An
  unknown name is a 400 with a JSON error, like the other
  scoped endpoints, never a payload for nothing a typo could
  pass a gate with. Honest limits: one endpoint at a time, no
  comma list, and a blank `?endpoint=` is treated as absent
  (the same `parse_qs` rule as the `/api/*` reports), so it
  judges every endpoint. The roadmap is exhausted again; every
  one-shot flag and every scoped live endpoint now takes an
  endpoint name. Next: `?endpoint=NAME` filtering for
  `GET /healthz` is deliberately not it — liveness is about
  the monitor, not an endpoint — so propose the next real
  thing from the project's purpose.

- **0.113.0** — `--endpoint NAME` scoping for `--readyz`:
  `--readyz --endpoint api` judges only that endpoint's
  readiness, the probe twin of the `--status` scoping
  (0.105.0), so a deploy script can gate on one service being
  checked and fresh without another endpoint's pending first
  check — or its stale loop — failing the gate. The scoped
  endpoint is the same filter the one-shot reports apply,
  handed to the shared `readyz_payload_from_history`, so the
  payload shape is unchanged and `endpoints` /
  `checked_endpoints` count only the endpoint named; the
  pending list, `last_check_at`, and the staleness window all
  judge it alone — the window is three times its own check
  interval (its `check_interval_s`, else the global), not
  three times the estate's longest, and another endpoint's
  fresh check cannot mask its staleness. `started_at` stays
  the earliest recorded check overall, the monitor-start
  lower bound the unscoped flag reports. An unknown name is a
  usage error (exit 2), like the reports, never a payload for
  nothing a typo could pass a gate with. Honest limits: one
  endpoint at a time, no comma list, and this scopes the
  one-shot flag only — `GET /readyz` still judges every
  configured endpoint. Next: `?endpoint=NAME` filtering for
  `GET /readyz`, the live twin of this scoping.

- **0.112.0** — `--endpoint NAME` scoping for
  `--cert-expiry-alert`: `--cert-expiry-alert --endpoint api`
  evaluates only that endpoint's certificate expiry, the
  cert-expiry twin of the `--latency-p99-alert` scoping
  (0.111.0), so a cron job can page for one service without
  alerting on the rest of the estate. The scoped endpoints are
  the same filter the one-shot reports apply, handed to the
  shared `CertExpiryAlerter`, so the payload, the per-endpoint
  webhook routing, and the one-alert-per-certificate record
  are unchanged — another endpoint's expiring certificate
  neither pages nor is recorded as alerted by a run that named
  one service, and scoping to an endpoint outside its warning
  window, or with no certificate, sends nothing. An unknown
  name is a usage error (exit 2, nothing sent), like the
  reports, and it is checked before the no-webhook early
  return, so a typo cannot pass silently just because nothing
  could have been sent anyway. Honest limits: one endpoint at
  a time, no comma list, and this scopes which endpoints are
  evaluated, not the history read; a scoped endpoint with no
  webhook route of its own still sends nothing. The roadmap
  is exhausted again; every one-shot alert and report now
  takes `--endpoint NAME`. Next: `--endpoint NAME` scoping
  for the one-shot `--readyz` probe.

- **0.111.0** — `--endpoint NAME` scoping for
  `--latency-p99-alert`: `--latency-p99-alert --endpoint api`
  evaluates only that endpoint's windowed p99 breach, the p99
  twin of the `--latency-p95-alert` scoping (0.110.0), so a cron
  job can page for one service without alerting on the rest of
  the estate. The scoped endpoints are the same filter the
  one-shot reports apply, handed to the shared
  `LatencyP99Alerter`, so the payload, the per-endpoint webhook
  routing, and the one-alert-per-crossing record are unchanged
  — another endpoint's breach neither pages nor is recorded
  as alerted by a run that named one service, and scoping to
  a met or threshold-less endpoint sends nothing. An unknown
  name is a usage error (exit 2, nothing sent), like the
  reports, and it is checked before the no-webhook early
  return, so a typo cannot pass silently just because nothing
  could have been sent anyway. Honest limits: one endpoint at
  a time, no comma list, and this scopes which endpoints are
  evaluated, not the history read; a scoped endpoint with no
  webhook route of its own still sends nothing. The roadmap
  is exhausted again; `--endpoint NAME` does not scope the
  one-shot `--cert-expiry-alert` yet (it is rejected there),
  so that is the natural next parity item. Next:
  `--endpoint NAME` scoping for `--cert-expiry-alert`.

- **0.110.0** — `--endpoint NAME` scoping for
  `--latency-p95-alert`: `--latency-p95-alert --endpoint api`
  evaluates only that endpoint's windowed p95 breach, the p95
  twin of the `--sla-alert` scoping (0.109.0), so a cron job
  can page for one service without alerting on the rest of the
  estate. The scoped endpoints are the same filter the
  one-shot reports apply, handed to the shared
  `LatencyP95Alerter`, so the payload, the per-endpoint webhook
  routing, and the one-alert-per-crossing record are unchanged
  — another endpoint's breach neither pages nor is recorded
  as alerted by a run that named one service, and scoping to
  a met or threshold-less endpoint sends nothing. An unknown
  name is a usage error (exit 2, nothing sent), like the
  reports, and it is checked before the no-webhook early
  return, so a typo cannot pass silently just because nothing
  could have been sent anyway. Honest limits: one endpoint at
  a time, no comma list, and this scopes which endpoints are
  evaluated, not the history read; a scoped endpoint with no
  webhook route of its own still sends nothing. The roadmap
  is exhausted again; `--endpoint NAME` does not scope the
  one-shot `--latency-p99-alert` yet (it is rejected there),
  so that is the natural next parity item. Next:
  `--endpoint NAME` scoping for `--latency-p99-alert`.

- **0.109.0** — `--endpoint NAME` scoping for `--sla-alert`:
  `--sla-alert 2026-11 --endpoint api` evaluates only that
  endpoint's monthly SLA breach, the alert twin of the
  `--sla-report` scoping (0.108.0), so a cron job can page
  for one service without alerting on the rest of the estate.
  The scoped endpoints are the same filter the one-shot
  reports apply, handed to the shared `SlaBreachAlerter`, so
  the payload, the per-endpoint webhook routing, and the
  one-alert-per-endpoint-per-month record are unchanged —
  another endpoint's breach neither pages nor is recorded as
  alerted by a run that named one service, and scoping to a
  met or target-less endpoint sends nothing. An unknown name
  is a usage error (exit 2, nothing sent), like the reports,
  and it is checked before the no-webhook early return, so a
  typo cannot pass silently just because nothing could have
  been sent anyway. Honest limits: one endpoint at a time,
  no comma list, and this scopes which endpoints are
  evaluated, not the history read; a scoped endpoint with no
  webhook route of its own still sends nothing. The roadmap
  is exhausted again; `--endpoint NAME` does not scope the
  one-shot `--latency-p95-alert` yet (it is rejected there),
  so that is the natural next parity item. Next:
  `--endpoint NAME` scoping for `--latency-p95-alert`.

- **0.108.0** — `--endpoint NAME` scoping for `--sla-report`:
  `--sla-report 2026-11 --endpoint api` prints only that
  endpoint's row of the monthly SLA report, the CLI twin of
  `GET /api/sla?endpoint=NAME` (0.107.0) and the last one-shot
  report that still printed every endpoint, so the CLI reports
  now scope uniformly. The scoped report is the shared
  `sla_report` over just the named endpoint, so the text, CSV,
  and JSON rows are the same rows the unfiltered report and
  the filtered live endpoint serve, and the breaches list
  names only the row served — filtering to a met endpoint
  never carries another endpoint's breach along. `--sla-out`
  writes the scoped output the same way. An unknown name is a
  usage error (exit 2, nothing printed), like the other
  reports, never an empty report a typo could pass with.
  Honest limits: one endpoint at a time, no comma list, and
  this scopes the rows printed, not the history read. The
  roadmap is exhausted again; `--endpoint NAME` does not
  scope the one-shot `--sla-alert` yet (it is rejected
  there), so that is the natural next parity item. Next:
  `--endpoint NAME` scoping for `--sla-alert`.

- **0.107.0** — `?endpoint=NAME` filtering for `GET /api/sla`:
  `GET /api/sla?endpoint=api` (with or without
  `?month=YYYY-MM`) serves only that endpoint's row of the
  monthly SLA report, the last `/api/*` report that still
  served every endpoint, so the live API now scopes uniformly.
  The scoped payload is the shared `sla_snapshot` over just the
  named endpoint, so the row is the same row the unfiltered
  payload serves and the breaches list names only the row
  served — filtering to a quiet endpoint never carries another
  endpoint's breach along. An unknown name is a 400 with a JSON
  error, like `GET /api/status` and the other reports, never an
  empty payload a typo could pass a gate with; a known endpoint
  with a bad month is still the same bad-month 400. The six
  duplicated `?endpoint=` blocks in the handler (status,
  latency-p95, latency-p99, uptime, downtime, cert-expiry) are
  now one shared `_scoped_endpoints` helper that `/api/sla`
  uses too, so the scoping rule lives in one place. Honest
  limits: one endpoint at a time, no comma list, and this
  scopes the rows served, not the history read. The roadmap is
  exhausted again; `--endpoint NAME` does not scope the
  one-shot `--sla-report` yet (it is rejected there), so that
  is the natural next parity item. Next: `--endpoint NAME`
  scoping for `--sla-report`.

- **0.106.0** — `?endpoint=NAME` filtering for
  `GET /api/status`: `GET /api/status?endpoint=api` serves only
  that endpoint's row of the same JSON payload, so a script
  polling the live endpoint can ask for one service the way
  `--status --endpoint api` (0.105.0) already could, without
  parsing (or being failed by) the rest of the estate. The
  scoped payload is built by the shared `status_snapshot` over
  just the named endpoint, so the row is the same row the
  unfiltered payload serves — status page sources, the p95
  window, and the live alert records still pass through — and
  an unknown name is a 400 with a JSON error, like
  `GET /api/incidents` and the other `/api/*` reports, never
  an empty payload a typo could pass a gate with. Honest
  limits: this scopes the rows served, not the work done —
  history is still read whole — and it is one endpoint at a
  time, no comma list. The roadmap is exhausted again; the
  natural next item is `?endpoint=NAME` filtering for
  `GET /api/sla`, the one report endpoint that still serves
  every endpoint (its breaches list would then name only the
  row served), so the live API scopes uniformly. Next:
  `?endpoint=` for `GET /api/sla`.

- **0.105.0** — `--endpoint NAME` scoping for the one-shot
  `--status` flag: `--status --endpoint api` prints only that
  endpoint's row of the same JSON payload `GET /api/status`
  serves, and the exit code judges only that endpoint — 0 when
  it is UP or in MAINTENANCE, 1 when it is DOWN, SKIPPED, or
  UNKNOWN — so a script can gate on one service without parsing
  (or being failed by) the rest of the estate, the way the
  reports already scope with `--endpoint`. The scoped payload
  is built by the shared `status_payload_from_history` over
  just the named endpoint, so the row is the same row the
  unscoped flag and the live endpoint serve (status page
  sources and the p95 window still pass through), and an
  unknown name is a usage error (exit 2, nothing printed),
  like the reports — never an empty payload, which would exit
  0 and let a typo pass a gate. `--endpoint` with neither
  `--status` nor a report is still a usage error. Honest
  limits: the live `GET /api/status` has no `?endpoint=` filter
  yet, so the scoped row can only be had from the flag; and the
  snapshot limits from 0.104.0 still apply (no live alert
  records, persisted history rather than a live monitor). The
  roadmap is exhausted again; the natural next item is
  `?endpoint=NAME` filtering for `GET /api/status`, so a script
  polling the live endpoint can ask for one endpoint the way
  the flag now can. Next: `?endpoint=` for `GET /api/status`.

- **0.104.0** — One-shot status check: `--status` prints the same
  JSON payload `GET /api/status` serves — `generated_at` and the
  per-endpoint status, uptime (all-time / 24h / 7d / 30d),
  downtime, latency and percentiles, incidents, and the rest —
  from the persisted history (needs `history_file` in the config,
  or `--history-file`), and exits 0 when every endpoint is UP or
  in MAINTENANCE, 1 when any is DOWN, SKIPPED, or UNKNOWN (never
  checked), following the `--check` convention, so a script can
  read the full status, and gate on the exit code, without
  starting the monitor or scraping the dashboard. The payload
  comes from the shared `status_snapshot` the route serves (via
  `status_payload_from_history`, the twin of
  `healthz_payload_from_history` / `readyz_payload_from_history`),
  with the config's status page sources and p95 window
  (`latency_p95_window_hours` / `--latency-p95-default-window-hours`)
  passed through, so the flag and the endpoint can never disagree
  about the same history. Honest limits: a snapshot carries no
  live alert records, so the alert-fired fields
  (`sla_breach_alerted_at`, `cert_expiry_alerted_at`,
  `latency_p95_alerted_at`, `latency_p99_alerted_at`,
  `last_alerted_at`, `alert_cooldown_remaining_s`) are `null`,
  like the static status page — the history file does not record
  when an alert fired; the flag judges the persisted history, not
  a live monitor, so a wedged monitor's last save still prints
  (use `--readyz`'s staleness window to judge that); and the exit
  code follows the snapshot status, so an unconfirmed failure
  below the flap threshold still shows UP and exits 0, exactly as
  `GET /api/status` reports it — `--check` is the flag that fails
  on a single failed check. The roadmap is exhausted again; the
  natural next item is `--endpoint NAME` scoping for `--status`,
  so a script can ask for one endpoint's status the way the
  reports already can. Next: `--endpoint` scoping for `--status`.

- **0.103.0** — One-shot liveness check: `--healthz` prints the
  same JSON payload `GET /healthz` serves — `status`, the running
  `version`, `started_at`, `uptime_seconds`, and the number of
  `endpoints` watched — from the config and the persisted
  history (needs `history_file` in the config, or
  `--history-file`, for a measured uptime), and exits 0 when the
  status is ok, 1 when it is not, following the
  `--check`/`--readyz` convention, so a deploy script or CI can
  probe liveness from the exit code as well as the JSON, without
  starting the monitor or scraping the dashboard. Like the live
  endpoint, the status is ok whatever the monitored endpoints'
  state — a DOWN endpoint, and even a stale history, still
  reports ok, because staleness is readiness's question
  (`--readyz`), not liveness's. The payload comes from the
  shared `healthz_payload` the route serves (via
  `healthz_payload_from_history`, the twin of
  `readyz_payload_from_history`), so the flag and the endpoint
  can never disagree about the same history. Honest limits: the
  persisted history carries no start time, so `started_at` is
  the earliest recorded check — a lower bound on when the
  monitor actually started, not the true start (the bounded
  history can truncate an older past), and with no history file
  configured there is nothing to measure from, so `started_at`
  is now and the uptime is 0; and a one-shot flag cannot prove a
  separate monitor process is alive right now — it proves the
  config loads and the installed code runs, and reports the
  payload that process would serve, so use `GET /healthz` (or
  `--readyz`'s staleness window) to judge a running monitor.
  The roadmap is exhausted again; the natural next item is a
  one-shot `--status` flag, the same payload `GET /api/status`
  serves, so a script can read the full status without scraping
  the dashboard. Next: one-shot `--status` flag.

- **0.102.0** — One-shot readiness check: `--readyz` prints the
  same JSON payload `GET /readyz` serves — `status`, the running
  `version`, `started_at`, `uptime_seconds`, `endpoints`,
  `checked_endpoints`, `pending_endpoints`, `last_check_at`,
  `staleness_seconds`, `staleness_threshold_seconds`, and `reason`
  — from the persisted history (needs `history_file` in the
  config, or `--history-file`), and exits 0 when the monitor is
  ready, 1 when it is not, so a deploy script or CI can probe
  readiness from the exit code as well as the JSON, without
  starting the monitor or scraping the dashboard. The payload
  comes from the shared `readyz_payload` the route serves, so
  the flag and the endpoint can never disagree about the same
  history. Honest limits: the persisted history carries no start
  time, so `started_at` is the earliest recorded check — a lower
  bound on when the monitor actually started, not the true start
  (the bounded history can truncate an older past); and the flag
  judges the persisted history, not the live loop, so a monitor
  that wedged after its last save still looks ready until the
  staleness window passes, and with no history file configured
  there is no history to judge, so it always reports not-ready.
  The roadmap is exhausted again; the natural next item is a
  one-shot `--healthz` flag, the liveness twin of `--readyz`, so
  a deploy script can ask whether the monitor process is alive
  without starting one. Next: one-shot `--healthz` flag.

- **0.101.0** — Staleness-aware readiness: `GET /readyz` also
  goes not-ready (503) when no check has completed recently —
  no recorded check within three times the longest effective
  check interval (an endpoint's own `check_interval_s` when it
  has one, else the global `interval_seconds`) — so a checker
  loop that wedges after its first cycle is detected too, not
  only one that never ran at all. The payload gains
  `last_check_at` (the newest recorded check since the monitor
  started, `null` when none), `staleness_seconds` (how long ago
  that was), and `staleness_threshold_seconds` (the window, three
  times the longest interval), and the `reason` names the
  staleness when it fires ("checks are stale: last check 580s
  ago (threshold 90s)"). Readiness is still about the monitor,
  not the monitored endpoints: a DOWN endpoint still counts as
  checked, a skipped check still counts, and a maintenance
  check counts too — an endpoint in a long maintenance window
  is recorded each round, so it never makes the monitor look
  wedged. The threshold follows the interval in effect: the
  global interval is shared with the dashboard server across
  SIGHUP reloads, like the p95 window, so a reload that changes
  it applies without a restart. Honest limits: it proves a
  check completed recently, not that every endpoint was checked
  recently — a loop that checks one fast endpoint while
  another's checks silently stop still reports ready; and a
  check slower than three times its own interval looks stale
  even though the loop is running. The roadmap is exhausted
  again; the natural next item is a one-shot `--readyz` flag, so
  a deploy script can probe readiness without starting the
  monitor. Next: one-shot `--readyz` readiness check.

- **0.100.0** — `GET /readyz` readiness endpoint on the dashboard
  server: it answers 200 with a small JSON payload — `status`,
  the running `version`, `started_at` (epoch seconds, when the
  monitor started), `uptime_seconds`, the number of `endpoints`
  watched, `checked_endpoints`, `pending_endpoints`, and a
  `reason` — once every configured endpoint has a check recorded
  since the monitor started, and 503 with the same payload
  before that, so a supervisor or load balancer can tell a
  monitor whose checker loop never ran (or wedged before its
  first round) from one that is actually checking, the one thing
  `GET /healthz` cannot say. Readiness is about the monitor,
  not the monitored endpoints: a DOWN endpoint still counts as
  checked, so a failing service never makes the monitor itself
  look unready, and a skipped check counts too — the loop
  reached that endpoint and deliberately did not probe it. The
  payload comes from the shared `readyz_payload` the route
  serves, and the start time is captured in `run_forever`
  before the checker thread starts, so a check from the first
  round is never older than the start time it is measured
  against. The payload reports the same `__version__`
  `--version` prints and `GET /healthz` reports, so the flag
  and both endpoints can never disagree. Honest limits: it
  proves the loop completed at least one full cycle — a loop
  that wedges after that still reported ready until 0.101.0 made
  readiness staleness-aware, and history
  loaded from disk at startup is stale, so a check recorded
  before this run started does not count. The roadmap is
  exhausted again; the natural next item is staleness-aware
  readiness, so a loop that wedges after its first cycle is
  detected too. Next: staleness-aware readiness.

- **0.99.0** — `--version` flag: it prints `healthcheck 0.99.0`
  and exits 0, using argparse's version action, so it answers
  during argument parsing — before the config file is loaded, so
  a missing or broken config cannot stop it, and before any other
  flag is acted on, so `--version --once` still just prints the
  version and never starts the monitor. The printed version is
  the same `__version__` `GET /healthz` reports, so the flag and
  the liveness endpoint can never disagree. Honest limits: it
  only names the installed code — it says nothing about whether
  the running monitor is that version, or whether the config it
  would load is valid. The roadmap is exhausted again; the
  natural next item is a `GET /readyz` readiness endpoint, so a
  supervisor can tell a wedged checker loop from a live one —
  the one thing `GET /healthz` cannot say. Next: a `GET /readyz`
  readiness endpoint.

- **0.98.0** — `GET /healthz` liveness endpoint on the dashboard
  server: it answers 200 with a small JSON payload — `status`,
  the running `version`, `started_at` (epoch seconds, when the
  monitor started), `uptime_seconds`, and the number of
  `endpoints` watched — while the monitor process is alive,
  whatever the monitored endpoints' state, so a supervisor, a
  load balancer, or a second healthcheck instance can probe the
  monitor itself without parsing the dashboard or tripping over
  an endpoint that happens to be DOWN. The payload comes from
  the shared `healthz_payload` the route serves, and the start
  time is captured when the server starts. Honest limits: it
  proves the process is alive and serving HTTP — a wedged
  checker loop still serves 200, so it says nothing about
  whether checks are actually running; and `uptime_seconds`
  never goes negative if the clock steps backwards. The
  roadmap is exhausted again; the natural next item is a
  `--version` flag, so a deploy script can ask the installed
  healthcheck what version it is. Next: a `--version` flag.

- **0.97.0** — `--endpoint NAME` filter for the one-shot
  `--latency-p99-report`: the text, CSV, and JSON reports scoped
  to one endpoint — an unknown name is a usage error (exit
  2) naming the name, like `--incidents` — reusing the
  existing `--endpoint` flag, so `--endpoint` without
  `--incidents`, `--uptime-report`, `--downtime-report`,
  `--cert-expiry-report`, `--latency-p95-report`, or
  `--latency-p99-report` is still a usage error. It scopes
  the shared `latency_p99_snapshot` the report builds on, so
  the text report, the CSV, and the JSON — built on the
  shared `latency_p99_report_payload` — all agree with each
  other and with the filtered live endpoint, and the summary
  counts only the rows actually served, verified by a
  live-server smoke test that compares the filtered CLI JSON
  against `GET /api/latency-p99?endpoint=NAME`. Honest
  limits: the report reads the recorded history — an
  endpoint with no checks in the window shows no data; it
  never probes live. The one-shot `--endpoint` series is
  now complete: every report with a live filtered twin can
  be scoped the same way.

- **0.96.0** — `--endpoint NAME` filter for the one-shot
  `--latency-p95-report`: the text, CSV, and JSON reports scoped
  to one endpoint — an unknown name is a usage error (exit
  2) naming the name, like `--incidents` — reusing the
  existing `--endpoint` flag, so `--endpoint` without
  `--incidents`, `--uptime-report`, `--downtime-report`,
  `--cert-expiry-report`, or `--latency-p95-report` is still
  a usage error. It scopes the shared `latency_p95_snapshot`
  the report builds on, so the text report, the CSV, and the
  JSON — built on the shared `latency_p95_report_payload` —
  all agree with each other and with the filtered live
  endpoint, and the summary counts only the rows actually
  served, verified by a live-server smoke test that compares
  the filtered CLI JSON against
  `GET /api/latency-p95?endpoint=NAME`. Honest limits: the
  report reads the recorded history — an endpoint with no
  checks in the window shows no data; it never probes live.
  Next: an `--endpoint NAME` filter for the one-shot
  `--latency-p99-report`, so the p99 export can be scoped
  the same way.

- **0.95.0** — `--endpoint NAME` filter for the one-shot
  `--cert-expiry-report`: the text, CSV, and JSON reports scoped
  to one endpoint — an unknown name is a usage error (exit
  2) naming the name, like `--incidents` — reusing the
  existing `--endpoint` flag, so `--endpoint` without
  `--incidents`, `--uptime-report`, `--downtime-report`, or
  `--cert-expiry-report` is still a usage error. It scopes
  the shared `cert_expiry_snapshot` the report builds on, so
  the text report, the CSV, and the JSON — built on the
  shared `cert_expiry_report_payload` — all agree with each
  other and with the filtered live endpoint, and the summary
  counts only the rows actually served, verified by a
  live-server smoke test that compares the filtered CLI JSON
  against `GET /api/cert-expiry?endpoint=NAME`. Honest
  limits: the report reads the recorded history — a
  certificate renewed since the last check still shows the
  old expiry until the next check runs; it never probes
  live. Next: an `--endpoint NAME` filter for the one-shot
  `--latency-p95-report`, so the p95 export can be scoped
  the same way.

- **0.94.0** — `--endpoint NAME` filter for the one-shot
  `--downtime-report`: the text, CSV, and JSON reports scoped
  to one endpoint — an unknown name is a usage error (exit
  2) naming the name, like `--incidents` — reusing the
  existing `--endpoint` flag, so `--endpoint` without
  `--incidents`, `--uptime-report`, or `--downtime-report`
  is still a usage error. It scopes the shared
  `downtime_snapshot` the report builds on, so the text
  report, the CSV, and the JSON — built on the shared
  `downtime_report_payload` — all agree with each other and
  with the filtered live endpoint, and the Total row sums
  only the rows actually served, verified by a live-server
  smoke test that compares the filtered CLI JSON against
  `GET /api/downtime?endpoint=NAME`. Honest limits: the
  report reads the recorded history — an outage still open
  at the last recorded check accrues downtime to the report
  time; it never probes live. Next: an `--endpoint NAME`
  filter for the one-shot `--cert-expiry-report`, so the
  cert-expiry export can be scoped the same way.

- **0.93.0** — `--endpoint NAME` filter for the one-shot
  `--uptime-report`: the text, CSV, and JSON reports scoped
  to one endpoint — an unknown name is a usage error (exit
  2) naming the name, like `--incidents` — reusing the
  existing `--endpoint` flag, so `--endpoint` without
  `--incidents` or `--uptime-report` is still a usage error.
  It scopes the shared `uptime_snapshot` the report builds
  on, so the text report, the CSV, and the JSON — built on
  the shared `uptime_report_payload` — all agree with each
  other and with the filtered live endpoint, verified by a
  live-server smoke test that compares the filtered CLI JSON
  against `GET /api/uptime?endpoint=NAME`. Honest limits:
  the report reads the recorded history — an outage still
  open at the last recorded check accrues downtime to the
  report time; it never probes live. Next: an `--endpoint
  NAME` filter for the one-shot `--downtime-report`, so the
  downtime export can be scoped the same way.

- **0.92.0** — `?endpoint=NAME` filter for `GET /api/uptime`:
  the rolling-window uptime summary as JSON, filtered to one
  endpoint — an unknown name is a 400 with a JSON error, like
  `GET /api/downtime` and `GET /api/cert-expiry` — so a script
  can poll one endpoint's uptime instead of the whole estate.
  It reuses the shared `uptime_report_payload` the JSON export
  reads, so the endpoint, the CLI export, the text report, and
  the dashboard can never disagree. Honest limits: the endpoint
  reads the recorded history — an outage still open at the last
  recorded check accrues downtime to the request time; it never
  probes live. Next: an `--endpoint NAME` filter for the
  one-shot `--uptime-report`, so the CLI report can be scoped
  to one endpoint the same way the live endpoint now can.

- **0.91.0** — `--uptime-format csv` / `json` export for
  the one-shot `--uptime-report`: the same rows as the text
  report — per endpoint, with the uptime % and downtime per
  window as numbers in the CSV, plus the SLA target, the 30-day
  verdict, and the shortfall; the full snapshot rows in the
  JSON — from the same shared `uptime_snapshot` `GET
  /api/uptime` reads, so the export can never disagree with
  it. The JSON is the same payload the live endpoint serves,
  built on the shared `uptime_report_payload` the endpoint
  now uses too, so the CLI export, the endpoint, and the text
  report all read one payload builder. The text report itself
  already built on `uptime_snapshot` — the text it prints is
  unchanged, verified byte-identical against the pre-change
  output. `--uptime-out PATH` writes the export to a file
  instead; a format without the report flag is a usage error,
  like the downtime export. Honest limits: the export reads the
  recorded history — an outage still open at the last recorded
  check accrues downtime to the report time; it never probes
  live. Next: a `?endpoint=NAME` filter for `GET /api/uptime`,
  like `GET /api/downtime` and `GET /api/cert-expiry` already
  have, so a script can poll one endpoint's uptime instead of
  the whole estate.

- **0.90.0** — `--downtime-format csv` / `json` export for
  the one-shot `--downtime-report`: the same rows as the text
  report — per endpoint plus the total across endpoints, with
  the downtime per window as numbers in seconds in the CSV
  (plus a Total row), the full snapshot rows plus the total in
  the JSON — from the same shared `downtime_snapshot` `GET
  /api/downtime` reads, so the export can never disagree with
  it. The JSON is the same payload the live endpoint serves,
  built on the shared `downtime_report_payload` the endpoint
  now uses too, so the CLI export, the endpoint, and the text
  report all read one payload builder. The text report itself
  now builds on `downtime_snapshot` too, where it used to
  build on `uptime_snapshot` — the text it prints is unchanged.
  `--downtime-out PATH` writes the export to a file instead; a
  format without the report flag is a usage error, like the
  cert-expiry export. Honest limits: the export reads the
  recorded history — an outage still open at the last recorded
  check accrues downtime to the report time; it never probes
  live. Next: a `--uptime-format csv` / `json` export for
  `--uptime-report`, the last one-shot report with no CSV/JSON
  export.

- **0.89.0** — `--cert-expiry-format csv` / `json` export for
  the one-shot `--cert-expiry-report`: the same rows as the text
  report — soonest first, with the expiry epoch and days
  remaining as numbers in the CSV, the full snapshot rows plus
  the summary counts in the JSON — from the same shared
  `cert_expiry_snapshot` the dashboard and `GET /api/cert-expiry`
  read, so the export can never disagree with them. The JSON is
  the same payload the live endpoint serves, built on the shared
  `cert_expiry_report_payload` the endpoint already used, so the
  CLI export, the endpoint, the text report, and the dashboard
  all read one payload builder. `--cert-expiry-out PATH` writes
  the export to a file instead; a format without the report flag
  is a usage error, like the latency-p95/p99 exports. Honest
  limits: the export reads the last recorded check per endpoint
  — a certificate renewed since the last check still shows the
  old expiry until the next check runs; it never probes live.
  Next: a `--downtime-format csv` / `json` export for
  `--downtime-report`, so the outage load can go into a
  spreadsheet or a script too — then the same for
  `--uptime-report`, which still has no export. (The "last
  one-shot report" wording here was off: the uptime report was
  still missing its export; that lands in 0.91.0.)

- **0.88.0** — `GET /api/cert-expiry` live endpoint mirroring
  `--cert-expiry-report`: the certificate-expiry figures as
  JSON — per endpoint, plus the summary counts of expired,
  expiring soon, ok, and unknown — served live from the
  persisted history, so a script can poll the cert estate
  instead of re-running the export. `?endpoint=NAME` filters to
  one endpoint (an unknown name is a 400 with a JSON error, like
  `GET /api/incidents`); the summary then counts only the rows
  served. It reuses the same `cert_expiry_snapshot` the text
  report builds on — and the summary counts now live in one
  shared `cert_expiry_summary` helper the text report and the
  payload both read, so the endpoint and the text report can
  never disagree. Honest limits: the endpoint reads
  the last recorded check per endpoint — a certificate renewed
  since the last check still shows the old expiry until the
  next check runs; it never probes live. Next: a
  `--cert-expiry-format csv` / `json` export for the one-shot
  report, reusing the endpoint's payload builder, so the report
  can go into a spreadsheet or a script.

- **0.87.0** — `GET /api/downtime` live endpoint mirroring
  `--downtime-report`: the rolling-window downtime figures as
  JSON — per endpoint, plus a total across endpoints — served
  live from the persisted history, so a script can poll the
  outage load instead of re-running the export.
  `?endpoint=NAME` filters to one endpoint (an unknown name is
  a 400 with a JSON error, like `GET /api/incidents`); the
  total then sums only the rows served. It reuses the same
  `downtime_snapshot` the text report builds on — which itself
  reads the same `uptime_snapshot` `GET /api/uptime` serves —
  so the endpoint, the text report, and the uptime API can
  never disagree. Honest limits: an ongoing outage accrues
  downtime to the request time, so its figure moves between
  polls; two endpoints down at once count once each in the
  total. Next: a `GET /api/cert-expiry` live endpoint
  mirroring `--cert-expiry-report`, the last one-shot report
  with no live twin, so a script can poll the cert estate
  instead of re-running the export.

- **0.86.0** — `GET /api/latency-p99` live endpoint mirroring
  `GET /api/latency-p95`: the windowed p99 latency report as
  JSON — the same payload as `--latency-p99-report
  --latency-p99-format json` — served live from the persisted
  history, so a script can poll the p99 state instead of
  re-running the export. `?endpoint=NAME` filters to one
  endpoint (an unknown name is a 400 with a JSON error, like the
  p95 endpoint's) and `?window_hours=N` looks back N hours
  instead of the configured default window — the same window the
  p95 is judged over, so the two endpoints can never disagree
  about the window — with an explicit per-call window winning
  over a per-endpoint override too. A bad window is a 400 with a
  JSON error. It reuses the export's payload builder, so the
  endpoint and the JSON export can never disagree. Honest
  limits: the p99 only sees what the persisted history kept
  (`history` checks per endpoint, so a thin history makes the
  p99 jumpy — with few checks the p99 is just the slowest one).

- **0.85.0** — `--latency-p99-report` one-shot report (text /
  CSV / JSON) mirroring `--latency-p95-report`: print every
  endpoint's windowed p99 latency over the configured window
  against its `latency_p99_threshold_ms` from the persisted
  history — alerting first (worst overage first), with a summary
  line — from the same shared `latency_p99_snapshot` the
  dashboard and the digest read, so the report can never
  disagree with them. `--latency-p99-format csv` / `json`
  exports the same rows as CSV or JSON (the CSV carries the
  window, the p99, threshold, and overage as numbers; the JSON
  carries the full snapshot rows plus the summary counts), with
  `--latency-p99-out PATH` to write it to a file instead, and
  `--latency-p99-window-hours N` to look back N hours instead
  of the configured default window — an explicit per-call window
  wins over a per-endpoint override too, like the p95 report's.
  A bad window is a usage error from the flag, like the p95
  report's. Honest limits: the p99 only sees what the persisted
  history kept (`history` checks per endpoint, so a thin history
  makes the p99 jumpy — with few checks the p99 is just the
  slowest one); there is no `GET /api/latency-p99` yet, so the
  live view of the p99 estate is the dashboard and `GET
  /api/status`, not a pollable endpoint. Next: a `GET
  /api/latency-p99` live endpoint mirroring `GET
  /api/latency-p95`, so a script can poll the p99 state instead
  of re-running the export.

- **0.84.0** — Per-endpoint `latency_p99_threshold_ms` alert
  threshold, alongside the p95 one: an endpoint can set the tail
  latency its windowed p99 must stay within (or
  `--latency-p99-threshold NAME=MS`, repeatable, flag wins) —
  the dashboard gains a Latency p99 alert column next to the
  p95 one, `GET /api/status` gains `latency_p99_threshold_ms`,
  `latency_p99_alert`, and `latency_p99_alerted_at` per endpoint,
  the digest gains a latency-p99 section, the live loop fires
  one `latency_p99_breach` webhook per crossing (with
  `--latency-p99-alert` for a one-shot fire from the command
  line), `GET /metrics` gains a `healthcheck_latency_p99_alert`
  gauge whose HELP line names the threshold, and the static
  status page gains the same column — all threaded through the
  one shared `endpoint_latency_p99_alert` helper, so the
  surfaces can never disagree, and judged over the same window
  as the p95, so a tail breach can alert while the p95 stays
  quiet, or the other way round. A bad threshold — zero,
  negative, a string, or a bool — is rejected at config load
  and is a usage error from the flag, and a SIGHUP reload picks
  up a changed threshold from the next round, with no restart.
  Honest limits: the p99 only sees what the persisted history
  kept (`history` checks per endpoint, so a thin history makes
  the p99 jumpy — with few checks the p99 is just the slowest
  one); there is no `--latency-p99-report` yet, so the one-shot
  view of the p99 estate is the digest section and `GET
  /api/status`, not a text report. Next: a `--latency-p99-report`
  one-shot report (text / CSV / JSON) mirroring
  `--latency-p95-report`, so the p99 estate can be printed at a
  glance without opening the dashboard.

- **0.83.0** — Per-endpoint `latency_p95_window_hours` override:
  an endpoint can set its own lookback window for the p95
  latency surfaces (or `--latency-p95-window NAME=HOURS`,
  repeatable, flag wins) — the dashboard's Latency p50 / p95 /
  p99 column and Latency p95 alert column, `GET /api/status`
  (which gains a `latency_p95_window_hours` field per endpoint,
  naming the window its p95 is measured over), the digest's
  latency-p95 section, the live p95 breach alerts (whose
  payload names the window), the `healthcheck_latency_ms`
  summary in `GET /metrics` (whose HELP line now names the
  default window and notes the per-endpoint overrides), and the
  static status page — all threaded through the one shared
  `endpoint_p95_window_hours` helper, so the surfaces can never
  disagree about which window an endpoint's p95 covers. The
  snapshot rows carry each endpoint's window, so the CSV
  export's `window_hours` column is per endpoint now and the
  JSON payload names it per row, and the text report and the
  digest name the window on the row when it differs from the
  default. An explicit per-call window
  (`--latency-p95-window-hours N`, `?window_hours=N` on `GET
  /api/latency-p95`) still wins over an override. A bad override
  — zero, negative, `nan`, infinite, a string, or a bool — is
  rejected at config load and is a usage error from the flag,
  and a SIGHUP reload picks up a changed override from the next
  round, with no restart. This retires the 0.82.0 limitation
  that every endpoint shared one window. Honest limits: the
  window only sees what the persisted history kept (`history`
  checks per endpoint, so a window wider than the retained
  history still only sees retained checks); the uptime 24h/7d/30d
  and downtime windows are unchanged and still fixed. Next: the
  roadmap is exhausted again; the natural next item is a p99
  latency alert threshold (`latency_p99_threshold_ms`) alongside
  the p95 one, for endpoints where the tail matters more than
  the 95th percentile — done in 0.84.0.

- **0.82.0** — Configured default window for the percentiles
  column and metrics too: the same `latency_p95_window_hours`
  (or `--latency-p95-default-window-hours HOURS`) now covers
  the dashboard's and the static status page's Latency p50 /
  p95 / p99 column, the `latency_percentiles` field in `GET
  /api/status`, and the `healthcheck_latency_ms` summary in
  `GET /metrics` — all threaded through the shared
  `latency_percentiles_text` / `History.latency_summary`
  helpers, so the percentiles column, the API, the metrics
  export, and the p95-alert surfaces can never disagree about
  which window the latencies cover. `GET /metrics` names the
  window it covers in the summary's HELP line, and the live
  server reads the window from the same shared dict as the
  other surfaces, so a SIGHUP reload that changes the window
  applies to the metrics from the next request with no restart.
  This retires the 0.81.0 limitation that the percentiles
  column and `GET /metrics` still read the last 24 hours.
  Honest limits: the window only sees what the persisted
  history kept (`history` checks per endpoint, so a window
  wider than the retained history still only sees retained
  checks); the uptime 24h/7d/30d and downtime windows are
  unchanged and still fixed. Next: a per-endpoint
  `latency_p95_window_hours` override, so a slow endpoint that
  only matters over the last hour can watch the last hour while
  the rest of the estate watches the last day.

- **0.81.0** — Configured default window for the p95 dashboard
  and digest: a top-level `latency_p95_window_hours` in the
  config (or `--latency-p95-default-window-hours HOURS`, which
  wins over the config) sets the lookback window — 24 hours by
  default, fractions allowed — that the dashboard's Latency p95
  alert column, `GET /api/status`, the digest's latency-p95
  section (whose email now prints the window, e.g. "1h window",
  from the snapshot instead of a hardcoded "24h window"), the
  live p95 breach alerts (whose `latency_p95_breach` payload
  names the window it was measured over), and the static status
  page all read, so a 1-hour p95 that is inside its threshold
  reads as within everywhere instead of alerting on the
  dashboard while the report says it is fine. The same window
  is the fallback for `--latency-p95-report` and for `GET
  /api/latency-p95` when no per-call window is given, and the
  CSV export gains a `window_hours` column (retiring the 0.80.0
  limitation that it had none). The window rides on the same
  shared `latency_p95_snapshot` / `endpoint_latency_p95_alert`
  helpers, so the surfaces can never disagree; the checker loop
  keeps a shared `{"hours": ...}` dict in sync across SIGHUP
  reloads, so a changed window applies from the next round with
  no restart. A bad window — zero, negative, `nan`, infinite, a
  string, or a bool — is rejected at config load and is a usage
  error from the flag. Also fixed in passing: `__version__`
  was still "0.79.0" after the 0.80.0 release (the version test
  pinned the stale value too); both now read 0.81.0. Honest
  limits: the window only sees what the persisted history kept
  (`history` checks per endpoint, so a window wider than the
  retained history still only sees retained checks); the
  dashboard's latency percentiles column (p50 / p95 / p99) and
  `GET /metrics` still read the last 24 hours — only the
  p95-alert surfaces take the configured window. Next: the
  roadmap is exhausted again; the natural next item is a
  configured default window for the percentiles column and
  metrics too, or a per-endpoint `latency_p95_window_hours`
  override.

- **0.80.0** — Configurable lookback window for the p95 report:
  `?window_hours=N` on `GET /api/latency-p95` and a matching
  `--latency-p95-window-hours N` flag for
  `--latency-p95-report`, so an operator can ask about the last
  hour (or the last half hour — fractions allowed) instead of
  only the last day. Both ride on the same shared
  `latency_p95_snapshot` / `latency_p95_report_payload` the
  dashboard and the digest read, so the endpoint, the report,
  and the export can never disagree about which window the p95
  covers; the payload carries `window_hours`, and the text
  report prints it on its own line. A bad window — not a
  number, zero, negative, `nan`, or infinite — is a 400 with a
  JSON error on the endpoint (the same style as the
  unknown-endpoint case) and a usage error from the flag, which
  also refuses to run without `--latency-p95-report`. Honest
  limits: the window only sees what the persisted history kept
  (`history` checks per endpoint, so a window wider than the
  retained history still only sees retained checks), and the
  dashboard, the digest, and the live p95 alerts still use the
  24-hour window — only the endpoint and the one-shot report
  take a window. Next: the roadmap is exhausted again; the
  natural next item is a configured default window for the
  dashboard and the digest, so a short-window view is
  consistent everywhere, not just in the report and the
  endpoint.

- **0.79.0** — Latency-p95 report over HTTP: `GET
  /api/latency-p95` on the dashboard server serves the same
  JSON payload as `--latency-p95-report --latency-p95-format
  json` — the generation time, one object per endpoint (p95,
  threshold, alert, the dashboard's text), and the summary
  counts — from the same shared `latency_p95_snapshot` the
  dashboard and the digest read, so the endpoint can never
  disagree with them. `?endpoint=NAME` filters to one endpoint
  (an unknown name is a 400 with a JSON error, like `GET
  /api/incidents`). Honest limit: the endpoint reads the
  recorded latencies for the last 24 hours — an endpoint with
  no checks in the window shows no data; it never probes live.
  Next: the roadmap is exhausted again; the natural next item
  is a configurable lookback window for the p95 report
  (`?window_hours=N` on the endpoint, and a matching flag for
  the one-shot report), so an operator can ask about the last
  hour instead of only the last day.

- **0.78.0** — CSV/JSON export for `--latency-p95-report`: the
  flag gains `--latency-p95-format csv` / `json`, exporting the
  same rows as the text report — from the same shared
  `latency_p95_snapshot` the dashboard and the digest read, so
  the export can never disagree with them. The CSV has one row
  per endpoint (`generated_at, endpoint, p95_ms, threshold_ms,
  overage_ms, alert, text`), with the overage (p95 minus
  threshold, rounded to one decimal like the dashboard's
  display) present only while the endpoint is alerting, and
  missing values as empty fields; the JSON carries the full
  snapshot rows plus the summary counts (`alerting`,
  `within_threshold`, `no_data`, `no_threshold`), and all three
  formats share one `latency_p95_summary` helper, so their
  counts can never disagree either. Works with
  `--latency-p95-out PATH` to write the export to a file, and
  `--latency-p95-format` without the report flag is rejected,
  like `--sla-format`. Honest limit: the export reads the
  recorded latencies for the last 24 hours — an endpoint with
  no checks in the window shows no data; it never probes live.
  Next: the roadmap is exhausted again; the natural next item
  is a live `GET /api/latency-p95` endpoint serving the same
  JSON payload, like `GET /api/sla` does for the SLA report.

- **0.77.0** — `--latency-p95-report` one-shot text report: the
  flag prints every endpoint's windowed p95 over the last 24
  hours against its `latency_p95_threshold_ms` from the
  persisted history (needs `history_file` in the config, or
  `--history-file`) as plain text — one line per endpoint, the
  same text the dashboard shows (`ALERT 812.3 > 400 ms`,
  `p95 210.0 / 400 ms`, `400 ms (no data)`, `-`) with the
  endpoint's threshold named, alerting first (worst overage
  first), plus a summary line counting alerting, within
  threshold, no data, and no threshold — with
  `--latency-p95-out PATH` to write it to a file instead of
  printing it, the same shape as `--cert-expiry-report`. It
  reads the same shared `latency_p95_snapshot` the dashboard
  and the digest read, so the report can never disagree with
  them. Honest limit: the report reads the recorded latencies
  for the last 24 hours — an endpoint with no checks in the
  window shows no data; it never probes live. Next: the roadmap
  is exhausted again; the natural next item is a CSV/JSON export
  of the same report in the `--sla-report` shape
  (`--latency-p95-format csv` / `json`), so the report can go
  into a spreadsheet or a script.

- **0.76.0** — Latency-p95 alert section in the periodic digest:
  the digest gains a `latency_p95` section — every endpoint's
  windowed p95 over the last 24 hours against its
  `latency_p95_threshold_ms` from the same shared
  `latency_p95_snapshot` the dashboard's Latency p95 alert
  column reads (alerting first, worst overage first, with the
  summary counts of alerting, within threshold, no data, and no
  threshold), in the webhook JSON payload and in the rendered
  email body, so the digest can never disagree with the
  dashboard. The section is the whole estate in every digest —
  the email and each per-endpoint-routed webhook POST alike —
  while only the changes, currently-down, and flapping lists
  split by routing. Honest limit: the section rides along on a
  digest that goes out for another reason — a p95 over its
  threshold on its own never triggers a send, so a quiet window
  still sends nothing, and like the dashboard it reads the
  recorded latencies for the last 24 hours, so an endpoint with
  no checks in the window shows no data. Next: the roadmap is
  exhausted again; the natural next item is a
  `--latency-p95-report` one-shot text report of every
  endpoint's p95 against its threshold, from the same shared
  snapshot.

- **0.75.0** — SLA breach section in the periodic digest: the
  digest gains an `sla_breach` section — every endpoint's uptime
  in the current calendar month against its `sla_target` from the
  same shared `sla_snapshot` the `--sla-report` prints (breached
  first, worst shortfall first, with the summary counts of
  breached, met, no target, and no data), in the webhook JSON
  payload and in the rendered email body, so the digest can never
  disagree with the report or the dashboard. The section is the
  whole estate in every digest — the email and each
  per-endpoint-routed webhook POST alike — while only the changes,
  currently-down, and flapping lists split by routing. Honest
  limit: the section rides along on a digest that goes out for
  another reason — a breach on its own never triggers a send, so
  a quiet window still sends nothing, and like the report it
  reads the recorded history for the current month, so an
  endpoint with no checks yet in the month shows no data. Next:
  the roadmap is exhausted again; the natural next item is the
  same treatment for latency — a p95 alert section in the
  periodic digest, from the same shared helpers the dashboard
  reads.

- **0.74.0** — Certificate-expiry section in the periodic
  digest: the digest gains a `cert_expiry` section — every
  endpoint's certificate expiry from the same shared
  `cert_expiry_snapshot` the `--cert-expiry-report` prints
  (soonest first, expired first, no-certificate-seen last, with
  the summary counts of expired, expiring soon, ok, and unknown),
  in the webhook JSON payload and in the rendered email body, so
  the digest can never disagree with the report or the dashboard.
  The section is the whole estate in every digest — the email and
  each per-endpoint-routed webhook POST alike — while only the
  changes, currently-down, and flapping lists split by routing.
  Honest limit: the section rides along on a digest that goes out
  for another reason — a certificate on its own never triggers a
  send, so a quiet window still sends nothing, and like the report
  it reads the last recorded check per endpoint, never probing
  live. Next: the roadmap is exhausted again; the natural next
  item is the same treatment for SLA — a breach section in the
  periodic digest, from the same shared SLA helpers the report
  reads.

- **0.73.0** — `--cert-expiry-report` one-shot text report: the
  flag prints every endpoint's certificate expiry from the
  persisted history (needs `history_file` in the config, or
  `--history-file`) as plain text — one line per endpoint, the
  same text the dashboard shows ("89d", "12d (soon)", "expired",
  "-") with the endpoint's warning window named, sorted soonest
  first so the cert that needs attention is at the top, plus a
  summary line counting expired, expiring soon, ok, and unknown
  — with `--cert-expiry-out PATH` to write it to a file instead
  of printing it, the same shape as `--uptime-report` /
  `--downtime-report`. It reads the same shared
  `endpoint_cert_expiry_text` the dashboard and the static status
  page read, so the report can never disagree with them. Honest
  limit: the report reads the last recorded check per endpoint —
  a certificate renewed since the last check still shows the old
  expiry until the next check runs; it never probes live. Next:
  the roadmap is now exhausted; the natural next item is a
  certificate-expiry section in the periodic digest.

- **0.72.0** — `--cert-expiry-alert` one-shot CLI: the flag
  fires the cert-expiry alerts once from the command line and
  exits, like `--sla-alert` and `--latency-p95-alert` — it
  reads the persisted history (needs `history_file` in the
  config, or `--history-file`) and POSTs a `cert_expiry`
  payload for every endpoint whose certificate is inside its
  `cert_expiry_warn_days` window right now, to the endpoint's
  own `webhook` when it has one, else the global `webhook_url`,
  reusing the same shared `CertExpiryAlerter` the monitor loop
  runs, so the firing decision can never disagree with what the
  dashboard and `GET /api/status` show. One alert per endpoint
  per run, and with no webhook configured anywhere it prints a
  note and sends nothing. Honest limit: a fresh process carries
  no record of an earlier alert, so a cert still inside its
  window pages again on the next run — unlike the monitor loop,
  which pages once per certificate. Next: a
  `--cert-expiry-report` one-shot text report of every
  endpoint's certificate expiry (the roadmap is otherwise
  exhausted).

- **0.71.0** — `--latency-p95-alert` one-shot CLI: the flag
  fires the p95 breach alerts once from the command line and
  exits, like `--sla-alert` — it reads the persisted history
  (needs `history_file` in the config, or `--history-file`) and
  POSTs a `latency_p95_breach` payload for every endpoint whose
  windowed p95 over the last 24 hours is above its
  `latency_p95_threshold_ms` right now, to the endpoint's own
  `webhook` when it has one, else the global `webhook_url`,
  reusing the same shared `LatencyP95Alerter` the monitor loop
  runs, so the firing decision can never disagree with what the
  dashboard and `GET /api/status` show. One alert per endpoint
  per run, and with no webhook configured anywhere it prints a
  note and sends nothing. Honest limit: a fresh process carries
  no record of an earlier crossing, so a sustained breach pages
  again on the next run — unlike the monitor loop, which pages
  once per crossing. Next: a `--cert-expiry-alert` one-shot CLI
  for the certificate-expiry warning (the loop is the only
  trigger for it today).

- **0.70.0** — Latency p95 alert column on the static status page:
  the `--status-page` output gains the same column the dashboard
  shows, right after the Latency p50 / p95 / p99 column and before
  the latency sparkline — `ALERT 812.3 > 400 ms` when the windowed
  p95 over the last 24 hours crosses the endpoint's
  `latency_p95_threshold_ms`, `p95 210.0 / 400 ms` when it is
  inside it, `400 ms (no data)` when it has a threshold but no
  recorded latencies in the window, `-` when it has no threshold
  — from the same shared `endpoint_latency_p95_alert_text` helper
  the dashboard reads, so the two pages can never disagree. A
  static snapshot carries no alert records, so no "alerted" time
  is appended, unlike the live dashboard; an extra source's
  endpoints carry no config, so they always show `-`, and the
  empty-table colspan moves 26 → 27. Next: a `--latency-p95-alert`
  one-shot CLI that fires the p95 breach alerts once from the
  command line and exits, like `--sla-alert` (0.69.0 has no such
  one-shot; the monitor loop is the only trigger today).

- **0.69.0** — Webhook alert when the p95 crosses its threshold:
  `LatencyP95Alerter` fires one POST per crossing — a
  `latency_p95_breach` payload (endpoint, p95, threshold, the
  24-hour window, the most recent check time) to the endpoint's
  own `webhook` URL when it has one, else the global
  `webhook_url` — from the same shared
  `endpoint_latency_p95_alert` helper the dashboard and `GET
  /api/status` read, so the firing decision can never disagree
  with what they show. A sustained breach pages exactly once,
  and a p95 that falls back below its threshold re-arms, so the
  next crossing fires again; a failed delivery is logged and
  still recorded as alerted, so it is not re-sent; an endpoint
  with no webhook anywhere sends nothing and does not consume
  its crossing. The alert time shows as
  `latency_p95_alerted_at` in `GET /api/status` and appended to
  the dashboard's Latency p95 alert column ("ALERT 812.3 > 400
  ms alerted 12:30"), and a SIGHUP reload does not re-fire an
  alert sent for an ongoing breach. Next: a Latency p95 alert
  column on the static status page (the p50 / p95 / p99 column
  named here had already shipped in 0.59.0).

- **0.68.0** — Per-endpoint p95 latency alerts:
  `latency_p95_threshold_ms` declares the p95 latency an
  endpoint must stay within; when the windowed p95 over the last
  24 hours crosses it, the endpoint is in a latency-alert state —
  advisory only, it stays UP and no webhook fires — shown as
  `ALERT 812.3 > 400 ms` in the dashboard's new Latency p95
  alert column and as `latency_p95_alert: true` in `GET
  /api/status`, both from the same shared
  `endpoint_latency_p95_alert` helper, so they can never
  disagree. Set in the config file or with
  `--latency-p95-threshold NAME=MS` (repeatable, flag wins),
  validated at load and on SIGHUP reload; exactly at the
  threshold is not a breach, and no data in the window is not a
  slowdown. Next: a webhook alert when the p95 crosses its
  threshold (one alert per crossing, like the SLA breach
  alerter).

- **0.67.0** — Downtime report as a text export:
  `--downtime-report` prints the per-endpoint downtime over the
  last 24 hours / 7 days / 30 days on its own, plus a total
  across endpoints per window, rendered from the same
  `uptime_snapshot` the API serves and `--uptime-report` prints,
  so the export can never disagree with either — an outage that
  started before a window only counts the part inside it, an
  ongoing outage accrues to the report time, and "0s" when an
  endpoint recorded no downtime in a window. `--downtime-out
  PATH` writes it to a file instead. Next: per-endpoint latency
  alerts when p95 crosses a threshold.

- **0.66.0** — Downtime gauges in `GET /metrics`:
  `healthcheck_downtime_seconds_24h` / `_7d` / `_30d` expose the
  total outage time in seconds inside the last 24 hours / 7 days /
  30 days per endpoint, so a Prometheus server can alert on
  cumulative downtime (e.g. when the 30-day downtime passes a
  budget). Each reads the same `History.downtime_seconds_window`
  figure `GET /api/status` reports as `downtime_24h_seconds` /
  `downtime_7d_seconds` / `downtime_30d_seconds`, so the gauges
  and the API can never disagree — an outage that started before
  a window only counts the part inside it, and an ongoing outage
  accrues to the request time. Always present, even at 0, like
  `healthcheck_incidents_total`.

- **0.65.0** — Downtime column on the live dashboard: the dashboard
  gains the same Downtime 30d column the static status page shows,
  right after Uptime 30d — total outage time inside the last 30
  days (`1h 23m`, `-` when the endpoint recorded no downtime in
  the window), from the same shared `endpoint_downtime_text`
  helper in server.py the page reads, so the two can never
  disagree. An outage that started before the window only counts
  the part inside it, and an ongoing outage accrues to the page's
  render time.

- **0.64.0** — Downtime column on the static status page: the
  `--status-page` output gains a Downtime 30d column right after
  Uptime 30d — total outage time inside the last 30 days (`1h
  23m`, `-` when the endpoint recorded no downtime in the window),
  from a shared `endpoint_downtime_text` helper in server.py built
  on the same `History.downtime_seconds_window` the API reports
  as `downtime_30d_seconds`, so the page can never disagree with
  it. An outage that started before the window only counts the
  part inside it, and an ongoing outage accrues to the page's
  generated time; a remote source shows `-`, since its snapshot
  carries no per-check records, while a file source shows its
  recorded downtime, like a local one.

- **0.63.0** — Depends on / Maintenance columns on the static
  status page: the `--status-page` output gains the same two
  columns the dashboard has, right after Cert expires and before
  Uptime — the name from `depends_on` (`-` when the endpoint has
  no dependency) and the endpoint's declared maintenance windows
  (`Sat 02:00–04:00`, several joined with `; `, `-` when it
  declares none), from shared `endpoint_depends_on_text` and
  `endpoint_maintenance_text` helpers the dashboard reads too, so
  the two pages can never disagree; an extra source's endpoints
  carry no config, so they show `-` for both.

- **0.62.0** — SLA breach column on the static status page: the
  `--status-page` output gains the same column the dashboard has,
  right after Last error and before Last check — `BREACH -X.Xpp`
  when the endpoint is below its `sla_target` in the page's
  calendar month (`-` when it has no target, no data in the month,
  or meets the target), from a shared
  `endpoint_sla_breach_text` helper the dashboard reads too, so
  the two pages can never disagree. A snapshot carries no alert
  records, so no "alerted" time is appended, unlike the live
  dashboard; an extra source's endpoints carry no config, so they
  have no target and always show `-`.

- **0.61.0** — Last error column on the static status page: the
  `--status-page` output gains the same column the dashboard has,
  right after the latency sparkline and before Last check — the
  error string of the most recent failed check that actually ran
  (`-` when the endpoint never failed), from a shared
  `endpoint_last_error_text` helper the dashboard reads too, so
  the two pages can never disagree. It stays after a later
  success, so a recovered endpoint still shows why it last
  failed; a remote source shows `-`, since its snapshot carries
  no per-check records.

- **0.60.0** — Latency budget, Check every, and Retries columns on
  the static status page: the `--status-page` output gains the
  same three columns the dashboard has, right after Latency and
  before the latency percentiles, in the same order — the
  endpoint's `max_latency_ms` (`-` when it has none), its
  `check_interval_s` (`-` when it uses the global interval), and
  the retries spent on the most recent recorded check (`-` when
  never checked). The three computations moved into shared helpers
  the dashboard reads too, so the two pages can never disagree; a
  remote source shows `-` for all three, since its snapshot
  carries no endpoint config and no per-check records.

- **0.59.0** — Latency p50 / p95 / p99 column on the static status
  page: the `--status-page` output gains the same column the
  dashboard has, right after Latency and before the latency
  sparkline — nearest-rank p50/p95/p99 over the last 24 hours of
  recorded latencies, from a shared `latency_percentiles_text`
  helper the dashboard reads too, so the two pages can never
  disagree. `-` when the endpoint has no recorded latencies in
  the window (never checked, only skips / maintenance), and for a
  remote source, whose snapshot carries no per-check records.

- **0.58.0** — Cert expires, Method, Headers, and HTTP status
  columns on the static status page: the `--status-page` output
  gains the same four columns the dashboard has, right after the
  Cooldown column and in the same order — the method the endpoint
  is checked with (`-` for the default GET and for TCP endpoints),
  the names of the extra request headers it sends (never the
  values, `-` when it sends none), the expected vs actual HTTP
  status (`expected 204, got 200` when the endpoint asserts on a
  code, the bare actual code when it does not, `-` when no status
  was ever returned), and whole days until the TLS certificate
  expires (`89d`, `12d (soon)` inside the warning window,
  `expired` once it has lapsed, `-` when no certificate was ever
  seen). The four computations moved into shared helpers the
  dashboard reads too, so the two surfaces can never disagree. A
  snapshot carries no alert records, so the page does not append
  the time a cert-expiry alert fired, and a remote source shows
  `-` for all four columns.
  `--status-page` output gains the same Down since column the
  dashboard has, right after Status and before the Fail streak —
  how long the current outage has lasted ("12m 34s", `-` when
  not down), counted from the first failed check in the current
  run of failures (unconfirmed failures included) to the page's
  generated time, from the same `History.down_since()` the
  dashboard reads, so the two surfaces can never disagree. A
  still-UP endpoint with failures below the flap threshold shows
  `-`, like the dashboard — its run is visible in the Fail streak
  instead.

- **0.56.0** — Alert at / Cooldown columns on the static status
  page: the `--status-page` output gains the same Alert at and
  Cooldown columns the dashboard has, right after the Fail
  streak — the endpoint's own `alert_threshold` (the flap
  threshold in effect when it sets none, resolved by the CLI
  before the page is written) and its `alert_cooldown_s`
  (`-` when it never re-pages). A static snapshot carries no
  alert records, so it shows the configured cooldown rather
  than the live dashboard's time until the next re-page while
  an endpoint is DOWN — the same value the dashboard shows
  once the endpoint has recovered.
- **0.55.0** — Per-endpoint alert cooldown / re-alert interval: an
  endpoint that stays down pages again once `alert_cooldown_s`
  seconds have passed since its last down alert — a long outage
  re-pages instead of going quiet after the first page, and the
  repeat page carries `"repeat": true` in its webhook payload.
  The first page of an outage is immediate, a recovery clears the
  cooldown state (so the next outage pages immediately and the
  recovery alert is never delayed), and an endpoint without one
  alerts exactly once per outage, like before. The cooldown can
  also be set globally in the config as the default for endpoints
  without their own; it must be a positive number of seconds,
  validated at config load and on SIGHUP reload, and
  `--alert-cooldown NAME=SECONDS` (repeatable, flag wins) sets or
  replaces it per endpoint. The dashboard gains a Cooldown column
  (with the time until the next page while the endpoint is DOWN)
  and `GET /api/status` gains `alert_cooldown_s`,
  `last_alerted_at`, and `alert_cooldown_remaining_s` per endpoint.
- **0.54.0** — Per-endpoint alert threshold: an endpoint can set
  `alert_threshold` (e.g. 5) in the config, and its outage only
  pages once that many consecutive failures have piled up — the
  flap threshold still flips it DOWN (at 3 by default), but the
  webhook / digest alert waits for the alert threshold, so a
  noisy endpoint pages later than it flips and one that recovers
  before its threshold never pages at all (and no recovery alert
  follows, since the alerter never saw it go down). An endpoint
  without one defaults to the flap threshold in effect and alerts
  at confirmation, like before; a value at or below the flap
  threshold alerts at confirmation too. Validated at config load
  (a positive integer) and on SIGHUP reload; `--alert-threshold
  NAME=N` (repeatable, flag wins) sets or replaces it per
  endpoint. The dashboard gains an Alert at column and `GET
  /api/status` gains `alert_threshold` per endpoint, next to the
  Fail streak / `consecutive_failures` they are read against —
  done in 0.54.0.
- **0.53.0** — Consecutive-failures gauge in `GET /metrics`:
  `healthcheck_consecutive_failures` exposes the current run of
  failed checks per endpoint, from the same
  `History.consecutive_failures()` figure `GET /api/status`
  reports as `consecutive_failures`, so the gauge and the API can
  never disagree. Always present, even at 0 (a never-checked
  endpoint is 0, a success resets the run to 0), so the series is
  safe to alert on — an operator alerts when it reaches the
  configured `flap_threshold` (3 by default).
- **0.52.0** — Per-endpoint consecutive-failures counter: the
  current run of failed checks that actually ran, from the
  persisted history — unconfirmed failures below the flap
  threshold count, a success or a skipped / maintenance round ends
  the run, `0` when the endpoint is up or was never checked. The
  dashboard and the static status page gain a Fail streak column
  and `GET /api/status` gains `consecutive_failures` per endpoint,
  next to `down_since`, which starts from the same run, so the
  count and the outage clock can never disagree. An operator reads
  it against the configured `flap_threshold` (3 by default) to see
  how close a still-UP endpoint is to being confirmed down.
- **0.51.0** — Per-endpoint custom request headers: an `http`
  endpoint can set `headers` (e.g. `{"Authorization": "Bearer
  ..."}` for a health endpoint behind auth, or `{"X-Api-Key":
  "..."}`) and the check sends those headers with every request,
  verbatim, alongside the configured HTTP method. A non-object
  value, a non-string header name or value, or the key on a `tcp`
  endpoint is rejected at config load, and endpoints without
  `headers` behave exactly as before. The values are secrets and
  are never shown: the dashboard gains a Headers column and `GET
  /api/status` gains `headers` per endpoint, both listing only the
  header names (sorted, `null` / `-` when the endpoint sends
  none).
- **0.50.0** — Per-endpoint HTTP method: an `http` endpoint can
  set `method` (e.g. `HEAD` or `POST`) and the check sends that
  method with no body instead of always GETting — a HEAD check
  asks for headers only, a POST check suits a health endpoint
  that only answers to POST. The status, body assertions, flap
  detection, and alerts judge the answer exactly like a GET. Only
  `GET`, `HEAD`, `POST`, `PUT`, `DELETE`, `PATCH`, and `OPTIONS`
  are accepted (case-insensitive, normalized to upper case); a
  bad method, a non-string value, or the key on a `tcp` endpoint
  is rejected at config load, and a HEAD check cannot be combined
  with `expect_body` / `expect_body_regex` since a HEAD response
  has no body. The dashboard gains a Method column and `GET
  /api/status` gains `method` per endpoint (`null` when the
  endpoint uses the default GET).
- **0.49.0** — 30-day uptime ratio gauge in `GET /metrics`:
  `healthcheck_uptime_ratio_30d` joins the all-time, 24h, and 7d
  uptime-ratio gauges, reading the same `uptime_pct_window`
  figure `GET /api/uptime` reports as `uptime_30d_pct`, so the
  gauge and the API can never disagree. A window with no counted
  checks has no series, like the 24h/7d gauges.
- **0.48.0** — 30-day uptime column on the dashboard and the
  static status page: the live dashboard gains a Uptime 30d
  column next to Uptime 24h / 7d, and the static status page
  gains one next to its Uptime 24h / 7d columns. Both read the
  same figures `GET /api/uptime` and `--uptime-report` serve —
  the dashboard from `uptime_snapshot` (the same helper the API
  and the text report use), the static page from the same
  `uptime_pct_window` the API reports as `uptime_30d_pct` — so
  the surfaces can never disagree with each other, the API, or
  the text export. A remote status-page source shows its own
  reported 30-day figure, since a snapshot carries no per-check
  records. A window with no counted checks shows `-`, like the
  24h/7d columns. (Also fixes the version constant, which the
  0.47.0 run left at 0.46.0.)
- **0.47.0** — Uptime / SLA summary as a text export: a new
  `--uptime-report` flag prints the same per-endpoint summary
  `GET /api/uptime` returns — uptime %, total downtime, and
  counted checks over the last 24 hours, 7 days, and 30 days,
  plus the endpoint's `sla_target` compared against the 30-day
  figure (`met`, `short by Xpp`, `no 30d data`, or `none`) — as
  plain text, rendered from the same `uptime_snapshot` the API
  serves, so the text export and the API can never disagree.
  An outage that started before a window only counts the part
  inside it, an ongoing outage accrues downtime to the report
  time, and a window with no counted checks reports "no data"
  with the downtime still counted. `--uptime-out PATH` writes
  the report to a file instead of printing it.
- **0.46.0** — Uptime / SLA summary view: a new `GET /api/uptime`
  endpoint returns per endpoint the uptime % and total downtime
  over the last 24 hours, 7 days, and 30 days, plus the
  endpoint's `sla_target` compared against the 30-day figure
  (`sla_met_30d`, `sla_shortfall_30d_pct`). The figures come from
  `History.window_summary`, built on the same incident grouping
  the incident lists use, so an outage that started before a
  window only counts the part inside it, an ongoing outage
  accrues downtime to the request time, and an endpoint with no
  counted checks in a window reports uptime `null` with the
  downtime still counted. `GET /api/status` gains
  `uptime_30d_pct` and `downtime_24h_seconds` /
  `downtime_7d_seconds` / `downtime_30d_seconds` per endpoint
  (its window figures now also honour the snapshot's `now`,
  like the latency percentiles already did), and a remote
  status-page source reports its 30-day figure too.
- **0.45.0** — Per-incident duration histogram in the incidents
  API: `GET /api/incidents` gains `duration_histogram` per
  endpoint — the same 7 log-spaced buckets (`< 1m`, `1m – 5m`,
  `5m – 15m`, `15m – 1h`, `1h – 6h`, `6h – 24h`, `> 24h`) the
  `--incidents` text report prints, from
  `History.incident_duration_histogram()` with the same `limit`
  as the `incidents` listed alongside it (so a `?limit=1`
  response's histogram covers only that one incident), so the
  histogram can never disagree with the incidents above it.
  An ongoing incident's duration runs to the request time in
  both, and all 7 buckets are always present even at 0 — an
  endpoint with no incidents gets all zeroes, not an omitted
  field.
- **0.44.0** — Per-incident duration histogram in the JSON
  API: `GET /api/status` gains `duration_histogram` per
  endpoint — the same 7 log-spaced buckets (`< 1m`, `1m – 5m`,
  `5m – 15m`, `15m – 1h`, `1h – 6h`, `6h – 24h`, `> 24h`) the
  `--incidents` text report prints, from
  `History.incident_duration_histogram()` with the same limit
  of 5 as the `recent_incidents` listed alongside it, so the
  histogram can never disagree with the incidents above it.
  An ongoing incident's duration runs to the snapshot time in
  both, and all 7 buckets are always present even at 0 — an
  endpoint with no incidents gets all zeroes, not an omitted
  field.
- **0.43.0** — Per-incident duration histogram on the static
  status page's "Recent incidents" section: each endpoint's
  section shows its incidents bucketed by duration into the
  same 7 log-spaced buckets the `--incidents` text report
  prints, from `History.incident_duration_histogram()` with
  the same limit of 5 as the incidents listed, so the static
  page, the dashboard, the text report, and the JSON export can
  never disagree. The incident list and the histogram share the
  page's generated time as their reference, so an ongoing
  incident's duration is the same in both. An endpoint with no
  incidents gets no histogram, like on the dashboard.
- **0.42.0** — Per-incident duration histogram on the live
  dashboard's "Recent incidents" section: each endpoint's
  subsection shows its incidents bucketed by duration into the
  same 7 log-spaced buckets the `--incidents` text report
  prints, from `History.incident_duration_histogram()` with
  the same limit of 5 as the incidents listed, so the
  histogram can never disagree with the incidents above it.
- **0.41.0** — Per-incident duration histogram in the
  `--incidents` text report: `History.incident_duration_histogram()`
  buckets an endpoint's incidents by duration into log-spaced
  buckets (`< 1m`, `1m – 5m`, `5m – 15m`, `15m – 1h`, `1h – 6h`,
  `6h – 24h`, `> 24h`), from the same `_group_incidents()`
  grouping the incident lists use, with the same `--endpoint` /
  `--limit` filters applied, so the histogram can never
  disagree with the incidents the export lists. The text report
  prints the histogram after each endpoint's incident lines
  (omitted for an endpoint with no incidents), and the JSON
  export carries it per endpoint as `duration_histogram`; the
  CSV is unchanged (one row per incident). An ongoing
  incident's duration runs to the export time, like everywhere
  else.

- **0.40.0** — Webhook alerting on TLS certificate expiry: when
  an endpoint's certificate enters its warning window (its
  `cert_expiry_warn_days`, 30 by default), one webhook POST goes
  out with the expiry details — `{"type": "cert_expiry",
  "endpoint", "cert_expires_at", "days_remaining", "warn_days",
  "checked_at"}` — to the endpoint's own `webhook` when it has
  one, else the global `webhook_url`, reusing the state-change
  and SLA breach alert routing (`CertExpiryAlerter`, evaluated
  after every check round in the monitor loop). One alert per
  certificate: the first check inside the window fires, later
  checks while the same certificate is still inside the window
  do not re-fire, and a renewed certificate (a different expiry)
  fires again when it enters the window; a failed delivery is
  logged and the alert is still recorded as fired, like the SLA
  breach alerter. A SIGHUP reload does not re-fire an alert
  already sent for the same certificate. The alert never changes
  the endpoint's status — the endpoint stays UP — and the
  dashboard shows when it fired in the Cert expires column
  ("5d (soon) alerted 06:12") while `GET /api/status` gains
  `cert_expiry_alerted_at` per endpoint. Tested end to end
  against a local TLS server with an openssl-generated
  2-day certificate: exactly one webhook POST across two
  monitor rounds, endpoint still UP.

- **0.39.0** — TLS certificate-expiry warnings: every HTTPS check
  reads the peer certificate's `notAfter` (one extra short TLS
  handshake against the same host, verified with the same context
  — the custom CA and client cert when the endpoint sets them)
  and records it as `cert_expires_at` on the check result, so
  the dashboard, `GET /api/status`, and `GET /metrics` can warn
  before the cert lapses. The dashboard gains a Cert expires
  column ("89d", "12d (soon)" inside the endpoint's warning
  window, "expired" once it has lapsed, "-" when no certificate
  was ever seen); `GET /api/status` gains `cert_expires_at`,
  `cert_expiry_days`, `cert_expiry_warn_days`, and
  `cert_expiry_warning` per endpoint; `GET /metrics` gains a
  `healthcheck_cert_expiry_days` gauge (omitted when no expiry
  was recorded). An endpoint can set `cert_expiry_warn_days`
  (default 30, a positive number, validated at config load and
  rejected on `tcp` endpoints). An expiring cert is a warning,
  not downtime — the endpoint stays UP — and a check that cannot
  read the peer certificate reports no expiry instead of failing.

- **0.38.0** — `--incidents` filters: `--endpoint NAME` exports
  only that endpoint's incidents and `--limit N` caps the
  incidents per endpoint, newest first — mirroring the `GET
  /api/incidents` query params and reusing the same
  `History.recent_incidents()` helpers the export already uses,
  so the CLI, the API, the dashboard, and the static page cannot
  disagree. An unknown endpoint is an error (exit 2), like the
  API's 400 for a bad `?endpoint=`; a non-positive or
  non-integer limit is also exit 2. `--endpoint` and `--limit`
  without `--incidents` are rejected, like the other
  `--incidents-*` flags. The totals always sum the rows actually
  exported.

- **0.37.0** — `--incidents` CLI export: `--incidents` exports
  the recorded incident history — every recorded outage per
  endpoint, newest first, with per-endpoint incident counts and
  total downtime, and totals across endpoints — as plain text
  (default), CSV (one row per incident), or JSON, with
  `--incidents-out PATH` to write it to a file. An ongoing
  incident has `end` `null` and its duration running to the
  export time. Built from the same `History.recent_incidents()`
  the dashboard, `GET /api/status`, `GET /api/incidents`, and
  the static status page use, so the export can never disagree
  with them; `--incidents-format` and `--incidents-out` without
  `--incidents` are rejected, like the SLA flags.

- **0.36.0** — Incidents total in the Prometheus export: `GET
  /metrics` gains a `healthcheck_incidents_total` counter per
  endpoint — the total recorded incidents (runs of consecutive
  confirmed-down checks), from the same `History.incidents_total()`
  grouping the incident lists use, so the counter and the lists
  can never disagree. Always present, even at 0; the grouping
  moved onto a shared `History._group_incidents()`, so the counter,
  `GET /api/incidents`, the dashboard, `GET /api/status`, and the
  static status page all report the same incidents.

- **0.35.0** — Recent incidents over HTTP: `GET /api/incidents`
  serves the recent incidents per endpoint as JSON — newest
  first, at most 5 per endpoint, each `{"start", "end", "checks",
  "ongoing", "duration_s"}`, an ongoing incident's duration
  running to the request time — so a script can poll outage
  history without pulling the whole status snapshot.
  `?endpoint=NAME` filters to one endpoint and `?limit=N` caps
  the incidents per endpoint; an unknown endpoint or a bad limit
  is a 400 with a JSON error. It reuses
  `History.recent_incidents()`, so the endpoint, the dashboard,
  `GET /api/status`, and the static status page can never
  disagree.

- **0.34.0** — Recent incidents on the live dashboard: `GET /`
  gains a "Recent incidents" section below the endpoint table —
  one subsection per endpoint with recorded outages, newest
  first, at most 5, each with its start and end (or "ongoing",
  with the duration running to now), the duration, and how many
  failed checks it holds — from the same
  `History.recent_incidents()` the JSON API and the static status
  page use, so the three surfaces can never disagree. Endpoints
  with no incidents get no subsection, and with no incidents
  anywhere the section is omitted, so a quiet monitor's
  dashboard is unchanged.

- **0.33.0** — Recent incidents in the JSON API: `GET /api/status`
  gains `recent_incidents` per endpoint (at most 5, newest first —
  each `{"start", "end", "checks", "ongoing", "duration_s"}`), so
  scripts consuming the API can see outage history without scraping
  the dashboard or regenerating the static status page. The incident
  grouping moved onto `History.recent_incidents()`, so the API, the
  static status page, and the SLA export all report the same
  incidents; the status page's `recent_incidents()` is now a thin
  wrapper over it. An ongoing incident has `end` `null` and its
  duration runs to the snapshot time.

- **0.32.0** — Down since / outage duration: the dashboard gains
  a Down since column showing how long the current outage has
  lasted ("45s", "12m 34s", "2h 5m", "3d 4h" — the two largest
  units), counted from the first failed check in the current run
  of failures; unconfirmed failures below the flap threshold
  count, so the clock starts when it first failed, not when the
  outage was confirmed, and a success, skip, or maintenance
  round ends the run. `GET /api/status` gains `down_since` per
  endpoint (epoch seconds, `null` when not down) and `GET
  /metrics` gains a `healthcheck_down_seconds` gauge (0 when up,
  omitted for never-checked, skipped, or maintenance endpoints),
  all from the same `History.down_since()` computation, so the
  three surfaces can never disagree.

- **0.31.0** — Webhook alerting on SLA breach: while the
  monitor runs, each check round re-evaluates the current
  month's SLA report, and the first time an endpoint falls
  below its `sla_target` one webhook POST goes out with the
  breach details (`type: "sla_breach"`, the endpoint, month,
  uptime_pct, checks, incidents, downtime_seconds, target,
  shortfall_pct, latency p50/p95/p99) — to the endpoint's own
  `webhook` when it has one, else the global `webhook_url`.
  One alert per endpoint per month; a new month starts fresh,
  a SIGHUP reload does not re-fire one already sent, and a
  failed delivery is logged and never stops the monitor. The
  dashboard gains an SLA breach column and `GET /api/status`
  gains `sla_target`, `sla_breach`, `sla_shortfall_pct`, and
  `sla_breach_alerted_at` per endpoint, all computed from the
  same report rows as `--sla-report`. `--sla-alert [YYYY-MM]`
  fires the same alerts once from the command line and exits.

- **0.30.0** — SLA report over HTTP: `GET /api/sla` on the
  dashboard server returns the monthly SLA report as JSON — the
  month, one object per endpoint (uptime_pct, checks,
  failed_checks, incidents, downtime_seconds, latency p50/p95/
  p99, sla_target, met, shortfall_pct), and the breach list.
  With no query it serves the current month (local time);
  `?month=YYYY-MM` names another month, and a bad month is a
  400 with a JSON `{"error": ...}` body. The endpoint and the
  `--sla-format json` export share one payload builder
  (`sla_report_payload`), so the two can never disagree; the
  rows come from the same `sla_report` computation, with the
  same exclusion rules (skips, unconfirmed failures, and
  maintenance rounds count neither for nor against the month).

- **0.29.0** — SLA report CSV/JSON export: `--sla-report
  YYYY-MM --sla-format csv` / `json` exports the monthly SLA
  report instead of printing it as text, and `--sla-out PATH`
  writes it to a file. The export adds per-endpoint incident
  counts, downtime inside the month, and latency p50/p95/p99
  over the month, reusing the text report's uptime math and the
  status page's incident grouping (consecutive confirmed-down
  checks are one incident; skips, unconfirmed failures, and
  maintenance rounds neither start nor end one; downtime is
  clipped to the month, and an incident still open at the
  month's end accrues downtime to the month end). The text
  report is unchanged and stays the default; `--sla-format`
  and `--sla-out` without `--sla-report` are rejected.

- **0.28.0** — Retry once before a failure counts: when a check
  fails it is immediately retried once, on the same endpoint with
  the same check, and only a second consecutive failure counts as
  DOWN for flap, alert, and uptime purposes. A first-attempt
  failure that recovers on the retry is recorded as UP, with
  `retries: 1` on the check — the retry is part of the same check
  round, not a second check, so one history entry is recorded and
  the endpoint's next-due time is not reset by it. Retries are on
  by default; set `retry_on_failure` to `false` globally or per
  endpoint to disable them, or pass `--no-retry-on-failure` for
  the run. A bad value is rejected at config load, and a SIGHUP
  reload picks up changes. The dashboard gains a Retries column
  and `GET /api/status` gains `retries` / `retries_total` per
  endpoint; `--check` applies the same rule and prints "(retried
  once)" on the line when a retry happened.

- **0.27.0** — Per-endpoint check intervals: an endpoint can set
  `check_interval_s` (e.g. 60) in the config, and it is checked
  on its own cadence instead of the global `interval_seconds`
  (which stays the default for endpoints without one). The
  scheduler tracks when each endpoint is next due and sleeps
  until the next one, so a fast endpoint does not wait on a slow
  one and a slow one is not checked every round. A dependent that
  is due while its dependency is not due this round is judged
  against the dependency's last recorded check, so a down
  dependency still skips it. `--check-interval NAME=SECONDS`
  (repeatable) sets or replaces it for one endpoint and wins over
  the config file; a bad value is rejected at config load, and a
  SIGHUP reload picks up changes (a bad edit keeps the running
  config). The dashboard gains a Check every column and `GET
  /api/status` gains `check_interval_s` per endpoint (`null`
  when the endpoint uses the global interval).

- **0.26.0** — Last error per endpoint: the dashboard gains a
  Last error column showing the error string of the endpoint's
  most recent failed check (HTML-escaped, `-` when it never
  failed), and `GET /api/status` gains `last_error` per endpoint.
  Only checks that actually ran count — skipped and maintenance
  rounds are excluded — and the error stays after a later success,
  so a recovered endpoint still shows why it last failed.

- **0.25.0** — Dry-run mode: `--check` validates the config, runs
  one check pass over every endpoint, prints the per-endpoint
  verdict (UP/DOWN with status and latency, the rule that failed
  the check named in the error, SKIPPED with the dependency named,
  MAINTENANCE with the window), and exits 0 when all checked
  endpoints are up or in maintenance, 1 when any is down.
  `--check NAME` checks just that endpoint (with its dependencies,
  so a dependent can be judged at all); an unknown name is
  rejected with exit code 2. Nothing is persisted, no alert fires,
  and no dashboard starts, so it is safe to run from a deploy
  script or CI. A single failed check is DOWN — the flap threshold
  needs repeated rounds and does not apply to a one-shot pass.

- **0.24.0** — Per-endpoint latency budgets: an endpoint can set
  `max_latency_ms` (e.g. 500) in the config, and a check that
  answers slower is DOWN, with the actual latency and the budget
  named in the error (`latency 812.3 ms exceeds budget 500 ms`),
  and the failure goes through the same flap detection, alert,
  and uptime rules as any other failed check — a single slow
  check is unconfirmed, and the endpoint only flips to DOWN
  after the threshold's consecutive slow checks. The slow latency
  is still recorded, so the dashboard and `GET /api/status` show
  how slow it was next to the budget. `--max-latency NAME=MS`
  (repeatable) sets or replaces it for one endpoint and wins over
  the config file; a bad value is rejected at config load, and a
  SIGHUP reload picks up changes (a bad edit keeps the running
  config). The dashboard gains a Latency budget column and `GET
  /api/status` gains `max_latency_ms` per endpoint. Works for
  `http` and `tcp` endpoints alike.

- **0.23.0** — Per-endpoint expected HTTP status: an `http`
  endpoint can set `expect_status` (e.g. 204) in the config, and
  only that exact status counts as up — any other status is DOWN,
  with the expected and actual codes named in the error, and the
  failure goes through the same flap detection, alert, and uptime
  rules as any other failed check. An expected 4xx/5xx status
  counts too (urllib raises for those, so the error path checks
  the expectation before failing). Body assertions still apply
  once the status matches. `--expect-status NAME=STATUS`
  (repeatable) sets or replaces it for one endpoint and wins over
  the config file; a bad value, a non-integer, or the key on a
  `tcp` endpoint is rejected at config load, and a SIGHUP reload
  picks up changes (a bad edit keeps the running config). The
  dashboard gains an HTTP status column (`expected 204, got 200`,
  the bare code, or `-`) and `GET /api/status` gains
  `expect_status` and `status_code` per endpoint.

- **0.22.0** — Status-page sources in the config file: a
  `status_page_sources` list of `{"label", "path"}` and
  `{"label", "url"}` entries, so file and remote sources survive
  without repeating `--status-page-source` every time. Entries
  are validated at config load and on SIGHUP reload — a bad entry
  (no label, both or neither of `path`/`url`, a non-http(s) url,
  a duplicate label) logs a warning and is skipped, never taking
  the monitor down, and a reload with a bad entry still applies
  the rest of the new config. `--status-page-source` flags merge
  with the config list: a flag with the same label replaces that
  entry, a new label is added. The dashboard gains a "Status page
  sources" section and `GET /api/status` gains a
  `status_page_sources` key listing the merged sources, both kept
  in sync across a SIGHUP reload.

- **0.21.0** — Remote status-page source: `--status-page-source
  LABEL=URL` scrapes a remote healthcheck instance's `GET
  /api/status` over HTTP and renders it as a labelled section of
  the static status page, with the same status, uptime 24h/7d and
  banner rules per source — no local history file needed for the
  second target. `ApiStatusHistory` wraps the snapshot so the
  existing page renderer judges it like a local source; a snapshot
  carries no per-check records, so a remote source shows no
  latency sparkline and no incident list (none is invented from a
  single sample). An unreachable instance, a non-200 response,
  bad JSON, or a payload that is not a status snapshot logs a
  warning and renders the section empty instead of failing the
  page; a URL already ending in `/api/status` is used as-is.

- **0.20.0** — Second scrape target for the static status page:
  `--status-page-source LABEL=PATH` (repeatable) merges another
  healthcheck instance's persisted history file into the same
  `--status-page` output, under its own labelled section (the local
  history is labelled `local`), with its endpoints attributed to
  that source. Status, uptime 24h/7d and incident grouping are
  computed per source with the same rules as the local one, so an
  endpoint with the same name in both sources is judged separately
  in each. A missing or corrupt second history logs a warning and
  renders empty instead of taking the page down; a spec without
  `LABEL=` is rejected, and `--status-page-source` without
  `--status-page` is rejected. With no extra source the page is
  byte-identical to before.

- **0.19.0** — Per-endpoint alert routing: an endpoint can set its
  own `webhook` URL in the config, so its state-change alerts go to
  its own channel instead of the global `webhook_url`, and its
  slice of the alert digest — its changes in the window, and its
  currently-down entry — is POSTed to its own webhook as a
  separate digest. Endpoints without one fall back to the global
  URL (or the digest block's `webhook_url`); the digest email
  still covers every endpoint. A bad per-endpoint URL (not an
  http(s) URL) is rejected at config load. Also fixed: `make_alerter`
  used to pre-validate the `alert_digest` block and hand the
  normalized dict to `DigestAlerter`, which re-validated it and
  rejected its own `smtp` key — any config with a digest block
  crashed the monitor at startup; the raw block is now passed
  through and validated once.

- **0.18.0** — Prometheus metrics export: `GET /metrics` on the
  dashboard server returns Prometheus text format —
  `healthcheck_up` (gauge, 1 UP / 0 DOWN, omitted for never-checked,
  SKIPPED, or maintenance endpoints), `healthcheck_uptime_ratio`
  (all-time) plus `_24h` and `_7d` variants, a
  `healthcheck_latency_ms` summary with p50/p95/p99 plus `_sum` and
  `_count` over the last 24 hours, and `healthcheck_checks_total`
  split by `result="success"` / `"failure"`. Skipped and maintenance
  checks never ran and are excluded everywhere; failed checks count
  in the latency summary and as failures in the totals; a failure
  below the flap threshold still shows UP, same as the dashboard.
  `History.latency_summary()` backs the summary, and
  `latency_percentiles()` now delegates to it. Served with
  `Content-Type: text/plain; version=0.0.4`.

- **0.17.0** — Per-endpoint latency percentiles: `History.latency_percentiles(name)`
  returns nearest-rank p50/p95/p99 in ms over the checks that
  actually ran in the last 24 hours (skipped and maintenance rounds
  carry no latency and are excluded; failed checks count, since a
  slow error response is still a slow response). The dashboard gains
  a Latency p50 / p95 / p99 column, and `GET /api/status` gains a
  `latency_percentiles` object per endpoint (`null` when no checks
  ran in the window). No data is not a percentile: a never-checked
  endpoint shows `-` / `null`.

- **0.16.0** — SMTP delivery for the alert digest email: an
  `alert_digest` block can now set `smtp_host` (plus optional
  `smtp_port`, default 587, `smtp_user`, `smtp_password`, and
  `smtp_starttls`, default true), or the same settings via the
  `HEALTHCHECK_SMTP_HOST` / `_PORT` / `_USER` / `_PASSWORD` /
  `_STARTTLS` environment variables, which override the config —
  credentials belong in the environment, not the config file.
  Port 465 uses implicit TLS; other ports upgrade with STARTTLS
  when enabled. The rendered digest is sent with `smtplib` and
  delivery success or failure is logged; a failed delivery is a
  warning, never a crash, and the digest window still advances.
  With no SMTP host configured, the rendered message is still
  written to the log as before. Bad SMTP values (bad port, bad
  STARTTLS flag) are rejected at config load.

- **0.15.0** — Alert digest: an `alert_digest` block in the config
  batches confirmed state changes into a periodic summary (default
  every 15 minutes) — the changes in that window only, the
  endpoints currently down, and the endpoints that changed state
  three or more times in the window (flapping) — POSTed as JSON to
  a webhook URL and/or rendered as a plain-text MIME email message
  (written to the log; SMTP delivery arrived in 0.16.0). An
  empty window sends nothing; a window with no changes but
  something still down still goes out. A bad digest block is
  rejected at config load. Works alongside the per-change webhook,
  or on its own. The digest window resets on a SIGHUP reload,
  like flap state.

- **0.14.0** — Config hot-reload: send SIGHUP (`kill -HUP
  <pid>`) and the monitor reloads its config file before the
  next check round — new endpoints, `interval_seconds`,
  `webhook_url`, and `flap_threshold` take effect, and the
  dashboard and `GET /api/status` show the new endpoint list.
  The reload is validated like a startup load: a missing file,
  bad JSON, or invalid config logs a warning and keeps the
  running config, so a bad edit never stops the monitor. Flap
  state resets on a reload, and `history_file` is not re-read
  (changing it still needs a restart).

- **0.13.0** — SLA reporting: an endpoint can declare
  `sla_target` (a percentage, e.g. 99.9) in the config, and
  `--sla-report [YYYY-MM]` prints that calendar month's uptime
  per endpoint against its target, with a breach list (worst
  shortfall first, in percentage points). Skipped checks,
  unconfirmed failures below the flap threshold, and maintenance
  rounds are excluded, like everywhere else; a month with no
  counted checks reports "no data" and is not a breach. Bad
  targets (not a number, ≤ 0, or > 100) are rejected at config
  load. With no month given, the current month is used.

- **0.12.0** — JSON API for the dashboard: `GET /api/status`
  returns `{"generated_at", "endpoints": [...]}` with one object per
  endpoint — status (same rules as the dashboard, including
  unconfirmed failures still showing UP), uptime all-time / 24h /
  7d (`null` when no data in that window), most recent latency,
  last check time, dependency, and maintenance windows. Served by
  the same dashboard server, `Content-Type: application/json`;
  anything else still 404s.

- **0.11.0** — Static status-page generator: `--status-page PATH`
  writes a self-contained HTML status page from the persisted check
  history — current status per endpoint, uptime all-time / 24h / 7d,
  most recent latency, an inline latency sparkline, and a
  recent-incidents list (consecutive confirmed-down checks grouped
  into one incident, with start, end or "ongoing", duration, and
  failed-check count; skips, unconfirmed failures, and maintenance
  rounds are not incidents). The page has no external references
  (no scripts, stylesheets, images, or links), so it can be hosted
  anywhere or opened straight off disk. It is a snapshot —
  regenerate it to update it. Combines with `--once` to check
  first, then render. The file is written atomically, like history
  persistence.

- **0.10.0** — Maintenance windows: an endpoint can declare
  `maintenance_windows` — recurring weekly windows (`start` /
  `end` "HH:MM" in local time, optional `days` selector: a day,
  a list of days, `"weekdays"`, or `"weekend"`; overnight windows
  like 22:00–02:00 supported). During a window the endpoint is not
  checked: the round is recorded as maintenance, no alert fires,
  flap state is untouched, and uptime math and the latency sparkline
  exclude it. The dashboard shows a MAINTENANCE status and a
  Maintenance column listing each endpoint's windows. A dependency
  in maintenance skips its dependents, like a down dependency.
  Bad window specs are rejected at config load.

- **0.9.0** — Response-body assertions: an `http` endpoint can
  require the body to contain a substring (`expect_body`) or match
  a regex (`expect_body_regex`); a 200 that serves an error page is
  now DOWN, with the failed assertion named in the error. The body
  is only read when an assertion is configured (at most 1 MiB),
  non-UTF-8 bodies decode leniently instead of crashing, and a bad
  regex, a non-string value, or either key on a `tcp` endpoint is
  rejected at config load.

- **0.8.0** — Flap detection: an endpoint only counts as DOWN (and
  only alerts) after `flap_threshold` consecutive failed checks
  (default 3, configurable in the config or with
  `--flap-threshold`). Failures below the threshold are recorded as
  unconfirmed — logged, but no alert, no uptime penalty, and the
  endpoint stays UP on the dashboard. A success resets the counter;
  a success after a confirmed outage sends the recovery alert.
  Unconfirmed failures also do not skip dependents: a dependency is
  only "down" for its dependents once its outage is confirmed.
  Non-integer or non-positive thresholds are rejected at config
  load.
  `depends_on` naming another endpoint, and when the dependency is
  DOWN, SKIPPED, or never checked, the dependent is recorded as
  SKIPPED instead of being checked — not DOWN, not counted against
  uptime, no alert. Skips propagate down a chain and the dependent
  resumes on the next round after the dependency recovers. Unknown
  dependency names and dependency cycles are rejected at config
  load. The dashboard shows a SKIPPED status and a Depends on
  column; history entries carry the skip and the dependency name.

- **0.6.0** — Windowed uptime on the dashboard: `History.uptime_pct_window(name, seconds)` reports the share of up checks in the last N seconds, and the dashboard shows Uptime 24h and Uptime 7d columns next to the all-time figure. A window with no recorded checks shows `-`, not 0%.

- **0.5.0** — HTTPS endpoints with a custom CA bundle and client
  certificates: `cafile`, `cert`, and `key` per `http` endpoint.
  `cafile` trusts a private/self-signed CA, `cert` + `key` do
  mutual TLS. Without them, `https://` checks verify against the
  system CA store as before; a bad cert file fails the check
  instead of crashing. Tested against a local TLS server with
  openssl-generated certs — no live external server needed.

- **0.4.0** — Configurable alert hooks: `webhook_url` in the config
  (or `--webhook-url`) POSTs a JSON payload to the given URL when an
  endpoint changes state (up -> down or down -> up). The first check
  of an endpoint sets its baseline and sends nothing; a failed
  delivery logs a warning and never stops the monitor.
- **0.3.0** — Per-endpoint latency sparkline on the dashboard: an
  inline SVG of the last 20 recorded latencies per endpoint, scaled
  to that endpoint's own min/max (flat when history is flat, `-`
  with fewer than two points).
- **0.2.0** — Persist history to disk across restarts: `history_file`
  in the config (or `--history-file`), loaded on startup, saved after
  every check round and on shutdown. Corrupt history files log a
  warning and start empty instead of crashing.
