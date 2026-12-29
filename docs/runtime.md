# Runtime preparation and uv selection

The Toolframe executable prepares Python and package environments automatically.
It reuses an installed **stable uv version `>=0.12.1,<0.15`** when available.
This runtime range is separate from the exact build-tool versions used by CI.

At startup, `toolframe serve` runs `ps -axo pid=,pgid=,command=` to identify
workers left by a previous run. On minimal Linux systems, install a compatible
`ps` on `PATH` before starting the app (the `procps` package on Debian).

## Selecting uv

The launcher selects an executable in this order:

1. `--uv-path PATH`, or `TOOLFRAME_UV` when the flag is absent.
2. The first compatible executable named `uv` on `PATH`.
3. The verified private copy under `$TOOLFRAME_RUNTIME_ROOT/uv/`, defaulting to
   `$HOME/.cache/toolframe/uv/`.
4. A download of the target-specific release in `uv-release-manifest.txt`.

For example:

```sh
# Usually no configuration is needed: a compatible uv on PATH is reused.
./toolframe --home ./my-app init

# Select a particular installation, including an executable with another name.
./toolframe --uv-path /path/to/uv --home ./my-app serve
TOOLFRAME_UV=/path/to/uv ./toolframe --home ./my-app serve
```

An incompatible or missing explicit selection is an error; Toolframe does not
silently replace it. Automatic PATH discovery skips missing, broken, unstable
and out-of-range executables. Installed versions outside the supported range are
left untouched. Toolframe does not upgrade or overwrite the user's uv.

External executables are checked by running `--version` and validating the
supported version range. They do not need Astral's exact executable checksum or
target text, so compatible builds from other installers can be reused. Private
managed copies retain exact version, target and SHA-256 checks; downloaded
archives and extracted executables are verified before installation.

The selected absolute path is passed to Python core through `TOOLFRAME_UV`, so
bootstrap and subsequent plugin builds, resolution and installation use the same
executable. The Python development entry point also honors this variable and
otherwise uses PATH; the built launcher owns version-range validation.

## Python and offline startup

Toolframe continues to request the exact Python 3.14.7 architecture. Reusing uv
does not relax the Python requirement or change an existing package lock.

uv 0.12.1 introduced the per-package pre-release policy used to select stable
plugin versions. For a new Core environment, uv 0.12.1 needs an installed
CPython 3.14.7 or a custom download catalog that provides it. uv 0.12.2 was
the first version to include that interpreter in its built-in catalog. If
uv 0.12.1 on `PATH` cannot find the interpreter, the launcher tries the next
candidate. An explicit selection reports which interpreter to install.
An existing Core environment can reuse uv 0.12.1 immediately.

External uv installations use the TLS libraries supplied by their distributor.
The managed download pins uv 0.13.7 with the Rustls 0.23.46 fixes. Container
images pin [Astral's prebuilt uv](container.md#security-checks-and-updates) separately.
Toolframe validates new uv minor series before expanding its range because
[uv permits breaking changes in minor releases](https://docs.astral.sh/uv/reference/policies/versioning/).

`--offline` still searches the configured path and PATH before the private copy.
It prevents a missing managed uv download and requires Python and package assets
to be available locally. A compatible installed uv alone does not make a fresh
machine ready for offline startup. If no compatible executable or verified
private copy exists, the launcher reports an error with recovery instructions.

Platform support and release qualification remain as described in the
[testing guide](testing.md).

## Package sources and companion wheels

The launcher installs the matching `toolframe-core` version from PyPI into its
private environment. No Core, SDK, Cordis or plugin wheel is embedded. Plugins
resolve from the application's configured index and its explicit sources.
`--wheelhouse PATH` (or `TOOLFRAME_WHEELHOUSE`) supplies local wheels during
bootstrap and plugin preparation. Changing local wheel bytes changes the Core
bootstrap cache key, even if package versions stay the same.

The launcher selects `toolframe-core[mcp]` only for
[`toolframe mcp`](mcp-authentication.md#inspect-and-call-tools-from-the-cli).
This installs a client in its own environment. Entry Register uses FastMCP,
and upgrading the launcher leaves each app's provider selection intact.
For resources, prompts and MCP Apps, choose a provider that supports those
features, such as `toolframe-mcp`. The [plugin test command](plugin-testing.md)
installs its adapter separately for each run.

Intel macOS release builds contain the filename, HTTPS URL and SHA-256 of a
cryptography companion wheel published beside the executable in GitHub Releases.
The payload stays outside the executable and native PyPI wheel. The launcher
checks cached bytes on every invocation, downloads a missing or damaged wheel
online, verifies its hash and atomically stores it under
`$TOOLFRAME_RUNTIME_ROOT/companions/<sha256>/`. A supplied wheelhouse can provide
the same verified artifact before publication or for offline setup. A mismatched
local wheel is rejected. `--offline` never downloads the companion.

For the Intel macOS MCP client, the launcher constrains cryptography to the
verified companion so that uv can install it without building from source.
This constraint applies only to the client's private environment.

On Intel macOS, new `toolframe-fastmcp` 0.3.2 worker environments require a
wheel for `caio`. This lets uv select a compatible `aiofile` release without
building `caio` with Rust. Existing worker locks keep their selected versions.

The internal `TOOLFRAME_COMPANION_WHEELHOUSE` handoff makes this dependency
available to plugin resolution without recording cache paths in application
configuration. Old launchers' bundled-wheel handoff remains readable for
compatibility; new launchers clear inherited bundle paths. The authoring skill
and the basic template ship in the Python Core wheel with their original licenses.
Optional Web/Dashboard templates ship only in their owning distributions; see
[distribution authoring](authoring.md).

## Background task policy

Plugins can request a finite positive attempt budget through
`RuntimeContext.task(..., timeout=seconds)`. Core validates every `task.begin`
request and grants the authoritative root deadline only after admission. The
operator controls the upper bound in `toolframe.toml`:

```toml
[runtime]
max_task_timeout = 3600
```

The default is 3600 seconds; allowed policy values are 30 through 86400 seconds.
An omitted task budget keeps the existing 30-second root deadline. Invalid task
budgets fail with `invalid_task_timeout`; a budget above the policy fails with
`task_timeout_exceeded` before acquiring dependency leases. A waiting request is checked again against the
policy in force when admission reopens. A policy change does not shorten roots
already admitted. SDK callers that request an explicit budget
also enforce that deadline around their whole attempt.

A background poller must stop scheduling during quiescence and submit each unit
of work as a separate bounded attempt. Existing roots retain their generation
bindings while they drain; an idle poller must not hold a root. Task completion,
deadline expiry and cancellation settle the same root cleanup used by ordinary
service calls. Read-only activation/health probes and stale-generation checks
retain their existing admission rules.

When Core starts shutting down, new and waiting `task.begin` requests fail with
`host_closing` instead of waiting for a future resume. Already admitted roots
retain their ownership and may settle through `task.end`, including when the
SDK cancels a pending admission handshake during disposal. Normal reload gates
still wait for resume while Core is running; shutdown does not shorten task
budgets or bypass worker-cleanup checks for offline maintenance.
