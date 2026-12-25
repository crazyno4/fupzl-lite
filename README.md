# litefupzl

`litefupzl` is a lightweight browser runner for checking that a
cookie-authenticated forum session can log in, pass browser challenges, and
perform human-like read activity.

It does not reply, create topics, or run lottery actions. The only optional
write action is the bounded mutual-like pass described below.

## Features

- Anonymous browser-challenge prewarm on a disposable page; authenticated
  navigation starts on a fresh page with no inherited challenge frames.
- Cookie login proof with authenticated browser-session checks.
- Current-session device proof uses Discourse's dropdown-free auth-token row;
  spoofed Windows/macOS/Linux labels are observation-only.
- Read-only topic browsing with human-like scrolling and retry behavior.
- Per-run never-read topic quota derived from a 30-day target.
- Optional mutual-like pass for configured usernames.
- Per-browser `/topics/timings` status diagnostics in redacted logs.
- Default-on cookie refresh from the already-authenticated browser context; set it to `false` to disable write-back.
- A lightweight scheduler dispatches the actual oneshot using the existing PAT.
- Timestamped runtime report Releases retain the latest 15 generated report/tag pairs.
- Dispatched scheduled runs preserve the repository cookie-refresh switch.
- Playwright `1.60.0`, the platform-specific dependency locks, and the default
  Windows 2025 runner are pinned.
- A Playwright browser-driver crash is classified separately from an invalid
  cookie and retried once only before credential injection begins. Later crashes
  stop the slot because the server may already have consumed or rotated `_t`.
- Scheduled oneshot runs use an OS-process watchdog so a wedged Playwright RPC cannot hold the job for hours.
- A rotated durable cookie is synchronized from the final live browser context immediately before teardown, never from an early post-login candidate.
- GitHub Actions run cleanup with recent-run retention.
- Artifact upload is disabled by default and must be enabled per manual run.

## Local use

The oneshot workflow defaults to `windows-2025` with system Google Chrome and
a temporary persistent browser profile. It uses the runner's direct connection.
Set the `LITEFUPZL_RUNNER_OS` repository Variable or the manual `runner_os` input
to select another runner. Linux runners retain the WARP setup. The
`browser_backend` input defaults to `auto`, which chooses Chrome on Windows and
Camoufox on Linux even when a repository browser Variable is set. Select
`configured` manually to apply the repository's browser Variables or Secrets.

Challenge completion waits for automatic browser navigation before recovery.
All browser-issued Cookies remain in the live context during that wait.

```powershell
python -m pip install -e ".[test]"
python -m pytest -q
```

Create a local `.env.local` when running outside GitHub Actions:

```env
LITEFUPZL_COOKIES_JSON=["_t=<account1_redacted>"]
LITEFUPZL_DURATION_MINUTES=5
# Optional quota overrides; these are the built-in defaults.
LITEFUPZL_MONTHLY_TOPIC_TARGET=500
LITEFUPZL_SCHEDULE_RUNS_PER_DAY=2
LITEFUPZL_TOPIC_PREFETCH_PAGES=7
LITEFUPZL_TOPIC_PREFETCH_MAX_PAGES=10
LITEFUPZL_HEADLESS=true
LITEFUPZL_BROWSER=camoufox
LITEFUPZL_PROXY_SERVER=
LITEFUPZL_VIRTUAL_DISPLAY=true
LITEFUPZL_OUTPUT_DIR=output/litefupzl
LITEFUPZL_COOKIE_REFRESH_ENABLED=true
LITEFUPZL_MUTUAL_LIKE_USERS_JSON=[]
```

Run the main job:

```powershell
python apps/litefupzl/main.py
```

Run diagnostics:

```powershell
python apps/litefupzl/auth_probe.py
python apps/litefupzl/probe_browser.py
python apps/litefupzl/cf_probe.py
```

Authenticated diagnostics are manual tools. They can create a real browser
session but do not persist a rotated production `_t`; the scheduled oneshot
therefore never launches them automatically after a failure. The main runner
retries only a classified browser-driver crash before credential injection.
Once login injection may have started, it preserves the failure without starting
another browser authentication attempt.

