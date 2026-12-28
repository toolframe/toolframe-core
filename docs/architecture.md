# Architecture

Toolframe runs independently packaged Python plugins behind a persistent control
host. A plugin update replaces captured workers and their owned resources while
the host keeps management and diagnostics available. Plugins execute trusted
Python code; process separation provides lifecycle and dependency isolation.

## Ownership and dependency direction

| Component | Owns |
| --- | --- |
| Rust launcher | Runtime preparation, embedded wheels, architecture selection and invocation of the Python CLI. |
| Core | Composition, package capture, worker supervision, dependency graph, gateway, Core journal and durable management operations. |
| fastapi-cordis | In-process dependency lifecycle, service leases, blocking and cleanup, connected to workers by Core's adapter. |
| SDK | Public plugin definitions, worker protocol, service proxies, resource declarations, page bridge and scoped storage clients. |
| Storage provider | Plugin-owned stores, SQL transactions, migration history and mutation receipts. |
| Object-store provider | Owner-scoped binary objects, bounded transfers and atomic publication. |
| Dashboard provider | Shared Streamlit environment, navigation, page sessions and management presentation. |
| MCP provider | Streamable HTTP sessions and the selected MCP presentations. |
| llms.txt provider | Composed index and explicitly declared package documents. |
| Auth / Dashboard Auth | Credential and session ownership / login and password-management presentation. |
| Business plugin | Domain operations, schema assets and optional page, tool and document contributions. |

Core depends on SDK and Cordis. Plugins depend on the public SDK and their own
implementation libraries. Core and SDK do not import presentation providers;
plugins collaborate through service contracts rather than private imports or
shared database connections. Entry Register follows the same contracts as an
independently authored plugin.

