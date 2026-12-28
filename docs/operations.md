# Operating Toolframe

The CLI, management API and Dashboard use the same durable operation engine.
Use plans to inspect a change before applying it, and operation IDs to inspect
or cancel work after it starts.

The native command is `toolframe`; the Python package entry point is
`toolframe-core`. Put `--home PATH` before the subcommand to select an application.
The native launcher's `--version` and `-V` flags print its version without
preparing Python or contacting a package index.

## Plugin sources and candidates

Plugins can come from these sources:

| Source | Form |
| --- | --- |
| Local directory | `path:/absolute/directory` |
| Git revision | `git+https://host/repo.git@ref#subdirectory=path` |
| Wheel | A wheel file or HTTPS wheel URL |
| Package index | `pypi:distribution==version` or a bounded version range |

Git refs resolve to full commits. Local edits receive new content identities even
when the package version stays the same. Workers execute captured wheels, not live
editable imports. Each wheel supplies one `toolframe.plugins` entry point and one
stable plugin ID.

`plugin add` installs and validates a package, leaving it disabled unless you pass
`--enable`. Validation reports capture/build, environment, import, configuration
and resource preflight separately. `plugin validate ID --runtime` exercises a
temporary application and store; it does not certify live business health.

`plugin update ID` resolves the source again and stages a candidate without
changing the active generation. Use it to pick up new wheel bytes or dependency
resolution, or pass `--source SOURCE` to change the requested source or version.
Named application recipes select compatible stable versions during initialization,
write exact sources and locks, and retain their original ranges for explicit
updates. See [application recipes](application-templates.md) for selection,
isolation and offline behavior.

Review and apply the update:

```sh
toolframe --home ./my-app plan --action reload --id plugin-id --json
# Replace PLAN_ID with result.plan_id from the completed plan.
toolframe --home ./my-app plugin reload plugin-id --plan-id PLAN_ID
toolframe --home ./my-app plugin status plugin-id --json --check
```

A plan binds the candidate content, composition revision, worker generations,
catalog and schema history. Changed inputs produce a stale-plan error. `reload`
does not enable a disabled plugin; use `enable` to restore its services, pages
and tools. Status distinguishes the installed candidate, active generation,
recent health, missing dependencies and last operation.

`enable` and `apply` reuse the latest installed candidate when its source matches
the composition, even after the original source or an older binary bundle has
been removed. They verify the retained wheel and rerun import/configuration
preflight. `reload` and `validate` also retain installed index selections,
including `pypi:package>=minimum,<ceiling` ranges. Local directories, wheel paths
and Git refs are captured afresh. A missing or modified retained wheel is an error
rather than an implicit package upgrade. Missing environments are restored from
their exact locks when the runtime profile is unchanged; required dependencies
must be cached or downloadable.

