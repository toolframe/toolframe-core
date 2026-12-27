# Validated build artifacts

Core CI produces one `validated-release` Actions artifact. It contains the
candidate Core wheel and sdist, four native launcher wheels and executable
archives, the Intel companion, the selected PyPI wheels and sdists, and the
manifests, checksums and test reports for those files.

## Promotion rules

| Consumer | Eligible validation source |
| --- | --- |
| PR source update | Complete fresh validation |
| Main CI | Successful CI for this commit or the merged same-repository PR, with the same current dependency selection |
| Manual release | Successful main CI for the exact tag commit and its frozen dependency selection |

Quality checks always run first. The latest eligible source run must have finished
successfully; an older successful run cannot conceal a newer failure, cancellation
or running validation. Only `ci.yml` runs from this repository are eligible.
PR promotion additionally checks the merged PR, its source repository and head,
and the tested merge commit's parents. Fork PRs receive fresh main validation.

The consumer requires an identical full Git tree and matching Core and launcher
versions. Main also resolves current compatible releases and compares the
SHA-256 of `selection.json` with the bundle. A squash merge can preserve the
source tree. A new compatible PyPI selection still triggers fresh validation.

The resolver downloads by artifact ID and checks GitHub's archive SHA-256 before
extracting regular files into a temporary directory. Unsafe paths, links,
duplicate archive members and oversized bundles are rejected. It then verifies
the producer against GitHub run/commit metadata and checks the complete file
inventory, release checksums, expected platforms and installed-executable evidence.
See GitHub's [artifact API](https://docs.github.com/en/rest/actions/artifacts)
and [workflow-run API](https://docs.github.com/en/rest/actions/workflow-runs).

## Evidence and retention

`candidate.json` identifies the source tree, version, producer commit, run and
attempt, and any preceding promotion. It records each file's size and SHA-256
and the SHA-256 of `dependency-selection/selection.json`. The latter manifest
identifies the public wheel and sdist for every selected dependency. Python and
PostgreSQL evidence must match both this manifest and the candidate Core wheel.
Sealing verifies the wheel, sdist and version constraints against the manifest.
Each Python group reports the full pytest collection, executed node IDs,
test phases and JUnit results. All groups must agree on the collection,
source commit, dependency selection, wheel and sdist. The executed sets
must be disjoint and cover every collected ID exactly once. A missing group,
failed test or unexpected skip prevents sealing. Each allowed skip must match
its recorded PostgreSQL reason and appear as a pass in the PostgreSQL report.
All selected PostgreSQL tests must pass.
Sealing and verification derive the expected node IDs from the Python groups'
shared collection and the four files selected by the PostgreSQL job. The report
must include each ID exactly once and its totals must match the test results.

`python-validation/pytest.xml` combines the group reports. The bundle also
retains the group inputs to this summary so verification can recompute it
before promotion. The macOS ARM64 launcher supplies `macos.json` for its
additional platform checks. Verification requires the complete passing list
for the same clean commit, Core wheel and dependency selection.

Each native target reports the actual host and active template workers' wheel
hashes. The retained-application probe records the original worker environment
ID, lock hash and SDK version and wheel hash after upgrade.
Promotions preserve the original reports and binaries and record the new producer.

Each stage uploads its own `validated-release` bundle with a 30-day retention.
Later stages therefore do not depend on all previous copies remaining available.
Individual fresh-build artifacts retain their existing retention periods.

No eligible retained bundle, an integrity mismatch, or an API/download failure
selects the complete Python, PostgreSQL and native validation workflow. The final
gate accepts only successful verified reuse or successful completion of every
fresh check and bundle creation. Set `rebuild` or rerun all jobs to force fresh
validation. On its first attempt a release uses the verified main selection for
the tag commit when available. Otherwise it freezes a new selection and tests it
in full. Before validation or publication it saves the manifest in the immutable
`release-selection` Actions artifact for 30 days. Later attempts in the same run
restore the original PyPI files by hash and rerun validation when required. If
validation already produced artifacts and the manifest has since disappeared,
publication stops. Rerunning only failed upload jobs can use the sealed bundle
already in the run.

## Publication consumers

Publication remains an explicit manual operation on the exact version tag.
Core, launcher, GitHub Release and container jobs download the bundle from their
own publication run. Before staging any files, they verify its identity, hashes
and producer run. Core receives its wheel and sdist, and the launcher receives
all four native wheels. The GitHub Release publishes the native assets and
attested `dependency-selection.json`. The public native download checks and
standalone container rebuilds can use that manifest to verify the exact
published first-party files. See [CI checks](ci.md#published-dependency-selection)
for the restore command.

The Intel companion still uses the same versioned Core Release URL and bytes.
Native wheel/archive executable identity and installed-wheel acceptance remain
requirements of the original validation. Container images and their security
checks still run during publication; the reused inputs are the native executables.

For a failed publication, retain `validated-release` from that run and inspect its
provenance and checksums. Recover only the failed destination using those bytes.
PyPI distributions are immutable: do not rebuild and blindly re-upload an already
partially published version. See [releasing](releasing.md) for publication order.
