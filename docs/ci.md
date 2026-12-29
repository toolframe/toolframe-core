# CI checks

Ordinary CI validates Python distributions, PostgreSQL integration and four native
launcher wheels, or promotes the matching successful validation bundle.
When images are in scope, it builds and scans both container variants on both
Linux architectures using that run's validated launcher and Core wheel.
Publication is a separate manual workflow described in [releasing](releasing.md).

## Validation workflows

`ci.yml` runs on pull request source updates, pushes to `main`, and manual
dispatch. Feature branch pushes do not start a second full validation alongside
the PR. Before opening a PR, use manual dispatch when remote validation is needed.
Release tags are checked by `publish.yml`, which promotes successful main CI
artifacts for that exact commit or runs complete validation when reuse is unavailable.

The `Source policy` job checks the branch or selected tag and validates commit
messages on pull request source updates. The quality job runs Ruff and
Rust formatting once. Both jobs must pass before `validate.yml` starts.
Publication also checks its release tag and runs the quality gate. Quality checks
run even when an existing validation bundle is reused.

Three Ubuntu 24.04 jobs run the full Python suite in parallel. Each collects
the entire suite, then runs its assigned files in a fresh workspace on its own
runner. The [group assignments](../scripts/ci/python_groups.py) balance
measured test times. New files enter the distribution group automatically.
That group also checks the wheel and sdist. The summary job verifies the
[combined evidence](artifacts.md#evidence-and-retention) before making the
distributions available to the sealing job.

The PostgreSQL job starts PostgreSQL 16 on Ubuntu 24.04 with matching client
tools. It exercises Core journals, failure recovery and simultaneous
SQLite/PostgreSQL workers. Every selected case must run and pass, including
the cases deferred by the general Python suite.

`launcher.yml` builds and exercises native wheels on macOS ARM64, macOS Intel,
Linux ARM64 and Linux x86-64. Linux wheels use manylinux 2.28 containers. Each job
has a fresh workspace and uploads only its own validated artifacts. The macOS
ARM64 job also runs [platform checks](../scripts/ci/macos_checks.py) against
the candidate Core wheel. These cover process cleanup, locks and filesystem
behavior. They are reported separately from the Python suite totals.

The independent `PR policy` check validates the current pull request title.
It runs when a PR is opened, synchronized, reopened or edited. Correcting a
title refreshes this check while source validation retains its result.
Require both `PR policy` and `CI result` in the repository's branch rules.

`CI result` requires successful ref policy, quality and distribution validation.
It also checks that the container jobs matched the tested changes.

| Change | Container acceptance |
| --- | --- |
| Only Markdown under `docs/` | Skip images. Distribution validation still covers the source archive that includes these files. |
| Tests, documentation assets or a [listed application module](../scripts/ci/container_scope.py) | Exercise native startup, storage permissions, health, shutdown and security on all four images. Run the full application scenario on Distroless amd64. |
| Other paths, unavailable comparisons, manual CI or publication | Run full acceptance and security checks on all four images. |

The root README, bundled skills, launcher, runtime and packaging files all
receive full coverage. This includes secret-file permissions, persistent logs,
plugin environment selection and wheel staging. Scope selection compares the
complete Git diff with the PR base or previous main commit, including both
paths of a rename.

## Reusing validated artifacts

PR source updates run complete validation. A successful run seals the selected
PyPI files, Core distributions, four native wheel/archive sets and test reports
into `validated-release`, retained for 30 days. Main resolves the current
dependencies before looking for a matching bundle. If a compatible release
appeared since the PR, main tests the new selection across all platforms.

Promotion requires an identical Git tree, matching Core and launcher versions,
and a successful latest attempt from this repository's `ci.yml`. Main also
requires the same SHA-256 for the dependency selection. Fork PRs receive fresh
main validation. Manual publication can promote the successful main bundle for
the exact tag commit, including its frozen dependencies and original binaries.

An absent, expired or mismatched bundle triggers complete validation. Set
`rebuild` or rerun all jobs to force fresh builds and checks. During publication
the first attempt uses the verified main selection if available. If there is no
eligible main bundle, the tag run freezes a new selection. Rerunning the same
publication uses its original manifest. See the [artifact contract](artifacts.md)
for provenance and recovery.

## Dependency updates and build pins

Dependabot batches Docker and GitHub Actions updates into separate version and
security groups. Catch-all groups include major versions and use compliant
`chore/<group-name>` branches. To split a dependency out, add a compliant named
group before the catch-all; exclusions would restore individual branch names.

Python 3.14.7, uv 0.12.8, Rust 1.94.1 and Maturin 1.14.1 are the build pins.
Native launcher acceptance uses uv 0.13.7, matching the managed runtime
download. Both Linux image variants use the same [official prebuilt uv
binary](container.md#security-checks-and-updates) for each architecture.
Third-party actions use full commit IDs. Runtime uv compatibility is a separate
contract in [runtime preparation](runtime.md).

## Published dependency selection

Each ordinary CI run selects the newest compatible stable, non-yanked releases
from PyPI. Core's [runtime requirements](../pyproject.toml) fix the exact SDK
and Cordis versions for the host. The [template catalog](../src/toolframe_core/templates.json)
sets the Entry Register range. The selected wheel supplies the application recipe
and its plugin ranges. [Additional test requirements](../scripts/ci/dependencies.json)
cover PostgreSQL, MCP Auth, OIDC Auth and Web.

Each worker resolves its `backend` extra alongside the selected SDK. Dependencies
on Core must accept this checkout's candidate version. Streamlit Dashboard,
Entry Register and Dashboard Auth resolve their `ui` extras together because
their pages run in one environment. Web resolves its `web` extra separately.
Additional Toolframe packages required by those environments join the same
selection. These jobs use public PyPI files and need no sibling checkouts or
repository credentials.

A new application resolves its recipe and locks its plugin versions before the first serve.
Existing applications retain their captured wheels across restarts.
See [application recipes](application-templates.md).

The resolver records each package's name and version and the filename, public
URL and SHA-256 of its wheel and sdist in `selection.json`. Jobs share those
files and a single Core candidate wheel and sdist built from the checkout.
Install tests use verified wheels. Tests that inspect external source, or
modify a fixture before building it, extract that version's verified sdist.
Python, PostgreSQL, native launcher and container checks all use this selection.
Third-party dependencies can have platform-specific wheels. The [Intel companion](intel-companion.md)
has its own build and verification contract.

To reproduce multiple jobs locally, create one selection and build Core once.
Run launcher validation on its matching native platform.

```sh
python3.14 scripts/ci/selection.py resolve build/ci-selection
python3.14 scripts/ci/selection.py verify build/ci-selection
uv build --no-sources --out-dir build/core-dist
python3.14 scripts/ci/validate.py --checks python \
  --selection build/ci-selection --core-dist build/core-dist --output build/check-python
python3.14 scripts/ci/validate.py --checks launcher --target aarch64-apple-darwin \
  --selection build/ci-selection --core-dist build/core-dist --output build/check-launcher
```

For a single Python group, add `--group mcp`, `--group host` or
`--group distribution` to the Python command above, keeping both input
directories. Without `--group`, the command runs the full suite and checks
the distributions. On Apple Silicon, reproduce the additional checks with

```sh
python3.14 scripts/ci/check-macos.py --selection build/ci-selection \
  --core-dist build/core-dist --output build/check-macos/macos.json
```

Use a new selection destination and a new output directory for each check.
For a single check the validator can resolve and build its inputs itself.
To reproduce a published candidate, download its attested
`dependency-selection.json` and restore the recorded PyPI files by hash.

```sh
python3.14 scripts/ci/selection.py restore dependency-selection.json build/release-selection
```

## Local verification storage

The CI validator and `verify-*.py` checks that create application homes use owned
scratch directories under `build/verification/`. A successful check saves its
requested report and adjacent `<report>.logs/<run>/` diagnostics before removing
the scratch environment. `workspace.json` in that diagnostics directory records
whether the environment was retained; workspace paths in older reports are
historical and need not still exist. Distributions, XML results and requested
reports stay in their output directories for subsequent validation or publication.

Failed checks retain the latest failed workspace per verifier for up to seven
days. The next invocation prunes superseded or expired owned workspaces after
checking process command lines and open files. Install POSIX `ps` and `lsof` for
automatic cleanup; unknown activity, changed ownership and active processes keep
the workspace intact. Existing unmarked temporary directories are not adopted.
An owned workspace left by an exited verifier first gets a lifecycle report and
saved logs; it is eligible for pruning only when its remaining processes are idle.
Set `TOOLFRAME_KEEP_TEST_WORKSPACE=1` to retain a workspace explicitly, including
after success. Supplied runtime roots and existing applications remain outside
the disposable boundary.

## Artifacts and consumer checks

Python validation installs the candidate Core wheel, the selected SDK and
Cordis wheels, and the third-party development dependencies from `uv.lock`.
It checks the installed origins, then runs the full pytest suite, strict Twine
checks, license verification and fresh wheel installation. Authoring tests
exercise the installed wheel protocol. The local validator runs Ruff by default.
Hosted validation uses the completed quality gate. The installed Core wheel
ships the authoring skill, basic template and licenses. Skill evaluation inputs
stay in the source distribution.

Native validation runs Rust tests on every target. The launcher workflow
caches Cargo registry data and compiled dependencies. Debug and release
builds use separate target directories and keys. The keys include the host
and target, toolchain, lockfile and [build settings](../scripts/ci/cargo_cache.py).
Linux release builds also use the resolved manylinux image digest. Fork PRs
run without these caches. Every build recompiles the launcher, exports its
binary from the new wheel and runs the installed checks.

`prepare-launcher.py` creates a separate wheelhouse for application tests.
It keeps those wheels outside the native build tree. Intel builds fetch the
[pinned cryptography companion](intel-companion.md), verifying its SHA-256, size,
distribution metadata and platform/ABI tag. Ordinary CI and publication never
compile this dependency or fall back to a source build when a download fails.
The verified bytes are copied into each Core Release as a separate asset; only
that release's URL, filename and hash enter Rust.

Maturin produces a platform wheel containing a native `toolframe` command without
a Python wrapper. `build-launcher.py finish` exports the identical executable,
checks its layout, and writes its release archive, checksums and manifest.
`check-launcher-wheel.py` installs it through `uv tool install` and `uvx`, compares
executable hashes, then runs release, skill and retained-plugin acceptance outside
the checkout. The retained-plugin probe upgrades a Toolframe 0.8.0 application
with the candidate executable. The published 0.8.0 launcher creates the original
application and lock. Its host lock supplies the historical SDK wheel and hash
for the first worker install. On Intel macOS, the 0.8.0 worker index also
offers the SHA-256-pinned universal caio 0.13.0 wheel. Otherwise the legacy
FastMCP installation can compile a Rust extension during startup. The candidate
index does not inherit that restriction.

Each startup in the retained-plugin probe must finish its apply operation,
reach the expected healthy worker count and clear pending operations within
120 seconds. A terminal startup failure ends verification immediately, even when
the management endpoint still responds.

Core 0.8.0 can report all seven workers healthy just before an early worker's
health expires. Before the first write, the probe checks that every observation
has at least one 10-second check interval left in its 30-second lifetime. It
waits for normal health updates within the same startup deadline. It writes one
row, verifies the original SDK and environment, then disables Entry Register.
The upgraded application must return that row exactly once.

Only the upgrade probe makes the historical SDK available alongside the
candidate SDK. After enabling, reloading and applying, it checks that the live
Entry Register backend retains its environment ID, installed SDK
version, SDK wheel hash and exact `pylock.toml` SHA-256, along with the plugin
wheel, source and business data. The backend has no dependency on Core.
Environments that include Core follow the runtime migration rules.
Sealing a release bundle requires the original and upgraded records in
`retained.json` to match.

In release verification, each Entry Register request runs once. HTTP failures
report the phase, operation and status, plus a recognized Core error code for
503 responses. Error bodies and reason phrases stay out of the diagnostic.

These probes exercise the empty host, complete template and provider startup,
llms responses, retained data, plugin reload, warm-cache offline restart and
missing-cache errors. Browser interactions and independent MCP calls are separate
acceptance checks.

Before publication, acceptance uses the explicit candidate wheelhouse. After
publication, native jobs download the attested executable, verify the published
Core wheel against the candidate and exercise the same first-party selection
using its public PyPI files. Intel also exercises the public companion download.

Artifacts include Core's wheel/sdist, four native wheels, four executable archives,
release manifests/checksums, the Intel companion and JSON/XML diagnostics.
Individual build and test artifacts are retained for 14 days. The dependency
selection and sealed bundle are retained for 30 days. Binaries are unsigned and are not Apple-notarized.

Authoring changes also run `scripts/check-authoring-catalog.py --wheelhouse PATH`
with matching Core, Web and Dashboard wheels. Metadata-only discovery tests must
not import providers or execute generators. Installed acceptance generates all
three templates through CLI and runs optional presentations in a separate app.