`plugin stop ID --force` explicitly terminates workers. A manual stop remains
fenced until `enable`, `reload` or `apply` explicitly resumes it. Normal reload
drains admitted work and requires cleanup before starting a replacement. See
[lifecycle and recovery](architecture.md#workers-reload-and-recovery) for drain
timeouts, failed activation and schema-repair rules.

## Application home and restart

The application home contains `toolframe.toml`, `toolframe.lock`, private
`.toolframe/` runtime state and persistent `data/`. Keep that home to retain the
application's identity, credentials and records. Keep private state and
credentials out of version control. Plugin source can live in a separate
directory; installing a wheel makes routine startup independent of the author's
virtual environment and build tools.

Once setup has prepared the application, run the official CLI from its home:

```sh
cd my-app
toolframe serve
```

The native launcher accepts `toolframe` with no arguments as well. `uvx toolframe`
is the equivalent tool-runner entry point. These commands select the current
directory; they do not search parent directories or hidden QA homes. For an
explicitly selected home, use `toolframe --home /path/to/app serve`. First-time
asset builds, provider installation and credential provisioning are setup work;
routine restart does not require a project-specific startup script or repeat setup.
Native runtime downloads on a fresh machine are described in the
[runtime guide](runtime.md).

Once Core is listening, the terminal shows the application name, Core version,
local URL and an alphabetical list of plugin IDs enabled in `toolframe.toml`.
Plugins start in the background. Run `toolframe status --check` from the
application home to check readiness.

By default, foreground logs show warnings, errors and plugin failures on stderr.
See [Service logging](logging.md) to select outputs, levels, formats and retention.
Interactive terminals use color. Set `NO_COLOR` to request plain text. Pipes
and files receive plain text automatically.

Press Ctrl+C once to stop. Core prints `Stopping…`, drains the workers, closes
its state and prints `Stopped.` when shutdown completes. A clean stop exits
with status 0.

Starting from a directory without `toolframe.toml` or an existing local Core
journal fails with `application_not_initialized` (exit 2), before creating app
state or installing a skill. Run `toolframe init` in the intended new home, or
select the existing home with `--home`. An existing journal, or explicitly
configured PostgreSQL journal, retains its recovery path when configuration is
missing or invalid. The CLI marks that application not ready while keeping
management recovery available; repair the selected configuration before applying
changes. It does not silently choose a different application.

## Clear download and Web build caches

Run `toolframe cache clean` from the application home to preview paths, estimated
sizes and skipped targets. Use `--home PATH` to select another application.
Preview works while Core is running. To clear the listed entries, stop Core,
let builds finish, then repeat the command with `--apply`.

```sh
toolframe --home ./my-app cache clean
toolframe --home ./my-app cache clean --apply
```

| Selection | Scope |
| --- | --- |
| `cache clean` | Both application caches below |
| `cache clean uv` | The application's dedicated `.toolframe/uv-cache` |
| `cache clean web` | Web downloads and generated Tailwind files under `.toolframe/authoring/prepare-cache` and the older `.toolframe/web-build-cache` |
| `cache clean --shared-uv` | Only the shared cache reported by the selected uv executable |

Most native installations share uv downloads with other projects. If the
application has no dedicated cache, the application command skips uv and shows
the configured path. It leaves download locations unchanged. The
[official container](container.md#data-permissions-and-upgrades) uses a dedicated
cache by default.

Preview `toolframe cache clean --shared-uv` separately. Check the path before
adding `--apply`. This clears cached packages and temporary `uvx` environments
for **all projects sharing that directory**. The command respects `UV_CACHE_DIR`
and refuses application-owned paths in shared mode. It cannot be combined with
`uv` or `web`. Avoid clearing caches used by symlink installations. Toolframe
checks its own environments but cannot discover every other project's links.

Cleanup preserves the uv executable, Python and installed plugin environments,
retained wheels, sealed Web assets, configuration, credentials and application
data. Future installs, updates or builds may need network access. Reported sizes
are estimates because files may share disk blocks.

Use `--json` with either mode for a report containing `mode`, `targets` and
`warnings`. Each target includes its path, kind, status, estimated bytes and
any reason for skipping it. A busy application, a build in progress, an
unavailable uv lock or an unsafe cache layout blocks cleanup and returns exit
code 4. The command never stops processes or forces a lock.

## Composition and local development

`toolframe.toml` holds the desired configuration. `toolframe.lock` records exact
artifacts and environments; the Core journal records actual generations,
candidates, interrupted operations and recovery information. CLI and API edits
compare revisions and replace TOML atomically. Use `--expected-revision` to
protect a managed edit against concurrent changes.

After editing TOML manually, run `plan`, review its result, then run
`apply --plan-id PLAN_ID`. Invalid TOML remains visible through management so
operators can diagnose and repair it.

`export --output PATH` writes a reviewable composition without overwriting an
existing file. Exports and management views redact schema-marked secrets and
credentials. Restore required secrets from the operator's original configuration
before applying an exported copy.

For local distributions, set `[packages] find_links=["/absolute/wheelhouse"]`.
`TOOLFRAME_WHEELHOUSE` provides the equivalent launcher/host override. Verified
Intel companion wheels do not add cache paths to `toolframe.toml`; explicit local
wheels with the same filename take precedence for plugin resolution. See
[runtime preparation](runtime.md#package-sources-and-companion-wheels).

### Watch local sources

Choose the sources for one `serve` run, or set `watch = true` on individual
plugins in `toolframe.toml` for a persistent default.

```sh
toolframe --home ./my-app serve --watch notes
toolframe --home ./my-app serve --watch-all
```

Each flag replaces the TOML selection for this run. Use one at a time. A target
must have a local project directory with `pyproject.toml`, for example
`source = "path:plugins/notes"`. A single invalid target stops startup.
`--watch-all` reports skipped wheels, remote sources and missing projects.
Neither flag changes the configured sources, package versions or watch settings.

Core waits for stable content before rebuilding. It reloads enabled plugins and
only validates disabled or manually stopped ones. Starting with either watch
flag preserves all manual stops, including unselected and skipped plugins.
Without a flag, only plugins watched through TOML keep their manual stops on
restart. Use `plugin enable`, `plugin reload` or `apply` to resume them.
Watch never migrates existing data, forces termination or restarts Core.

#### Follow a rebuild

Watch reports the plugin, source digest, action and phase on stderr. It takes one
snapshot per stable edit, prepares declared Web assets in staging, builds a
wheel and validates it. Edits made during the build are checked on the next pass.
A failed digest waits for another edit. For project-specific generated files,
add relative patterns to `.toolframeignore`. Core already excludes `build/`,
`dist/`, `node_modules/` and its private runtime directories. If the project
contains the application home, Core also excludes that app's generated
`toolframe.lock` from both source snapshots and watch checks.

On Ctrl+C, Core stops polling and cancels in-flight watch preparation, including
its build subprocesses. A replacement that has reached disposal finishes through
the normal lifecycle before shutdown.

If preparation or validation fails, fix the reported input and save again.
The previous healthy generation keeps serving. If existing data needs a schema
change, review `toolframe --home ./my-app migrate plan notes --json`. Watch
leaves the migration for an explicit operator decision. A failed activation can
restart the previous candidate with a new generation. If the new factory
fails to load, Core still checks that its worker and descendants have exited
before releasing ownership. For Python syntax errors, the report includes
the filename and line when the worker supplies them, even after recovery.
See [recovery rules](architecture.md#workers-reload-and-recovery).

To follow rebuilds from a script, supply a separate event file. Run the second
command in another terminal.

```sh
toolframe --home ./my-app serve --watch notes --watch-events ./watch.jsonl
tail -n 0 -F ./watch.jsonl | jq --unbuffered -c 'select(.schema_version == 1 and .event == "result")'
```

The path is relative to the working directory. Choose a new file in an existing
directory or reuse a closed Toolframe watch file. Keep it outside watched
projects, `.toolframe/` and `data/`. Core rejects unrelated files (including
empty files), links, locks and `-`. It appends and flushes one JSON object per
line. Regular server output and `--json` keep their usual behavior.

| Field | Meaning |
| --- | --- |
| `schema`, `schema_version`, `timestamp` | `toolframe.watch`, version `1`, UTC observation time |
| `host_run`, `plugin_id`, `event` | Session, plugin and event. Selection emits `watching` or `skipped`. An empty selection emits `idle` with a null plugin. |
| `operation_id`, `source_hash`, `action`, `phase` | Every `progress` and `result` links a journal operation to the source digest, `reload` or `validate`, and the last stage reached. |
| `status` | Progress is `running`. Results are `succeeded`, `blocked`, `failed`, `failed_recovered` or `cancelled`. |
| `candidate`, `active_candidate`, `generation` | Prepared candidate and actual serving candidate and generation at the result. Missing values are null. |
| `diagnostic` | A safe code, message and available location or follow-up actions. Migration actions include a ready-to-run `argv`. Raw command output and plugin settings are excluded. |

Wait for a `result` with `action=reload`, `status=succeeded` and matching
candidate IDs before using the new generation. A completed validation can
still report a blocked activation. Look up the operation with
`toolframe --home ./my-app operation status OPERATION_ID --json`.

### Plugin environment settings

A plugin can expose individual configuration fields through the Core process
environment. For example, when `object-store-s3` exposes `bucket`, set
`TOOLFRAME_PLUGIN__OBJECT_STORE_S3__BUCKET` before starting Core. Use the
registered plugin ID in uppercase, replace each hyphen with an underscore, and
append the uppercase field name after the second double underscore.

Authors opt in with `"x-toolframe-env": true` on a public, top-level
`config_schema.properties` entry. Use a lowercase snake_case name and an
explicit type of `string`, `boolean`, `integer`, `number`, or `array` with
`items.type` set to `string`. Core preserves strings verbatim, including an
empty string. Booleans, integers and finite numbers use JSON syntax. Supply
a string array as complete JSON, for example `["reports.read","reports.write"]`.
It replaces the full TOML array. Configure nested objects in TOML.

The environment value takes precedence over TOML. With both omitted, the plugin
receives its usual configuration and can apply its own default. Core validates
the effective configuration against the complete schema before activation.
An invalid override fails preflight. The candidate ID includes the effective
configuration, and the worker receives it in `context.config`. The TOML file
retains the operator's original values. Restart Core after changing its launch
environment, including when reusing an installed wheel.

Private AWS identity uses the same plugin ID with `AWS_PROFILE`,
`AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY` and `AWS_SESSION_TOKEN` as reserved
keys. Supply those inputs in the launch environment. Core forwards their exact
names only to the active worker for that plugin. Core rejects these private keys
at any depth in TOML plugin settings and management operation parameters,
including objects inside arrays. Package builds, metadata and
scratch validation run with the scoped variables removed. Private inputs stay
outside the candidate configuration and its digest. After rotating credentials,
restart Core with the new environment.

## LAN access

The default listener is `127.0.0.1`. Override it for one run:

```sh
toolframe --home ./my-app serve --host 0.0.0.0
```

To save the listener when creating an application:

```sh
toolframe --home ./my-app init --template entry-register --host 0.0.0.0
toolframe --home ./my-app serve
```

For an existing application, set `host = "0.0.0.0"` under `[application]` in
`toolframe.toml` and restart Core. `serve --host` overrides that value for its
process without editing the composition. A specific LAN IP or IPv6 address is
also supported; use `--host ::` for all IPv6 interfaces. Host values must be IP
addresses or `localhost`, without a URL, brackets or port.

On another device, open `http://SERVER_LAN_IP:9876` using the server's numeric
address, not the wildcard bind address. `toolframe open` and management commands
use a connectable local address when Core binds a wildcard.
`.toolframe/endpoint.json` records the effective listener, including a temporary
`serve --host` override. Provider worker ports remain private loopback listeners
behind Core.

Host/Origin checks reject arbitrary DNS names and cross-origin browser requests.
Use the numeric IP for LAN access, or configure a canonical HTTPS origin as
described in [OIDC authentication](oidc-authentication.md). Dashboard passwords,
MCP bearer keys and explicitly published HTTP APIs have separate access rules;
llms documents remain public. See [authentication](authentication.md) and
[MCP authentication](mcp-authentication.md).

## Read MCP resources and render prompts

Use the [MCP client setup](mcp-authentication.md#inspect-and-call-tools-from-the-cli)
for the running application. These commands use its `/mcp` endpoint. For
protected access, supply an existing key through `TOOLFRAME_MCP_KEY`. The CLI
does not create keys or use the management token. Each command accepts
`--timeout SECONDS` (default 30).

```sh
toolframe --home ./my-app mcp resource list --json
toolframe --home ./my-app mcp resource templates --json
toolframe --home ./my-app mcp prompt list --json
```

The lists collect every page visible to this identity into `resources`,
`resourceTemplates` and `prompts`, respectively. A supported list with no
visible entries returns an empty array. A missing capability or method,
including an unsupported template listing, returns `mcp_unsupported` (exit 4).

Use a concrete URI and the exact prompt name from your provider. For example,
if it publishes a reading list and a discussion prompt, run

```sh
toolframe --home ./my-app mcp resource read reading://list/summary --json
printf '%s\n' '{"topic":"space"}' | toolframe --home ./my-app mcp prompt get discuss --stdin --json
```

Expand any `uriTemplate` before calling `read`. The CLI sends that URI directly,
even if it does not appear in `resources`. Each entry in `contents` retains its
`uri`, optional `mimeType` and `text` or base64 `blob`.

`prompt get` checks the visible prompt's arguments before rendering. Send one
JSON object with string values, or `{}` for no arguments. Missing required
arguments, unknown names inside the object and non-string values return
`invalid_input` (exit 2). A successful response includes `messages` and an
optional `description`. The CLI omits `_meta` and redacts recognized credentials.
It sends each read or render request at most once. With `--json`, inspect
`error.code` on stdout for rejected credentials, unavailable items or other
runtime failures (exit 4).

## Management API and operation history

Management requires direct local control, a bearer token/sign-in cookie or an
access password with the required system scopes. The management token is stored
in `.toolframe/management.token` with owner-only permissions.

| Interface | Contract |
| --- | --- |
| `/_toolframe/v1/status` | Core health, application readiness, candidates, observed generations and dependency/impact graph |
| `/_toolframe/v1/readiness` | HTTP 200 when required capabilities are ready; otherwise 503. Reports `ready` and optional `degraded` independently. |
| `/_toolframe/v1/operations` | GET history; POST `{ "action": "reload", "params": { "id": "plugin-id" } }` returns HTTP 202. |
| `/_toolframe/v1/operations/{id}` | Durable operation status; POST to `/_toolframe/v1/operations/{id}/cancel` requests cancellation at a safe boundary. |
| `/_toolframe/v1/composition` | TOML text and its revision |
| `/_toolframe/v1/services/{owner}/{service}/{method}` | Authenticated JSON business-service calls |
| `/healthz` | Public Core liveness, independent of application readiness |

Operation history uses permanent, increasing `sequence` numbers, newest first.
The Dashboard displays each number with its creation time in the browser's time
zone. It defaults to 10 rows per page, with 25 and 50 also available. Plugin,
action and result filters query the entire journal, including removed plugins.
Previews use labels such as `plan reload`. The Dashboard can reload its own
provider and reconnect while Core completes the operation.

`GET /_toolframe/v1/operations?page=1&page_size=10` returns `items`, `page`,
`pages`, `page_size`, `total`, `through`, `newer_count` and filter choices.
Optional `target`, `kind` and `status` filters combine with AND; empty `target=`
selects application-level operations. Page size is bounded to 1–100.

Send the returned `through` on subsequent pages to exclude newer arrivals until
an explicit refresh. Statuses remain current, so a changing status can alter the
filtered count. Out-of-range pages clamp to the last page. Requests without
query parameters return the legacy list of the latest 50 operations.

History reads require `system.plugins.read` and redact secrets. The Dashboard
uses the same query through `context.manage("operations", params)`. Reading or
filtering history never creates a journal operation.

## Automation and exit codes

Mutations support `Idempotency-Key`. Identical retries return the original
operation, even if it changed the composition revision. A different request with
the same key returns a conflict.

Client disconnect does not cancel host work. CLI `--no-wait` returns the operation
ID immediately; use `operation status ID` or `operation cancel ID` later.

Use `--json` for structured output and `status --check` when readiness should
affect the exit code:

| Code | Meaning |
| --- | --- |
| 0 | Success or accepted work |
| 2 | Input or configuration error |
| 3 | Validation or readiness failure |
| 4 | Runtime or recovery failure |
| 5 | Stale plan or conflict |
| 130 | Cancellation |

### Identify a worker timeout

From the application directory, run `toolframe operation status ID --json`
or read `GET /_toolframe/v1/operations/{id}`. For a timeout,
`error.details.plugin_id` identifies the worker, which can differ from the
operation target. `error.details.timeout_seconds` gives the RPC limit.
The CLI returns 4 for a failed runtime operation, including one that recovered.

| Code | `details.phase` | Where to look |
| --- | --- | --- |
| `activation_timeout` | `activation` | The activation RPC includes startup and the first health check. Only provider preflight sets `details.preflight` to `true`. |
| `health_timeout` | `admission` | The worker missed a health check before the group could accept calls. A reply reporting `not_ready` still gives `health_failed`. |
| `health_timeout` | `periodic` | In `toolframe status --json`, read `plugins[].runtime.health` for the failed worker. Its `error` is a message alongside `code` and `details`. |

For activation and health checks, Core reserves both timeout codes for
deadlines it observes. If a worker raises either code, Core reports
`activation_failed` for `runtime.activate` or `health_failed` for
`runtime.health` with the actual worker ID and a fixed message. Core drops
the conflicting `code` and `details` from worker health reports while
preserving readiness and other health data.

A replacement keeps its overall outcome, such as `failed_recovered` or
`recovery_failed`. Check `error.details.cause` for a candidate timeout and
`error.details.recovery_cause` for a timeout while restarting the old snapshot.
Each cause has its own `code`, `message` and `details`. For
`optional_provider_failed`, read the affected provider's `runtime.health` in
status for activation timeout details.

If activation or admission times out and worker cleanup also fails, the
operation reports `cleanup_failed`. The timeout remains in `cause` or
`recovery_cause`.
Core keeps affected calls blocked and retains the worker in status. Inspect
the worker before using `toolframe plugin stop ID --force` to terminate it
and its affected dependents. After a successful stop, fix the local source
or select a corrected package version. For a local source, run
`toolframe plugin reload ID` to load the fixed code. Then run `toolframe apply`
to resume enabled dependents. Running `apply` alone reuses the installed
candidate when the source still matches the composition.

### Follow a diagnostic

Run `toolframe status --explain` for readable guidance or use `--json`.
The CLI adds optional `location` and `actions` fields to relevant
`configuration_error`, `diagnoses[]` and operation errors. Existing
`code`, `message`, `details`, `summary`, `evidence` and `next_step` fields
retain their roles. Location may include an app-relative file, key, environment
variable or plugin ID. Correct invalid input at its source.

Each action has `purpose`, `argv`, `required_scopes` and `changes_state`.
Pass the array directly to a process runner. The home path is one argument,
including any spaces. Review the target and permissions before execution.
Printing a diagnosis never executes a suggestion.

| Action | Permission | Effect |
| --- | --- | --- |
| `status` | `system.plugins.read` | Reads configuration and dependency status |
| `operation status ID` | `system.plugins.read` | Reads a recorded result and returns its exit code, including failures |
| `plan` | `system.plugins.manage` | Prepares candidates and records a lifecycle plan |
| `migrate plan ID` | `system.migrations.manage` | Records migration information for the plugin |

For missing services, inspect the exact binding, version and provider state.
For `stale_plan`, review a fresh preview. For `migration_required`, inspect
the failed operation and review a migration plan before deciding whether to
apply it. For `forward_repair_required`, the schema may already have changed.
Inspect the recorded provider and store before attempting recovery.
