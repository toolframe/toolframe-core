# Changelog

For installation and platform support, see the [README](README.md).

## v0.10.4 — 2026-12-29

### Added

- The launcher accepts stable [uv 0.14.x releases](docs/runtime.md#selecting-uv)
  on `PATH`, through `--uv-path` or via `TOOLFRAME_UV`.

### Changed

- Standard and Distroless images use Astral's prebuilt uv 0.13.17. Container
  scans report [CVE-2023-49092](https://rustsec.org/advisories/RUSTSEC-2023-0071.html)
  under a [temporary publication exception](docs/container.md#security-checks-and-updates).

### Fixed

- `toolframe cache clean` can now clean application and shared uv caches
  that contain uv 0.14's `files-v0` directory.

### Upgrade notes

- Upgrade the launcher and Core together to 0.10.4. The launcher accepts
  installed stable uv versions `>=0.12.1,<0.15`.

[Full changelog](https://github.com/toolframe/toolframe-core/compare/v0.10.3...v0.10.4)

## v0.10.3 — 2026-12-28

### Fixed

- When a health probe times out, agents can now identify the affected plugin
  and probe phase from the operation error, which previously reported only
  `operation_failed`.
- After a failed activation, Core blocks another instance of the same plugin
  from starting until it can confirm worker cleanup.

### Upgrade notes

- Upgrade the launcher and Core together to 0.10.3.

[Full changelog](https://github.com/toolframe/toolframe-core/compare/v0.10.2...v0.10.3)

## v0.10.2 — 2026-12-27

### Fixed

- Fixed an issue where stale dependency health data could cause the first
  service call after a slow startup to return HTTP 503.

### Upgrade notes

- Upgrade the launcher and Core together to 0.10.2.

[Full changelog](https://github.com/toolframe/toolframe-core/compare/v0.10.1...v0.10.2)

## v0.10.1 — 2026-12-27

### Fixed

- Core and newly installed plugin workers use SDK 0.4.5, so
  `typing.get_type_hints(bind_tool)` resolves `DeclaredService` without a
  custom namespace.

### Upgrade notes

- Upgrade the launcher and Core together to 0.10.1. The tracing extra also
  requires SDK 0.4.5.
- Existing workers can keep their locked SDK across restarts. To use the fix
  in a compatible plugin, update the plugin and reload it.

[Full changelog](https://github.com/toolframe/toolframe-core/compare/v0.10.0...v0.10.1)
· [Updating existing plugins](https://github.com/toolframe/toolframe-core/blob/v0.10.1/docs/application-templates.md#existing-applications-and-explicit-updates)

## v0.10.0 — 2026-12-26

### Added

- Inspect service contracts with `toolframe context` and follow suggested
  commands from `toolframe status --explain`.
- Use `toolframe mcp` to call tools, read resources and render prompts
  visible to the caller on a running application.
- Select local plugins with `serve --watch` or `--watch-all` and record
  rebuild results with `--watch-events`.
- Run `toolframe test` to check a plugin in a disposable app with Testkit
  0.3.0 or a custom adapter.
- Set `TOOLFRAME_ACCESS_MODE` to override business access for one run
  without changing saved settings or MCP access.

### Upgrade notes

- Upgrade the launcher and Core together to 0.10.0, which requires SDK 0.4.4
  with or without tracing.
- Existing apps keep their MCP provider until you explicitly switch to one
  that supports resources, prompts and MCP Apps, such as `toolframe-mcp`.

[MCP client guide](https://github.com/toolframe/toolframe-core/blob/v0.10.0/docs/mcp-authentication.md#inspect-and-call-tools-from-the-cli)
· [Full changelog](https://github.com/toolframe/toolframe-core/compare/v0.9.1...v0.10.0)

## v0.9.1 — 2026-12-15

### Added

- Run `toolframe cache clean` to preview the application's uv and Web build
  caches, including paths, estimated sizes and reasons for skipping entries.
- Select `uv` or `web` to narrow the preview, or use `--shared-uv` separately
  to inspect the cache shared by other projects and `uvx`.
- Add `--apply` to clear the selected caches or `--json` to get a report
  for scripts.

### Upgrade notes

- Upgrade the launcher and Core together to 0.9.1.
- Stop Core and let builds finish before clearing application caches.
  Future installs or builds may need network access.

[Cache cleanup guide](https://github.com/toolframe/toolframe-core/blob/v0.9.1/docs/operations.md#clear-download-and-web-build-caches)
· [Full changelog](https://github.com/toolframe/toolframe-core/compare/v0.9.0...v0.9.1)

## v0.9.0 — 2026-12-11

### Added

- Override a plugin's opted-in public settings with `TOOLFRAME_PLUGIN__<ID>__<KEY>`.
  Core validates the effective settings before activation and leaves `toolframe.toml` intact.

### Changed

- Each release includes `dependency-selection.json` with the exact PyPI wheel
  and source distribution hashes used to validate Core and its plugins.

### Security

- Core passes scoped AWS identity variables only to the matching active worker
  and rejects private AWS fields in plugin configuration and management requests before journaling.

### Upgrade notes

- Upgrade the launcher and Core together to 0.9.0. Core requires SDK 0.4.3 and
  selects it for new worker environments. Restart Core after changing its launch environment.
- When upgrading the S3 or PostgreSQL provider to 0.3.0, migrate its retired
  environment variables before restarting Core. S3 stops activation if the
  explicitly selected AWS identity fails its bucket check. See the
  [S3 migration guide](https://github.com/toolframe/toolframe-object-store-s3/blob/v0.3.0/docs/setup.md)
  and [PostgreSQL settings](https://github.com/toolframe/toolframe-sql-postgres/blob/v0.3.0/docs/operations.md).

[Plugin environment settings](https://github.com/toolframe/toolframe-core/blob/v0.9.0/docs/operations.md#plugin-environment-settings)
· [Full changelog](https://github.com/toolframe/toolframe-core/compare/v0.8.6...v0.9.0)

## v0.8.6 — 2026-12-09

### Added

- Configure stderr and rotating file logs independently, with text or JSON Lines
  output and optional DEBUG records from plugin workers. See [service logging](docs/logging.md).

### Changed

- Foreground startup shows the local URL and enabled plugins. A single Ctrl+C
  drains workers and exits with status 0 after a clean shutdown.

### Fixed

- Existing applications can restart and reload plugins that require an older
  SDK patch while keeping their selected wheels and data.

### Security

- The Distroless image includes Debian's glibc security update on both Linux
  architectures.

### Upgrade notes

- Upgrade the launcher and Core to 0.8.6 together. Core requires SDK 0.4.2.
  Existing worker environments need SDK 0.4.2 to forward local DEBUG records.
- If your app pins Dashboard Auth 0.2.1, Streamlit Dashboard 0.5.1 or Web 0.1.0,
  update those pins to 0.2.2, 0.5.2 and 0.1.1 respectively before rebuilding
  worker environments with SDK 0.4.2.

[Full changelog](https://github.com/toolframe/toolframe-core/compare/v0.8.5...v0.8.6)

## v0.8.5 — 2026-12-06

### Changed

- The launcher reuses a stable uv on `PATH` in the range `>=0.12.1,<0.14`,
  including when you start Toolframe with `uvx`.

### Security

- The standard and Distroless images ship uv 0.13.13 built with rsa 0.10.0
  and include Debian's OpenSSL security updates.

### Upgrade notes

- On a fresh installation, uv 0.12.1 needs a local CPython 3.14.7 or a custom
  download catalog that supplies it. uv 0.12.2 includes it in the built-in
  catalog. See [runtime setup](docs/runtime.md#python-and-offline-startup).

[Full changelog](https://github.com/toolframe/toolframe-core/compare/v0.8.4...v0.8.5)

## v0.8.4 — 2026-11-11

### Added

- Plugin status explains disabled, blocked and degraded plugins and includes
  repair commands in CLI and JSON output.

### Security

- Require uv >=0.13.7,<0.14 with patched Rustls in the launcher and containers.
- Refresh Debian and Distroless base images and rebuild OS packages to include
  the available apt and zlib security fixes.

### Upgrade notes

- Update the launcher and Core together; a custom `TOOLFRAME_UV` executable must
  satisfy the [uv compatibility range](docs/runtime.md).
- Back up the application, then recreate its container with the existing data
  volume as described in the [upgrade guide](docs/container.md#data-permissions-and-upgrades).

[Full changelog](https://github.com/toolframe/toolframe-core/compare/v0.8.3...v0.8.4)

## v0.8.3 — 2026-10-26

### Changed

- Startup now shows the selected application home, configuration, identity and
  Core version, with a command to check application readiness.
- The bundled authoring guide separates setup from official CLI restart and
  retained-data checks, honoring explicit user paths before new-app defaults.

### Fixed

- Reject uninitialized application directories before creating runtime state or
  installing a skill, while preserving recovery for existing Core journals.

### Upgrade notes

- Start existing apps from their application directory or use
  `toolframe --home PATH serve`; initialize a new home with `toolframe init`.

[Full changelog](https://github.com/toolframe/toolframe-core/compare/v0.8.2...v0.8.3)
[Application home guide](https://github.com/toolframe/toolframe-core/blob/v0.8.3/docs/operations.md#application-home-and-restart)

## 0.8.2

- Resolve named application recipes to the latest compatible stable, non-yanked
  plugin releases within their declared minimum and upper bounds. Backtrack over
  incompatible metadata while preserving Core's SDK and backend isolation.
- Freeze exact sources, artifact hashes and environment locks before first
  serve, retaining recipe ranges in the existing candidate provenance for
  explicit updates. Dashboard and Web extras use their existing shared cohorts.
- Retain selected index versions through serve, restart, validate and reload;
  only explicit update selects again. Restore missing environments from their
  saved locks and reject missing or modified captured artifacts.
- Use the Entry Register 0.4.2 recipe and remove the per-plugin
  `toolframe-fastmcp` patch override. Preserve explicit pins and custom sources,
  support verified offline resources, and leave failed initialization retryable.

## 0.8.1

- Redact schema-declared secrets from the composition snapshot being exported,
  including manually rotated values before refresh.
- Set Secure authentication cookies using the parsed HTTPS scheme, including
  uppercase and mixed-case HTTPS origins.
- Prevent Dashboard and management pages from being framed while retaining
  upstream Content Security Policy directives.
- Reject new and waiting managed task admission during shutdown so worker
  disposal can settle SDK ownership handshakes promptly.
- Accept valid Linux kernel process groups with ID zero during stopped-state
  inspection while preserving ownership scans and malformed-inventory refusals.
- Select FastMCP 0.3.1 when initializing the named Entry Register recipe;
  existing applications and explicit local recipes keep their source selections.
- Preserve documented public plugin and authoring contracts across Core 0.x,
  and require retained-plugin wheel verification in release bundles.

## 0.7.0

- Rename the SQL providers to `toolframe-sql-sqlite` and `toolframe-sql-postgres`,
  with plugin IDs `sql-sqlite` and `sql-postgres`.
- Adopt SDK 0.4's `RuntimeContext.sql()`, `SqlClient`, and `toolframe.sql` service
  contract throughout Core, templates, and plugin documentation. Install the
  matching SDK 0.4-compatible plugin releases together.

## 0.6.4

- Refresh the container runtime packages to include Debian
  `libexpat1 2.9.0-1~deb13u1`, fixing six Expat security advisories in
  the standard image. Both image variants retain the existing vulnerability
  publication policy.

## 0.6.3

- Apply container security updates, remove unused pip bootstrap dependencies and
  privileged executable bits, and gate publication on vulnerability scans with
  daily image checks and weekly dependency update proposals.

## 0.6.2

- Add Debian and Distroless container images with prepared Core runtimes, Tini,
  persistent application volumes and verified multi-platform GHCR publication.
- Run multiple SQL storage providers using service defaults and per-plugin bindings.
- Retain store provider ownership across removal and restart; reject silent rebinding.
- Bind migration plans and forward repair to their provider, and preserve admitted
  bindings and cleanup across storage cohorts.

## 0.5.2

- Exclude development evaluation fixtures from installed plugin skills and bundles.
- Preserve customized skills while upgrading unchanged installed copies.

## 0.5.1

- Align the Dashboard operation-history refresh and pagination controls.

## 0.5.0

- Add permanent operation sequence numbers and paginated, filtered history.
- Upgrade existing journal rows while retaining their operation UUIDs.

## 0.4.1

- Reuse compatible retained plugin artifacts after executable upgrades.
- Guide disabled plugins through enable operations and show Dashboard loading state.

## 0.4.0

- Add dependency, binding and presentation diagnostics with operation impact views.

## 0.3.1

- Simplify password creation, relative expiry and local timestamp presentation.

## 0.3.0

- Add independent Auth and Dashboard Auth plugins and explicit SDK authorization.
- Separate configured Dashboard access policy from effective fallback behavior.

## 0.2.0

- Add configurable localhost/LAN listeners and standard executable bundles.
- Report launcher versions without runtime preparation.
