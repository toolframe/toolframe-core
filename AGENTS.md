# Toolframe Core

## uv dependency policy

Treat uv strictly as an external dependency. Use only unmodified, official
prebuilt binaries from Astral. Pin container images by digest and verify
downloads against their published checksums. Never fork, patch, rebuild or
otherwise modify uv or any of its internal dependencies.

If uv causes CI to fail, leave the check failing. Report the uv version,
affected platforms, failing check and any advisory in the pull request.
Wait for an official upstream fix, then update the pin and rerun the full
checks. Continue fixing independent Core failures.

Keep all security checks and findings intact. Never weaken a gate, skip a
scan, suppress a finding or publish a blocked image.