GitHub Actions launches `apps/litefupzl/watchdog.py`, which supervises the
credentialed runner as a separate process group. The default hard limits are
five minutes for startup, two minutes for anonymous prewarm and page replacement,
ten minutes for subsequent pre-login/browser RPC work, the
configured read duration plus ten minutes after authenticated login, two
minutes for final Cookie synchronization after slot completion, and one minute
for cleanup after a reported driver crash. A hard timeout exits nonzero and
writes only redacted phase metadata to `watchdog_state.json`.

## Cookie format

`LITEFUPZL_COOKIES_JSON` contains one or more account Cookie values. Every
format below is accepted, and the legacy cookie environment alias behaves the
same way.

### Bare `_t` value (recommended)

Paste only the `_t` Cookie value, without the `_t=` prefix. Single account:

```env
LITEFUPZL_COOKIES_JSON=<account1_redacted>
```

Multiple accounts are separated by a newline, comma, pipe, or whitespace. Each
bare value is converted to `_t=<value>` automatically:

```text
<account1_redacted>
<account2_redacted>
<account3_redacted>
```

```env
LITEFUPZL_COOKIES_JSON=<account1_redacted>,<account2_redacted>,<account3_redacted>
```

### Full Cookie header

One account per line. Multiple Cookies for the same account stay on the same
line separated by `;`:

```env
LITEFUPZL_COOKIES_JSON=_t=<account1_redacted>; _forum_session=<session_redacted>
```

```text
_t=<account1_redacted>; _forum_session=<session1_redacted>
_t=<account2_redacted>; _forum_session=<session2_redacted>
```

### JSON array

Still fully supported. Bare `_t` values, full Cookie headers, and `_t=...`
strings are all accepted as array items:

```json
["_t=<account1_redacted>", "_t=<account2_redacted>", "_t=<account3_redacted>"]
```

```json
["<account1_redacted>", "<account2_redacted>"]
```

Use a JSON array when configuring multiple accounts in `.env.local`, because
that file is parsed line by line and cannot hold a multi-line raw value.

### JSON string

A single account may also be supplied as a JSON string:

```env
LITEFUPZL_COOKIES_JSON="_t=<account1_redacted>"
```

### Behavior

- Each parsed account string becomes one sequential slot: `slot-001`,
  `slot-002`, and so on.
- Cookie values are normalized to percent-encoded form, so raw and already
  encoded `_t` values are interchangeable.
- `_t=` is added only for bare values that do not contain `=`. A full Cookie
  header such as `_t=...; _forum_session=...` is kept as supplied.
- Use only the durable login Cookie `_t`. Do not add short-lived
  browser/session Cookies such as `_forum_session` or `cf_clearance` to the
  Secret.
- Probe commands are quick diagnostics and currently use only the first slot.
- In GitHub Actions Secrets and normal environment variables, a multi-line
  Secret value can hold one bare `_t` value per line. In `.env.local`, use the
  JSON array form for multiple accounts.

## GitHub Actions setup

Configure sensitive values as repository Secrets. Non-sensitive settings may
use repository Variables; Variables take priority, with Secrets retained as a
backward-compatible fallback.

`Settings` → `Secrets and variables` → `Actions`

### Secrets

#### `LITEFUPZL_COOKIES_JSON`

