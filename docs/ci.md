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
run even when an existing validation bundle is reused. Python integration and
architecture tests run on macOS ARM64. The PostgreSQL job runs on Ubuntu 24.04 with matching
client tools and starts its own PostgreSQL 16 service
and exercises Core journals, failure recovery and simultaneous SQLite/PostgreSQL
workers. This dedicated job requires every selected test to run and retains
the JUnit report with its validation evidence.
`launcher.yml` builds and exercises native wheels on macOS ARM64, macOS Intel,
Linux ARM64 and Linux x86-64. Linux wheels use manylinux 2.28 containers. Each job
has a fresh workspace and uploads only its own validated artifacts.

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

PR source updates run complete validation. A successful run seals the Python
distributions, all four native wheel/release sets and their test evidence into
`validated-release`, retained for 30 days. Main can promote a matching bundle
from the same-repository PR merged as that commit. Manual publication can then
promote the successful main CI bundle for the exact tag commit. Both promotions
preserve the original package and executable bytes.

Reuse requires the complete Git tree, package versions and dependency owner to
match. The source run must belong to this repository's `ci.yml`, and its latest
attempt must have completed successfully. GitHub artifact digests, producer
commits, complete file hashes and installed-launcher evidence are verified.
Fork PR artifacts are not promoted into main; main validates those changes afresh.
An older green run cannot override a newer failed or incomplete validation.

Missing, expired, corrupt or mismatched artifacts, or a lookup/download failure,
select complete validation. No failed check becomes successful merely because
reuse was attempted. Set `rebuild` in a manual CI/publication dispatch to force
fresh checks and builds. Re-running all jobs also bypasses reuse. See the
[artifact contract](artifacts.md) for provenance and publication recovery.

## Dependency updates and build pins

Dependabot batches Docker and GitHub Actions updates into separate version and
security groups. Catch-all groups include major versions and use compliant
`chore/<group-name>` branches. To split a dependency out, add a compliant named
group before the catch-all; exclusions would restore individual branch names.

Python 3.14.7, uv 0.12.8, Rust 1.94.1 and Maturin 1.14.1 are the build pins.
Native launcher acceptance uses uv 0.13.7, matching the managed runtime
download. Container CI builds and verifies [its own uv binary](container.md#security-checks-and-updates)
on each supported Linux architecture.
Third-party actions use full commit IDs. Runtime uv compatibility is a separate
contract in [runtime preparation](runtime.md).

## Coordinated source dependencies

[`scripts/ci/dependencies.json`](../scripts/ci/dependencies.json) pins the SDK,
Cordis and the providers needed by integration tests. CI fetches each exact
Git commit from the trusted owner in `TOOLFRAME_REPOSITORY_OWNER`, defaulting to
`github.repository_owner`. For private siblings, supply a read-only
`TOOLFRAME_READ_TOKEN` secret with access to those repositories. The ordinary
repository token cannot read private siblings; fork PRs also do not receive
repository secrets. Public repositories need no extra token.

Web source is supplied by its versioned PyPI sdist, pinned by SHA-256 in the same
manifest. Validation verifies the index hash, downloaded bytes, package identity,
and archive layout before use. This does not require access to the Web source
repository. For prepublication local checks, `TOOLFRAME_CI_SDIST_DIR` may point to
the directory containing that exact validated sdist; the same hash is required.

Local validation uses the pinned Git objects from sibling checkouts. It archives
those revisions into a temporary workspace, preserving the original working
trees. Core's current tracked and nonignored new files are copied there. Ignored
caches, environments, artifacts and local notes are excluded. The source root
can be selected explicitly for worktree development.

```sh
python3.14 scripts/ci/validate.py --checks python \
  --source-root /path/to/sibling-repositories --output build/check-python
python3.14 scripts/ci/validate.py --checks launcher \
  --target aarch64-apple-darwin --source-root /path/to/sibling-repositories \
  --output build/check-launcher
```

Each output directory must be new. `--repository-owner OWNER` uses GitHub instead
of local Git objects. Validation records the exact dependency pins, environment,
results and temporary workspace path. Keep historical evidence in CI artifacts
or ignored local directories.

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

Python validation installs the locked workspace without editable packages so
authoring tests exercise the installed wheel protocol. The local validator runs
Ruff by default. Hosted validation uses the completed quality gate, then runs
the full pytest suite, wheel/sdist builds with
`--no-sources`, strict Twine checks, license verification and fresh wheel
installation with real dependencies. Skill evaluation inputs must stay outside
the installed Core wheel; the authoring skill, basic template and licenses remain
shipped product assets.

Native validation runs Rust tests on every target. `prepare-launcher.py` creates
a separate wheelhouse for prepublication application tests. It never puts those
wheels in the native build tree. Intel builds fetch the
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
with the candidate executable and reuses the original plugin wheel and data.
Its successful `retained.json` is required when sealing a release bundle.
These probes exercise the empty host, complete template and provider startup,
llms responses, retained data, plugin reload, warm-cache offline restart and
missing-cache errors. Browser interactions and independent MCP calls are separate
acceptance checks.

Before publication those tests use the explicit validation wheelhouse. After
publication repeat the consumer check without `--wheelhouse` to verify public
PyPI and companion Release downloads. Passing local wheel tests does not establish
that remote uploads or index resolution have succeeded.

Artifacts include Core's wheel/sdist, four native wheels, four executable archives,
release manifests/checksums, the Intel companion and JSON/XML diagnostics. Actions
retains them for 14 days. Binaries are unsigned and are not Apple-notarized.

Authoring changes also run `scripts/check-authoring-catalog.py --wheelhouse PATH`
with matching Core, Web and Dashboard wheels. Metadata-only discovery tests must
not import providers or execute generators. Installed acceptance generates all
three templates through CLI and runs optional presentations in a separate app.
