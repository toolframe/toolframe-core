# Releasing Toolframe

Toolframe has two installation channels containing the same Rust executable:
platform wheels for the PyPI project `toolframe`, and executable archives in
[GitHub Releases](https://github.com/toolframe/toolframe-core/releases).
`toolframe-core` remains the separate Python runtime distribution. The launcher
contains no Python wheels; it resolves Core and selected plugins from PyPI.

## Coordinated release

Core 0.10.1 pins SDK 0.4.5 and Cordis 0.2.2. The tracing extra pins the same SDK.
The Entry Register recipe selects a compatible stable release in the range
`>=0.4.2,<0.5` and freezes plugin versions before first serve. Existing
applications keep their selected plugins. See [application recipes](application-templates.md).

Publish the SDK 0.4.5 wheel and sdist to PyPI before running Core 0.10.1
release validation. Each repository owns its tag, validation and `publish.yml`. Ordinary
CI selects current stable versions against Core's declared host requirements and
the application and test plugin ranges. The candidate's dependency manifest records
the versions and hashes actually tested for that release.
See [published dependency selection](ci.md#published-dependency-selection).

The relative SDK and Cordis paths in `uv.lock` support local development.
Release validation extracts the selected source distributions for locked
exports and installs the verified wheels. Build Core with `uv build --no-sources`
to check the published requirements independently of sibling checkouts.

Verify the [default test adapter](plugin-testing.md) with
`toolframe-testkit[pytest]==0.3.0` before publishing Core. Only `toolframe test`
installs the adapter. The [MCP client](mcp-authentication.md#inspect-and-call-tools-from-the-cli)
uses the `mcp` extra independently of the application's server provider.
Entry Register continues to use FastMCP. Installing Core does not switch
applications to the optional `toolframe-mcp` provider.

Publish `toolframe-core==0.10.1` and `toolframe==0.10.1` together through Core's
workflow after the dependency combination is available. Core and launcher versions
must match. The launcher resolves the package versions selected by the template;
its native wheel does not bundle Python distributions.

## Publisher setup

Create GitHub environments `pypi` for Core and `pypi-launcher` for the launcher.
On PyPI, create a Trusted Publisher for **both** projects below:

| PyPI project | GitHub owner | Repository | Workflow | Environment |
| --- | --- | --- | --- | --- |
| `toolframe-core` | `toolframe` | `toolframe-core` | `publish.yml` | `pypi` |
| `toolframe` | `toolframe` | `toolframe-core` | `publish.yml` | `pypi-launcher` |

The projects use separate upload jobs and environments so that each has a
distinct publisher identity. PyPI does not allow two pending publishers with the
same repository, workflow and environment for different project names.

Use the actual owner if publishing from a fork. Each provider uses the same
workflow/environment names in its own repository; see that repository's release
guide. Follow [PyPI's Trusted Publishing documentation](https://docs.pypi.org/trusted-publishers/using-a-publisher/).
The PyPI upload jobs and native asset attestation job receive `id-token: write`;
the PyPI jobs use no API-token secret. The native asset job also receives
`attestations: write` to publish GitHub build provenance.
Environment reviewers and release-tag protections can restrict who releases.

## Validate and publish

`ci.yml` validates Core's wheel/sdist, real PostgreSQL integration and native
launcher wheels on four platforms. Publication is manual: select tag `v0.10.1`
for `publish.yml` to publish to PyPI.
The tag must match both Python and Cargo versions. Branches and mismatched tags
fail before validation.

Each platform also installs the published Toolframe 0.8.0 baseline. That launcher
creates its own application, plugin lock and business data using its historical
dependencies. The test disables its Entry Register plugin, then starts the candidate
launcher on that application. Enabling, reloading, validating and applying must
preserve the original plugin wheel, version, source selection and data. The
release bundle requires the successful `retained.json` evidence for the exact
candidate executable; skipping this check cannot produce a publishable bundle.

The workflow promotes the successful main CI bundle for the exact tag commit,
verifying its source tree, versions, provenance and all file hashes. The release
keeps that candidate's selected dependency files. Set `rebuild` to repeat all
checks with the same selection. If no eligible main bundle is available, the tag
run resolves and freezes a new selection, builds the Core candidate once and
validates it on every target. The resulting `validated-release` bundle belongs
to this publication run. Each upload job verifies it again and
stages exactly one Core wheel and sdist, or all four native wheels. See the
[artifact contract](artifacts.md) for the PR → main → release promotion rules.
After both PyPI uploads succeed, the workflow publishes four executable
archives, their manifests and checksums, the Intel macOS cryptography wheel,
and `dependency-selection.json` to the GitHub Release.
The companion reuses the verified bytes from the fixed Toolframe Release asset
in the [Intel companion manifest](intel-companion.md). Publication does not
compile cryptography or OpenSSL. It copies the same wheel into the new Core
Release, preserving the launcher URL for that Core version. Its payload stays
separate; only its exact URL and SHA-256 are compiled into the Intel launcher.
Keep the source Release asset available for subsequent CI runs, and do not
replace a published companion with different bytes: existing launchers will
reject it. Native dependency updates use the explicit build procedure in the
companion guide before ordinary CI or publication.

Before creating the GitHub Release, the workflow generates signed SLSA build
provenance for the exact archives, native and dependency manifests, companion
wheel, checksum files and PyPI Core wheel with `actions/attest`. The attestation
identifies `publish.yml` and the release tag commit. The validated bundle
retains the original build provenance when CI artifacts were promoted.

After upload, four native runner jobs download their platform's public assets
from that exact Release. Each job compares every downloaded SHA-256 with this
publication run's sealed bundle, including the public aggregate checksum file
and dependency selection manifest.
GitHub CLI must verify each asset's attestation for the selected repository,
`publish.yml`, tag ref and source commit, with GitHub-hosted runner provenance.
The manifest must match the version and platform. The verifier rejects unsafe
archive members and checks the executable's SHA-256 before staging it.

Each runner then executes the downloaded binary through the release and skill
acceptance probes in disposable application homes. The public PyPI wheel for
Core must match the tested candidate. Verification reads the exact version's
PyPI metadata and downloads the wheel from its recorded URL. A missing listing
or file gets six attempts with 135 seconds of backoff in total. A withdrawn or
mismatched wheel fails verification immediately. The remaining first-party wheels come
from the exact public URLs and hashes in the attested dependency selection.
The Intel macOS probe starts with an empty companion cache. The
`public-native-<target>` workflow artifacts retain attestation verification,
runner details, hashes and acceptance reports. A failed public verification
leaves the already published Python packages and Release available for inspection;
it blocks container publication and requires investigation before recovery.

After all four public native archive checks succeed, `publish-containers` calls the
[container workflow](container.md#publish-to-github-container-registry). It builds
and verifies Debian and Distroless images on native Linux ARM64 and x86-64 using
the validated executable artifacts from the same run, then publishes their GHCR
tags after the [container security policy](container.md#security-checks-and-updates)
passes. Each version tag and stable alias must resolve to the tested digest
for each architecture. First publication also requires setting the GHCR package
to Public. A container-only rebuild or failed container publication can be
retried through the separate Container images workflow without re-uploading
Python packages.

PyPI files are immutable. If upload partially succeeds, inspect the accepted
files before recovery; do not rebuild and blindly retry the same version.
If only GitHub Release creation fails, recover it from the `launcher-release-*`
directories and `dependency-selection/selection.json` inside that run's
`validated-release` bundle. Verify their checksums and publish the latter as
`dependency-selection.json`. Preserve the exact attested manifests and
per-platform checksum files, and reconstruct `SHA256SUMS` by concatenating the
per-platform files in filename order. Do not rerun package publication solely to
repair release assets. Complete the public download verification and native
acceptance checks before publishing containers.

The CLI binaries are unsigned and not Apple-notarized. macOS 12+, Linux glibc
2.28+, both CPU architectures, physical hardware and any emulation used for
checks must be identified in release evidence. Windows and musl Linux are not
included.

## Verify public installations

Prepublication acceptance supplies matching local wheels explicitly. After all
uploads, run in a fresh environment:

```sh
uv tool install toolframe==0.10.1
toolframe --version
toolframe --home ./release-check init --template entry-register
toolframe --home ./release-check serve
# In another terminal:
toolframe --home ./release-check open
toolframe --home ./release-check context --json
toolframe --home ./release-check mcp list --json
```

Repeat with `uvx --from toolframe==0.10.1 toolframe ...` and with the downloaded
native archive. Compare the archive SHA-256 with `SHA256SUMS`. The automated
consumer probe can be repeated without a test wheelhouse:

```sh
python3.14 scripts/verify-release.py --binary /path/to/toolframe \
  --architecture arm64 --output build/public-release.json
python3.14 scripts/verify-skill.py --binary /path/to/toolframe \
  --output build/public-skill.json
```

Verify Dashboard and an independent MCP client, then restart with `--offline`
and confirm retained data. On Intel macOS include an empty companion cache to
exercise the actual Release download. Use explicit local wheels for
prepublication checks and verify PyPI resolution after publication. Record actual
commands, revisions, hashes and results in CI artifacts or ignored local notes.
