# Run Toolframe in a container

Toolframe images package the native launcher, uv, Python and the Core runtime.
They run an application from `/data` and expose its HTTP gateway on port 9876.
Both variants support Linux x86-64 (`amd64`) and ARM64 (`arm64`). Docker Desktop
can run the Linux images on macOS and Windows.

## Quick start

Create a named volume, initialize an application and start the server:

```sh
docker volume create toolframe-data
docker run --rm --cap-drop ALL --security-opt no-new-privileges:true \
  -v toolframe-data:/data \
  ghcr.io/toolframe/toolframe:0.9.1 init --template entry-register
docker run -d --name toolframe --restart unless-stopped \
  --cap-drop ALL --security-opt no-new-privileges:true \
  --stop-timeout 40 -p 127.0.0.1:9876:9876 -v toolframe-data:/data \
  ghcr.io/toolframe/toolframe:0.9.1
```

Open `http://localhost:9876`. To obtain the management sign-in link:

```sh
docker exec toolframe toolframe --home /data open
```

Omit `--template entry-register` for an empty application. The image contains
Python and Core but does not contain the template plugins or an initialized
application. First installation of plugins needs access to their package sources.
Initialization is explicit; startup never overwrites an existing configuration.

The default command is `serve --host 0.0.0.0`. The example publishes the gateway
only on the host's loopback interface. For LAN access, publish `9876:9876` and
follow the [network and access guidance](operations.md#lan-access).

## Choose an image

| Tag | Contents and intended use |
| --- | --- |
| `0.9.1` | Debian 13 slim, shell, Git, process tools and the Toolframe runtime. Supports Git plugin sources and interactive diagnosis. |
| `0.9.1-distroless` | Google Distroless Debian 13 C/C++ runtime, Toolframe, uv, managed Python, Tini and the `ps` dependencies required by Core. No shell, Git or OS package manager. |
| `latest` | Standard image for the latest stable Core release. |
| `distroless` | Distroless image for the latest stable Core release. |

Use a version tag for upgrades you control, or a digest to select exact image
bytes. Version tags may be rebuilt for updated base images and dependencies.
Both variants use the same native release executable, uv binary and Python/Core
preparation path for each architecture. The Dockerfile pins the base images by
multi-platform digest and verifies the upstream uv source archive by SHA-256.

To use Distroless, replace the image in both quick-start commands with
`ghcr.io/toolframe/toolframe:0.9.1-distroless`. It retains uv because Toolframe
uses it for plugin environments. Python wheels and compatible pure-Python builds
work; Git sources, plugins invoking a shell, and native source builds needing
compilers or missing system libraries require another image. Neither variant
includes a compiler toolchain. Distroless reduces OS tooling; it does not sandbox
trusted plugin code.

Both variants install Python packages with uv. They omit pip and ensurepip,
including pip's separate vendored dependency copies. Plugins that invoke pip
directly need adaptation to uv or a custom image with a maintained pip install.

Use `docker logs toolframe` and the CLI for diagnosis:

```sh
docker exec toolframe toolframe --home /data status --json --check
```

Distroless has no `sh` or `bash` to enter. Core's `ps` dependency is included to
reconcile surviving worker ownership; removing it prevents startup.

## Data, permissions and upgrades

Both images run as UID/GID `65532:65532`. A new named volume inherits `/data`'s
ownership. Bind-mounted directories must already be writable by that user; the
entrypoint never changes ownership of existing host files.

Persist all of `/data`, including configuration, the Core journal, business data,
keys, retained packages, plugin environments and the uv cache under
`.toolframe/uv-cache`. That cache also supports re-resolution of the shared
Dashboard environment after container replacement. Keep the mount at the same
container path across replacements because Python environments contain absolute
paths. One Core owns a volume at a time. Do not mount a host application's Python
environments directly into a Linux container.

The prepared Core and managed Python live under `/opt/toolframe`, separately
from application state. The default SQLite profile is ready without network
access. Optional PostgreSQL or tracing profiles prepare their additional Core
environment on first use and may need network access. New plugins and missing
dependencies can also require network access. `--offline` does not make unprepared
plugins available; see [runtime preparation](runtime.md).

The image needs writable runtime/cache directories and `/tmp`; a read-only root
filesystem is not supported by the default configuration. Do not put an empty
volume over `/opt/toolframe`: it hides the prepared runtime. Python and Core
runtime updates are delivered with a replacement image.

Back up the application before an upgrade. Stop and remove the old container
while retaining the named volume, then create its replacement with the new image
and the same mount. Core's existing migration and recovery rules still apply;
do not run `init` over the retained application.

## Tini, health and shutdown

Both images use this executable entrypoint:

```text
/usr/bin/tini -- /usr/local/bin/toolframe --home /data
```

Tini runs as PID 1, forwards termination signals to Core and reaps orphaned child
processes. The Rust launcher replaces itself with Python using `exec`, so there
is no shell between Tini and Core. Core owns worker draining and process-group
cleanup; Tini uses direct-child forwarding rather than `-g` to leave that
ordering to Core. An additional Docker `--init` is unnecessary.

Allow at least 40 seconds for `docker stop`; applications with longer drain
budgets may need more. The shell-free health check probes `/healthz` using the
actual listener recorded in `/data/.toolframe/endpoint.json`. It reports Core
liveness, not plugin readiness. Use `status --check` or the authenticated
readiness endpoint for application readiness.

## Build and verify locally

Run these commands from this repository with Python 3.11+ and Docker Buildx.
Preparation downloads the matching published release, verifies the archive
SHA-256 and executable manifest, and stages only the binary and licenses:

```sh
python3 scripts/prepare-container.py
docker buildx build --platform linux/arm64 --target standard --load \
  -t toolframe:local .
docker buildx build --platform linux/arm64 --target distroless --load \
  -t toolframe:local-distroless .
python3 scripts/verify-container.py --image toolframe:local \
  --variant standard --platform linux/arm64 \
  --output .local/container/standard.json
python3 scripts/verify-container.py --image toolframe:local-distroless \
  --variant distroless --platform linux/arm64 \
  --output .local/container/distroless.json
```

Use `linux/amd64` on x86-64. Emulated runs check compatibility but do not replace
native release checks. `--release-dir PATH` uses already downloaded CI/release
artifacts. Add `--wheel-dir PATH` to stage the matching Core wheel exported from
a verified CI bundle; omitting it uses the published package. The wheel remains
at `/opt/toolframe/wheels` so later commands use the same bootstrap environment.
`--architecture amd64` or `--architecture arm64` prepares one platform.
When selecting another release, pass matching versions to the staging script
(`--version`) and Docker (`--build-arg TOOLFRAME_VERSION`).

Verification creates uniquely named containers and a disposable volume. Both
verification scopes check the installed version, cold offline Core startup,
non-root execution, Tini orphan reaping, the variant's runtime tools, startup
from a writable volume and graceful shutdown. CI compares the installed Python
architecture and OCI revision/version with the build inputs and waits for
Docker to report the running container as healthy.
Pass `--scope smoke` to run these checks with an empty application. The default
`full` scope initializes the entry-register template and also exercises the
Dashboard, MCP, llms, service writes, plugin reload and data retention after
offline recreation.
Interactive Dashboard checks and optional plugins need separate acceptance checks.

## Security checks and updates

The standard build applies available Debian package upgrades before installing
runtime tools. The Distroless build installs the same Debian `libc6` and
`libssl3t64` package contents, including the glibc loader, OpenSSL engines and
package inventories. Both images remove
setuid/setgid permissions from the copied runtime tools and run as an
unprivileged user. The quick start and the container verification suite drop
all Linux capabilities and enable `no-new-privileges`. Keep the host's default
seccomp policy enabled. Host kernel updates and container-engine isolation
remain the operator's responsibility.

Container CI scans the exact tested image with Trivy before uploading
it. Publication fails for any Critical finding, any finding with a published
fixed version (including Unknown severity), an unsupported OS, or an incomplete
scan. For Distroless, the Debian inventory must identify each
[copied package](../containers/distroless-debian-packages.txt) and its version.
Findings without a fix remain in the report; a passing check does not mean
the image has no known vulnerabilities. Review Debian's advisory and affected
code paths when assessing applicability. The policy has no blanket exclusions.

The **Container security** workflow scans both architectures of the public
`latest` and `distroless` images daily at 03:23 UTC and can also be run manually.
It has read-only repository permissions and never publishes an image. A failure
appears in GitHub Actions and the README security badge; maintainers can enable
workflow failure notifications in their GitHub notification settings. Unfiltered
JSON, scanner/database metadata and a CycloneDX inventory are retained for seven
days. These artifacts are inventories, not signed image attestations.
CI downloads the pinned Trivy archive directly from GitHub Releases and checks
its architecture-specific SHA-256 before running it.

The images build uv 0.13.13 with reqsign 0.21.0 and rsa 0.10.0. The
[source patch](../containers/uv-rsa.patch) updates uv's Cargo lockfile and
supplies the signing context required by reqsign for AWS, Azure and Google
Cloud. The build runs uv's credential tests and checks the ELF architecture
and embedded uv and rsa versions. CI shares the binary and licenses between
both variants and caches them by architecture, builder recipe, source patch
and workflow. Default-branch builds populate the cache. On an exact hit, CI
checks the recorded recipe, SHA-256 hashes and executable inventory before
using the files. A missing or invalid cache entry triggers a native build.
Select `rebuild_uv` on a manual container run to force a fresh compile, or
change the repository variable `TOOLFRAME_UV_CACHE_GENERATION` to populate a
new cache for subsequent runs when refreshing the builder's OS tooling.
The runtime image still refreshes its OS packages.

When upgrading uv, update the source pin and checksum in the Dockerfile, the
expected versions in `containers/verify-uv.py` and the patch against the new
lockfile. A new uv minor series needs a compatible launcher release.

Dependabot checks Docker base images and GitHub Actions dependencies every
Monday at 04:23 UTC. Updates require review, all image checks and an explicit
release or container-only publication run. Also review the pinned Trivy
version and the launcher's Python version when maintaining the image.
CI refreshes the runtime build stage so Debian security upgrades can be
picked up even when a base digest has not changed. For a local security rebuild,
add `--pull --no-cache-filter runtime` to the Buildx command to avoid reusing an
older package-install layer.

Trivy covers recognizable OS packages and language dependency metadata. The
Distroless build includes package records for copied Tini, `ps` and libraries;
some records describe a full Debian package when only its runtime files are
included. Native libraries bundled inside managed Python, the compiled launcher,
plugins installed into `/data` after startup and the host kernel need separate
assessment. The daily scan covers the two current stable aliases; older retained
version tags need their own scan if still deployed.

To apply the same policy locally after building an image, use Trivy 0.76.0:

```sh
mkdir -p .local/container/security
trivy image --image-src docker --scanners vuln --ignorefile '' --list-all-pkgs \
  --format json --output .local/container/security/scan.json toolframe:local
python3 scripts/check-container-security.py .local/container/security/scan.json --variant standard
trivy convert --format cyclonedx --output .local/container/security/sbom.cdx.json \
  .local/container/security/scan.json
```

## Publish to GitHub Container Registry

The production `publish.yml` calls `container.yml` after Python distributions
and GitHub Release assets succeed. It uses that run's verified Linux executables.
Native ARM64 and x86-64 jobs build, test and scan both variants; version and stable
alias tags are assembled only after all four jobs succeed. Intermediate
`build-RUN-ATTEMPT-VARIANT-ARCH` tags identify each tested image. Before pushing
an index, CI checks that it maps Linux amd64 and arm64 to the exact digests
recorded for that variant. It reads back and checks every published tag.

For ordinary application changes, CI runs the full application scenario on
Distroless amd64 and runs smoke checks on the other three images. Changes
affecting packaging, the native launcher or container runtime expand full
verification to all four images, as do publication and manual container runs.
CI scans each tested image. The Linux executable, Core wheel and selected PyPI
dependencies come from that run's verified `validated-release` bundle. The
image prepares Core with the candidate wheel and selected SDK and Cordis
wheels. Online template initialization and first startup use a temporary index
of the same first-party files on both architectures. Cold offline commands and
offline recreation with the retained data volume run with the image's own
filesystem and environment. The verifier compares the host and active plugin
wheel hashes with the selection, including each backend, UI and web environment.
The report records the manifest hash, active plugins and observed wheel hashes.
The published image uses normal package indexes for subsequent installs. The final `CI result`
requires container verification and security checks for changes that build images.

To rebuild the images for a published release, run the **Container images**
workflow on its release tag. To include base-image updates merged since that
release, select `main` while it still declares the published version and its
uv pin is compatible with the released launcher. Publication requires the
release tag to point to a commit on `main`. A refresh from `main` also checks
that the build commit contains that tag and belongs to `main` before logging
in to GHCR. A tag run or a request to
publish downloads `dependency-selection.json` from that version's GitHub Release,
verifies its attestation and the public Core wheel's attestation against the
release tag commit, and restores the recorded PyPI files by SHA-256. A manual
branch run with publication disabled resolves current stable dependencies once
for all four images. Enable `publish` to update the GHCR tags after validation.
For a release predating the manifest, use the workflow at its original tag.

The workflow logs in with `GITHUB_TOKEN` and `packages: write`; no personal token
is required in CI. The image source label links the package to this repo.
The registry namespace follows the repository owner, including on forks.

After the first push, open **Packages → toolframe → Package settings** in the
organization and set visibility to **Public**. Public repository visibility does
not automatically make a new container package public. Confirm an anonymous pull
before sharing the quick start. Organization policies may restrict publication.

Local pushes require credentials with package write access. Use Docker's
password-stdin authentication or use the workflow. Keep credentials out of the
Dockerfile and build context. The allowlisted `.dockerignore` includes the uv
patch, staged release artifacts, health probe and runtime hardening script.

References: [GHCR](https://docs.github.com/en/packages/working-with-a-github-packages-registry/working-with-the-container-registry),
[uv source release](https://github.com/astral-sh/uv/releases/tag/0.13.13),
[Distroless](https://github.com/GoogleContainerTools/distroless), and
[Tini](https://github.com/krallin/tini).