Required. One or more account Cookie values used by the browser session.
Accepted formats are bare `_t` values, full Cookie headers, JSON strings, and
JSON arrays; see [Cookie format](#cookie-format) for the complete rules.

If the oneshot reports `COOKIE_INVALID` and cookie refresh reports
`COOKIE_REFRESH_LOGIN_COOKIE_MISSING`, replace the affected slot's `_t` with a
current, valid Linux.do login cookie in this repository's Actions Secret. Repeat
this for each fork whose oneshot is failing. The runner cannot restore a login
cookie after the forum has invalidated it. After updating the secret, run a
manual oneshot and check the redacted timeline for successful login and cookie
refresh before relying on the schedule.

Single account Secret (paste only the `_t` value, no `_t=` prefix):

```text
<account1_redacted>
```

Multi-account Secret (one bare `_t` value per line):

```text
<account1_redacted>
<account2_redacted>
<account3_redacted>
```

Legacy JSON array (also the recommended form for `.env.local`):

```json
[
  "_t=<account1_redacted>",
  "_t=<account2_redacted>"
]
```

Full Cookie header form:

```text
_t=<account1_redacted>; _forum_session=<session_redacted>
```

#### `LITEFUPZL_ACTIONS_ADMIN_TOKEN`

One PAT is shared by scheduled dispatch, same-context Cookie Secret refresh,
and runtime report publication/retention. No additional Token Secret is needed.
The legacy administrator-token Secret name remains supported.

For a fine-grained PAT, select only your own fork and grant:

- **Actions: Read and write** - dispatch the oneshot workflow;
- **Contents: Read and write** - create report tags/Releases and delete old reports;
- **Secrets: Read and write** - persist the final durable Cookie;
- **Metadata: Read** - included by GitHub.

The PAT is injected separately into the dispatch, Cookie refresh, and report
steps. It is not passed to checkout, dependency installation, or report assets.
A missing/expired PAT makes dispatch fail visibly. A report permission failure
is reported as a warning without rerunning authentication or replacing its
result. Local runs can omit the PAT when Cookie refresh is disabled.

Do not place this token in code, commits, logs, or artifacts.

### Variables or Secrets

#### `LITEFUPZL_MUTUAL_LIKE_USERS_JSON`

Optional. A JSON array of usernames for the bounded mutual-like pass.

Example:

```json
["user_a", "user_b", "user_c"]
```

Missing, empty, malformed, or `[]` disables mutual-like entirely.

When enabled, each cookie slot independently:

1. waits until roughly half of that slot's read duration has elapsed;
2. fetches each target user's recent replies and topic first posts from the
   last 30 days;
3. processes candidates from oldest to newest;
4. skips content that is already liked, not likeable, or belongs to the
   current account;
5. sends at most 25 likes total for that slot.

The per-target quota is `floor(25 / username_count)`. For example, three
target usernames allow at most eight likes per target in one slot. If more than
25 usernames are configured, the per-target quota is zero and the pass is
skipped for that slot.

This value may be stored in Variables or Secrets. Prefer Secrets if the target
usernames are sensitive operational data.

### Additional Variables or Secrets

#### `LITEFUPZL_SITE`

Forum host name. Default: `linux.do`.

#### `LITEFUPZL_DURATION_MINUTES`

Default read duration per cookie slot when the manual input is empty. Default:
`40`.

Slots run sequentially, not in parallel. For example, if this is `40` and
`LITEFUPZL_COOKIES_JSON` contains two accounts, the main work can run
for about `40 + 40 = 80` minutes, plus setup, login verification, probes, and
cleanup overhead. Keep the workflow timeout in mind when adding more accounts.

#### `LITEFUPZL_MONTHLY_TOPIC_TARGET`

Minimum number of never-read topics targeted in a fixed 30-day period. Default:
`500`.

#### `LITEFUPZL_SCHEDULE_RUNS_PER_DAY`

Number of scheduled runs per day used for quota calculation. Default: `2`,
matching the two cron entries in `oneshot.yml`.

With the defaults, every cookie slot targets:

```text
ceil(500 / (30 * 2)) = 9
```

Only a topic explicitly returned as `unseen=true` is eligible. It is counted
only after the browser observes an HTTP 200 response from `/topics/timings`
whose submitted `topic_id` matches that topic. A previously read topic with new
replies remains available to the normal reading flow but does not count toward
this target.

#### `LITEFUPZL_TOPIC_PREFETCH_PAGES`

Minimum latest-topic pages fetched before reading. Default: `7`.

#### `LITEFUPZL_TOPIC_PREFETCH_MAX_PAGES`

Maximum latest-topic pages fetched when the unseen pool is still below the
per-run target. Default: `10`.

All four quota variables are optional. When the target is still incomplete,
the remaining slot time is dynamically divided by the number of missing new
topics. Navigation, dwell time, and normal scrolling all use that budget. Once
the target is met, the remaining slot follows the existing reading behavior.

#### `LITEFUPZL_HEADLESS`

Browser headless mode. Use `true` or `false`. Default in Actions: `false`.

#### `LITEFUPZL_BROWSER`

Browser backend to use.

Supported values:

- `chromium`
- `firefox`
- `camoufox`
- `patchright-chromium`
- `chrome`

Default in Actions: `auto`. It selects system Google Chrome on the default
Windows 2025 runner and Camoufox on Linux. Use the manual `browser_backend`
input `configured` to apply the repository browser Variable or Secret.

#### `LITEFUPZL_PROXY_SERVER`

Proxy URL passed to the browser, for example:

```text
http://127.0.0.1:1080
```

Leave empty for no browser proxy.

#### `LITEFUPZL_VIRTUAL_DISPLAY`

Use a virtual display when running a non-headless browser on Linux. Use `true`
or `false`. Default in Actions: `true`.

#### `LITEFUPZL_OUTPUT_DIR`

Directory for local redacted output files. Default: `output/litefupzl`.

#### `LITEFUPZL_CF_PROBE_URL`

Challenge-probe URL. Default: `https://linux.do/challenge`, where a normal 404
outside a Cloudflare page is treated as success. Set this only to a target you
are authorized to test.

#### `LITEFUPZL_CF_PROBE_TIMEOUT_SECONDS`

Maximum challenge handling time for the challenge probe. Default: `120`.

#### `LITEFUPZL_ACTIONS_RUNS_KEEP`

Number of recent workflow runs to keep during cleanup. Default: `15`.

#### `LITEFUPZL_COOKIE_REFRESH_ENABLED`

Cookie refresh switch for local runs and scheduled GitHub Actions runs. Default:
`true`.

When unset, same-session write-back is enabled. Set the repository Variable
(preferred) or Secret `LITEFUPZL_COOKIE_REFRESH_ENABLED=false` to disable it for
scheduled runs. The legacy environment-variable alias remains supported;
Variables take priority over Secrets.

Manual runs use the `cookie_refresh_enabled` workflow input for that single run.
An explicit string `false` from the manual input takes priority over repository
Variables and Secrets.

For local runs, use the same names as environment variables or put them in
`.env.local`.

## Scheduling and runtime report Releases

The two workflow entry points have separate responsibilities:

1. **litefupzl scheduler** (`scheduler.yml`) runs at 01:30 and 07:30 UTC
   (09:30 and 15:30 UTC+8). It uses the existing PAT to dispatch `oneshot.yml`
   on the current fork's default branch. There is no hardcoded owner or branch.
2. **litefupzl oneshot** (`oneshot.yml`) accepts only `workflow_dispatch`.
   It keeps the existing serialized browser/Cookie lifecycle and manual inputs.
   Scheduler success means the dispatch was accepted; check the separate
   oneshot run or its report for the execution result.

Fork owners must enable Actions, add the Cookie Secret and the existing PAT,
and enable **litefupzl scheduler**. Do not edit or reuse the upstream owner's
account credentials. The scheduler does not re-enable a manually disabled
oneshot; the owner must deliberately enable it again.

After the reader exits and final same-context Cookie synchronization finishes,
**Publish runtime report** runs even after setup/reader failures where the job
can still run steps. Each report uses a UTC timestamp, run ID, and attempt:

```text
runtime-20261114T163000Z-123456789-1
```

Each report Release contains only newly generated `report.json` and `report.md`.
They contain allowlisted execution states, phase/warning codes, boolean checks,
counts and timing metadata. They never publish raw stdout, WARP/proxy logs,
Cookie/token values, usernames, full user agents, device names, IPs, locations,
or topic identifiers. Existing detailed artifacts remain a separate manual
opt-in. Missing or malformed input produces a safe unavailable report.

Reports also retain up to 16 authentication observations using fixed phase and
result names, together with final durable-cookie presence and refresh error codes.

The new Release is uploaded completely before pruning. Only records owned by
this report publisher, using its strict `runtime-*` naming and ownership marker,
are eligible. Retention keeps the newest **15 published reports** and removes
each old Release together with its matching annotated tag. Owned incomplete
drafts and orphan tags are reconciled after a successful publication. Other
version tags/Releases are preserved. Report Releases set `make_latest=false`
and do not alter the default branch. Publication/cleanup failure cannot retry
the reader or overwrite its
exit result. Hard runner loss or cancellation can prevent a report from being
published.

Creating timestamped report tags provides repository activity without dummy
commits. This aims to reduce inactivity-related schedule shutdowns; GitHub does
not document a guarantee that these operations reset its 60-day inactivity
clock. Splitting workflows alone cannot revive a scheduler already disabled by
GitHub. Manual dispatch remains available, and PAT expiry or platform-level
Actions restrictions still require owner action.

## Manual workflow inputs

### Main run

#### `duration_minutes`

Optional manual runtime override. Leave empty to use
`LITEFUPZL_DURATION_MINUTES`. This value is also per cookie slot.

#### `cookie_refresh_enabled`

Default: `true`. Set it to `false` to disable refreshed-cookie write-back for a
manual run. The explicit string `false` takes priority over any repository
Variable or Secret configured as `true`.

`scheduler.yml` passes the reserved string `configured`, which resolves the
repository Variable/Secret `LITEFUPZL_COOKIE_REFRESH_ENABLED` (including its
legacy alias). This prevents the dispatch default `true` from overriding a
repository-level `false`. Direct manual runs still default to `true`; enter
`configured` to follow the repository policy.

#### `cookie_refresh_probe`

Set to `true` to run the redacted GitHub secret persistence probe.

#### `upload_artifacts`

Set to `true` to upload redacted debug artifacts for this manual run.

Default: `false`.

### Probe run

#### `probe`

Choose one:

- `auth`: verifies authenticated browser-session access.
- `browser`: runs browser read/timing diagnostics.
- `cf`: runs the configured challenge probe in a fresh unauthenticated context and never injects the configured production `_t`.

#### `upload_artifacts`

Set to `true` to upload redacted debug artifacts for this manual probe run.

Default: `false`.

## Output and logging

Local output files are written under `LITEFUPZL_OUTPUT_DIR`.

Console logs are intentionally coarse-grained and designed to be public-safe:

- raw cookies are redacted;
- usernames are redacted;
- topic ids and topic titles are redacted;
- token values are not printed.

Login verification is shown as a single `login-check` step in console logs.
Detailed login proof events are written only to local output files, which are
uploaded by GitHub Actions only when a manual run sets `upload_artifacts=true`.

Mutual-like console logs show only aggregate state: enabled or skipped, target
count, and total liked count. They do not show usernames, post ids, topic ids,
titles, URLs, or concrete like targets. Per-candidate mutual-like debug records
use aliases such as `target-001` and `candidate-0001` and are written to local
output files only.

For each observed `/topics/timings` request, diagnostics include:

- timestamp;
- slot alias;
- browser backend;
- URL category;
- HTTP status code.

`oneshot_summary.json` also reports `new_topic_target`,
`new_topics_confirmed`, and `new_topic_target_met` for every slot. An exhausted
pool or unmet target is recorded as a warning rather than being reported as a
successful quota.

## Cookie refresh behavior

HTTP fallback requests synchronize durable `_t` rotations with the browser.
The browser retains its `_forum_session` and `cf_clearance` so its page CSRF
token and completed challenge remain associated with the active session.
Runtime reports include timings response counts. A run with rejected timings
and zero successful timings responses exits with `TIMINGS_REJECTED` and a
nonzero exit code. The report also includes login proof and Cookie refresh results.

Cookie refresh is enabled by default. Set `LITEFUPZL_COOKIE_REFRESH_ENABLED=false`
locally or for scheduled runs, or set the manual `cookie_refresh_enabled` input
to the string `false`, to disable write-back explicitly.

When enabled, the runner:

1. extracts refreshed browser cookies from the authenticated context;
2. drops volatile cookies such as `_forum_session` and `cf_clearance`;
3. relies on the login proof already completed in that same browser context;
4. writes the latest durable cookie JSON back to `LITEFUPZL_COOKIES_JSON`.

If the supplied credential contains `_t`, the final context must contain a
nonblank `_t` before write-back or an `unchanged` result. Missing or empty values
produce a refresh warning and preserve the existing Secret. The runner never
substitutes the old `_t` for a missing final browser value.

The durable `_t` can rotate while the authenticated browser context is active,
which makes the repository's source value stale. The runner therefore must
extract and persist the latest `_t` from the same context that completed login.
It does not open a second browser with the candidate token, because that can
rotate `_t` again and persist an already-stale value. If extraction or GitHub
secret write-back fails, the secret is not updated.