The [test adapter protocol](plugin-testing.md#adapter-protocol-v1) is a separate
process boundary. Only `toolframe test` prepares an adapter environment. Core
depends on the versioned JSON contract and launches the selected package's
console script without importing its implementation.

Core preserves documented plugin, worker and authoring contracts across subsequent
0.x releases from the Core 0.8 baseline. The stopped-maintenance interfaces used by
Backup retain their Core 0.7 contract. Package versions are independent: a Core
minor update does not itself require a plugin release. SDK compatibility and
minimum-version verification follow the
[SDK compatibility policy](https://github.com/toolframe/toolframe-sdk/blob/main/docs/compatibility.md).
Core still selects an exact SDK for its own runtime and records exact plugin
environment locks. New features must keep older contracts usable or provide an
explicit migration; unsupported schemas, protocols and authorization remain
errors. This promise does not cover private Core implementation details.

Offline operator tools are separate from plugin runtime dependencies. In OIDC
Auth, only `toolframe_oidc_auth/maintenance.py` may use `sqlite3` and import the
public `stopped_application` function from `toolframe_core.maintenance`; Core is
an optional dependency confined to the `operator` extra. Runtime modules,
including package initializers, must not import that operator module. This narrow
exception does not permit other Core symbols, private journal access, or imports
of another plugin's implementation. Operators use the
[stopped-application maintenance contract](offline-maintenance.md); ordinary
plugin code continues to access stores through SDK service contracts.

An empty application needs no presentation or business-storage provider. Core owns
its database directly, so a failed optional provider does not remove management.
Required service dependencies block consumers when unavailable; optional
presentation dependencies affect the corresponding entrance.

The reasons and tradeoffs are recorded in [ADR 0016](adr/0016-plugin-compatibility.md).

## Composition, packages and identity

`toolframe.toml` is the desired-state authority: sources, enabled intent,
configuration and bindings. `toolframe.lock` records exact resolved artifacts and
environments. The Core journal stores candidates, observed generations, validation
results and operations. It does not override the composition file.

Named application recipes resolve stable index ranges before first serve. Each
backend retains its own dependency solve with Core's exact SDK; only existing
Dashboard/Web cohorts share their required extras. The chosen plugin sources
become exact, and the original update ranges remain in source provenance in the
same candidate journal and format-1 lock. Ordinary lifecycle operations retain
index selections; explicit update is the selection boundary. See
[application recipes](application-templates.md) for the operator contract.

A distribution exports one `toolframe.plugins` entry point and one stable plugin
ID. Distribution name, import namespace and plugin ID are distinct. A local
directory, Git revision, wheel or package-index request is captured into an
immutable candidate. Git refs resolve to full commits. Source capture excludes
runtime data and rejects changing inputs or escaping paths. Workers execute built
wheels, not live editable source trees.

Package version, source digest, wheel digest, environment identity, configuration
revision and active generation describe different things. A same-version source
edit can produce a new candidate. Validation applies to those exact inputs, not
to later edits sharing the same version label.

`plugin add` installs and validates but leaves activation disabled unless
`--enable` is specified. `update` resolves and stages a candidate; `reload`
selects it through the lifecycle contract. Manual composition edits require
explicit reconciliation. Revision checks prevent management from overwriting a
concurrent edit. Invalid composition remains visible through diagnostics.

## Workers, reload and recovery

Optional tracing belongs to Core and the SDK transport boundaries. Request
context crosses HTTP and JSON-RPC as metadata, independently of the admitted
business principal. Dependency environments distinguish tracing profiles;
export queues belong to individual processes. See [tracing](tracing.md) for the
runtime contract and [ADR 0012](adr/0012-optional-runtime-tracing.md) for the choice.
The SDK supplies standard context loggers to plugins and pages. Process identity
is owned by the runtime; service and task labels are scoped to their async call.
Local handlers work independently of telemetry, while OTLP logs require an
explicit exporter choice. See [ADR 0013](adr/0013-context-logging.md).

Backend workers have separately resolved environments. Page contributors share
one aggregate Dashboard environment, which must resolve before switching. A page
package or shared UI dependency change can replace that entire Dashboard process
and reset transient session state.

A reviewed plan binds the candidate, composition revision, generations, dependency
graph, catalog and schema observations. Changed inputs invalidate the plan. One
management writer and the application-home host lock prevent competing cutovers.
The affected set includes required dependents and presentation cohorts; unrelated
workers remain available.

The lifecycle proceeds through preparation, quiescence, draining, disposal,
activation, readiness and publication. Admitted roots retain their generation
bindings through nested service calls and transactions. Quiescence closes new
admission without abandoning admitted work. Explicit background attempt budgets
are validated against the [operator task policy](runtime.md#background-task-policy);
the SDK bounds each attempt using Core's admitted deadline and settles root cleanup.
A session is not an unlimited lease;
provider replacement can close HTTP streams, WebSockets and MCP sessions.

Preparation failures preserve the active generation. Ordinary drain timeout
resumes intact workers and fails the operation. Cleanup must establish actual
worker exit before another exclusive owner starts. If setup and disposal both
fail, Core retains the worker and keeps affected calls blocked across reload
and apply attempts. Removing a registration alone cannot prove worker exit.
`plugin stop --force` is an explicit repair action, separate from ordinary
reload or disable.

After proven cleanup, a failed activation with unchanged schema may attempt the
compatible old snapshots once. Successful recovery is still a failed operation
(`failed_recovered`), with fresh generations. Committed or uncertain migrations
require forward repair; old code or backups are never restored automatically over
newer data. Client disconnection does not cancel a durable operation. Explicit
cancellation is processed at a safe lifecycle boundary.

On host restart, persisted process states are historical observations. Core
reconciles worker ownership, interrupted operations and actual schema state before
starting owners. Watch uses the same capture/validation/reload path and cannot
implicitly enable disabled plugins, migrate existing data, force termination or
restart Core. Core, interpreter and incompatible protocol changes require restart.

## Data ownership

Each application has a Core journal (SQLite by default, optionally a dedicated
PostgreSQL database); each persistent business owner has a retained provider-managed
store. SQLite uses `data/plugins/<plugin-id>/data.sqlite`; PostgreSQL uses a schema
in an application-specific database. Identity follows the stable owner, not its
package version or worker generation. Disable and uninstall retain data. Other
plugins access it through the owner's public service.

Storage providers can coexist. Service defaults and per-consumer bindings resolve
each owner's SQL provider; multiple distinct SQL targets within one plugin are
invalid. Core retains store-to-provider assignments across disable, removal and
restart. A changed assignment requires explicit data migration, which is not
supported by configuration reconciliation. Admitted roots snapshot bindings and
cleanup settles every leased storage provider before releasing their leases.
See [SQL storage configuration](sql-storage.md) and
[ADR 0010](adr/0010-multiple-sql-providers.md).

Scoped SQL clients provide parameterized operations and provider-owned
transactions. Transaction identity is bound to owner, generation and admitted
call. Lost workers or failed transactions roll back uncommitted work. Mutation
receipts help distinguish a committed write from a lost acknowledgement; unknown
outcomes must not be replayed blindly. Cross-store atomic transactions and general
translation of arbitrary SQLite SQL into PostgreSQL is outside this contract.

A new empty store can initialize its declared schema. Existing data needs an
explicit migration plan bound to the candidate and immutable SQL checksums, a
consistent backup, and reviewed application. Schema/history updates commit in the
owning store. Core's operation journal and the business database are separate
transactions, so recovery checks the authoritative schema and receipts.
Migration plans also identify the provider and generation. Forward-repair records
retain the owning provider; unrelated replacements cannot clear those records.

Object storage is independent of SQL storage and uses the internal
`toolframe.object_store` service. Core allocates `data/objects/<provider-id>/` to
its selected `object-store` provider and supplies the caller's application, owner,
generation and principal through the existing service admission contract.
Business services enforce their own read/write scopes. Upload sessions may span
roots but remain bound to that owner generation and actor; completed objects are
retained. SQL and object writes do not share a transaction. See
[object storage](object-storage.md) for supported providers and installation.

## Resource publication and gateway

Plugins declare owned pages, Web apps, tools and documents. Providers prepare a complete
catalog, then acknowledge the selected epoch before Core makes their entrance
available. A failed acknowledgement remains a visible unavailable entrance;
publication is not presented as a distributed atomic transaction.
Each publication consumes health changes already included in its snapshot, so a
completed reload does not trigger another cutover for the same failure. Health
changes observed while that snapshot is being published schedule another update.

Native Streamlit pages call business services through the SDK page bridge. MCP
tools declare schemas and target business methods. A provider advertising
`mcp_contract: 1` in its health report can also serve declared resources,
prompts and linked Apps. Core checks this capability before sending extended
descriptors to a worker or draining the current workers. A provider that
advertises `mcp_list_changed: true` can accept a new catalog in its current
worker. Other providers restart when a descriptor or packaged asset changes.
Replacing the provider itself or a required dependency ends its sessions.
The provider receives only MCP descriptors. Core supplies packaged bytes
and renders static prompts through authorized callbacks. Missing optional
targets are withdrawn along with their paired UI. The business worker and
all nested calls for a dynamic resource or prompt run under a read-only root.

For a live provider, Core confirms `provider.published` only after a
successful catalog commit, durable selection and admission of the cohort.
Health withdrawals also publish the current selection. Staging, failed
activation and recovery produce no change signal. Notification delivery runs
outside the commit and never controls recovery. The provider rechecks the
live GET credential for each publication and compares only the descriptors
visible to that caller. A changed resource template invalidates the resource
list along with the template list.

URI templates require the provider's `mcp_resource_templates: true` health
flag. Core checks for overlaps across the full configured catalog before
filtering by availability or identity. It accepts only a concrete URI for a
template callback, verifies the live method and resource grants, then binds
that URI against the selected declaration. Only the decoded variables reach
the read-only method. A resource identifier never selects a file or network
destination.

The llms provider serves explicitly declared package documents. It does not scan
repositories for arbitrary Markdown. Withdrawal removes the owning plugin's
entries. Core reserves management and health routes and owns HTTP/WebSocket
admission; providers own their application lifespans.

Web factories, route handlers and the owner's `web` extra share a dedicated Web
cohort; their business service workers and the Dashboard UI cohort remain
independent. Source capture precedes browser asset preparation and wheel building.
Runtime publication uses only the sealed wheel. Core validates the prepared
catalog and owns request identity, route admission, revision/CSRF checks and
mount selection; the provider owns HTTP adaptation, templates and asset bytes.

Schema 2 explicitly assigns `web.<owner>.<resource>` and `provider.dashboard`
mounts and a landing target. Schema 1 keeps Dashboard at root. Core and protocol
namespaces stay fixed, including OAuth issuer and MCP resource URLs. Unavailable
mounts stay selected and return 503. See [Web operations](web.md) and
[the Web ownership decision](adr/0014-web-presentation.md).

## Management and access

CLI, API and Dashboard share durable plans, operation IDs and outcomes. Status
separates installed candidate, active generation, validation, health and operation
failure. Optional degradation is distinct from required-capability readiness;
`/healthz` reports host liveness. Historical successful validation does not certify
current business health.

Periodic health checks skip workers gated during activation. Once all workers
acknowledge resume, Core sends a read-only health probe to each worker whose
observation could expire before the next scheduled check. A worker that first
becomes due while Core persists the group state also receives a probe. Each
worker gets at most one admission probe. Before opening access, Core checks
the entire group at the same instant. Each observation must have a full health
interval left, or be fresh at that instant if the interval equals or exceeds
the health TTL. A failed probe or insufficient time keeps the group closed.
Service calls still require fresh health for every dependency.

Core applies `runtime.activation_timeout` to each live worker activation and
read-only health RPC. Provider preflight uses the default worker RPC limit.
Only a timeout from the RPC itself produces a
[worker timeout diagnostic](operations.md#identify-a-worker-timeout).
Probe cleanup retains leases until acknowledged. A periodic failure closes
admission for the worker and the plugins that require it.

The gateway enforces access and carries trusted caller context. Credential
ownership remains in Auth and UI ownership in Dashboard Auth. Current configuration,
public entrances, protected access and recovery rules are defined in
[authentication](authentication.md); their tradeoffs are recorded in the
[access ADRs](adr/0001-explicit-dashboard-access-mode.md).

See the [glossary](glossary.md) for terminology, [dependency diagnostics](dependency-graph.md)
for operator views and [testing guide](testing.md) for verification requirements.

## Shared federated authentication

The optional OIDC Auth provider sits above local Auth and supplies Authlib-based
upstream identity and downstream OAuth endpoints. Core owns HTTP routing and
canonical origin checks; MCP Auth consumes its optional token-verification
service. Business implementations remain scope-based.
[OIDC authentication](oidc-authentication.md) describes configuration and routes;
[ADR 0008](adr/0008-shared-oidc-authentication.md) records ownership and tradeoffs.

## External plugin storage

Core 0.7 and SDK 0.4 allow a storage provider to select explicit PostgreSQL
migration SQL. Core asks the selected provider whether a plugin store is already
initialized before generating private keys. If an initialized store's retained
key is missing, activation requires restoring the key. This works for remote
stores without relying on a local `data.sqlite` file.

Core defaults to `data/core.sqlite`; Core 0.7 can select a dedicated PostgreSQL
journal at bootstrap. Private keys and package artifacts remain in the application
home. Plugin-storage credentials can be injected as environment variables inherited
by trusted plugin workers; Core journal credentials are removed from those worker
environments. Selecting an external storage provider does not provide multiple-Core
coordination or stateless hosts.

A plugin can declare `runtime_validation="separate_application"` when an isolated
local directory cannot isolate its external state. Core rejects optional scratch
runtime validation for that composition before starting workers; ordinary
preflight remains available. Scratch applications also receive a distinct
application ID. PostgreSQL runtime tests require a separately provisioned database
and application environment.

Core journal backend selection, ownership recovery and backup requirements are
described in [PostgreSQL Core state](postgresql-state.md) and its
[architecture decision](adr/0009-replaceable-core-journal.md).
