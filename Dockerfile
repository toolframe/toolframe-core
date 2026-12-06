# syntax=docker/dockerfile:1
FROM rust:1.100.0-slim-trixie@sha256:24516ae4487ab804e3db145c93f7240e58e225587ab9b7c62ea31a218727bf67 AS uv-builder
RUN apt-get update \
    && apt-get install -y --no-install-recommends build-essential cmake git pkg-config python3 \
    && rm -rf /var/lib/apt/lists/*
RUN --mount=type=cache,target=/usr/local/cargo/registry \
    cargo install --locked --version 0.7.8 cargo-auditable

# uv 0.13.13, with the reqsign upgrade required for rsa 0.10.0.
ADD --checksum=sha256:ec4663f2ec231ceac1d119093a5250d3652d7ae274b66f6e4231304f844b440b \
    https://codeload.github.com/astral-sh/uv/tar.gz/f213d1e48907decaf429002021f5f8a0c282c074 /tmp/uv.tar.gz
WORKDIR /src/uv
RUN tar -xzf /tmp/uv.tar.gz --strip-components=1
COPY containers/uv-rsa.patch /tmp/uv-rsa.patch
RUN git apply /tmp/uv-rsa.patch
ENV CARGO_PROFILE_RELEASE_LTO=false \
    CARGO_PROFILE_RELEASE_CODEGEN_UNITS=16
RUN --mount=type=cache,target=/usr/local/cargo/registry \
    cargo auditable build --locked --release --package uv --bin uv \
    && install -D -m 0755 target/release/uv /out/uv \
    && cargo test --locked --release --package uv-auth --lib credentials::tests \
    && rm -rf target
RUN /out/uv --version \
    && objcopy --dump-section .dep-v0=/tmp/uv-inventory /out/uv /tmp/inspected-uv \
    && python3 - <<'PY'
import json
import zlib
from pathlib import Path

packages = json.loads(zlib.decompress(Path("/tmp/uv-inventory").read_bytes()))["packages"]
for name, expected in {"uv": "0.13.13", "rsa": "0.10.0"}.items():
    versions = {package["version"] for package in packages if package["name"] == name}
    if versions != {expected}:
        raise SystemExit(f"Expected {name} {expected} in the binary, found {sorted(versions)}")
    print(f"Verified {name} {expected}")
PY

FROM scratch AS container-uv
COPY --from=uv-builder /out/uv /uv
COPY --from=uv-builder /src/uv/LICENSE-APACHE /src/uv/LICENSE-MIT /licenses/

FROM debian:trixie-slim@sha256:8aa5a7bf5a1955bddbe7d74fcdd0b91ab30e74362a8b73af672b0481b35b44a0 AS runtime
ARG TARGETARCH
ARG TOOLFRAME_VERSION=0.8.5
ARG TOOLFRAME_REVISION
LABEL org.opencontainers.image.source="https://github.com/toolframe/toolframe-core" \
      org.opencontainers.image.title="Toolframe" \
      org.opencontainers.image.description="Persistent control host for Python plugins" \
      org.opencontainers.image.licenses="Apache-2.0 AND MIT" \
      org.opencontainers.image.version="${TOOLFRAME_VERSION}" \
      org.opencontainers.image.revision="${TOOLFRAME_REVISION}"
RUN apt-get update \
    && apt-get upgrade -y --no-install-recommends \
    && apt-get install -y --no-install-recommends ca-certificates git libstdc++6 procps tini \
    && rm -rf /var/lib/apt/lists/* \
    && find /usr -xdev -type f -perm /6000 -exec chmod a-s '{}' + \
    && groupadd --gid 65532 nonroot \
    && useradd --uid 65532 --gid 65532 --create-home --home-dir /home/nonroot nonroot \
    && install -d -o 65532 -g 65532 /data /opt/toolframe
COPY --from=container-uv --chmod=0755 /uv /usr/local/bin/uv
COPY --from=container-uv /licenses/ /usr/share/doc/uv/
# prepare-container.py verifies the release checksums before staging these files.
COPY build/container/${TARGETARCH}/toolframe /usr/local/bin/toolframe
COPY build/container/${TARGETARCH}/LICENSE build/container/${TARGETARCH}/NOTICE /usr/share/doc/toolframe/
COPY --chown=65532:65532 build/container/wheels/ /opt/toolframe/wheels/
COPY scripts/container-healthcheck.py /usr/local/lib/toolframe/healthcheck.py
COPY scripts/harden-container.py /usr/local/lib/toolframe/harden.py
ENV HOME=/home/nonroot \
    TOOLFRAME_UV=/usr/local/bin/uv \
    TOOLFRAME_RUNTIME_ROOT=/opt/toolframe/runtime \
    TOOLFRAME_WHEELHOUSE=/opt/toolframe/wheels \
    UV_PYTHON_INSTALL_DIR=/opt/toolframe/python \
    UV_CACHE_DIR=/data/.toolframe/uv-cache \
    UV_LINK_MODE=copy \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1
USER 65532:65532
WORKDIR /data
# --help prepares Core without creating an application, keys or management tokens.
# Keep the same absolute Python and venv paths in both final images.
RUN test "$(toolframe --version)" = "toolframe ${TOOLFRAME_VERSION}" \
    && UV_CACHE_DIR=/tmp/uv-build-cache toolframe --help > /dev/null \
    && ln -s "$(uv python find --managed-python 3.14.7)" /opt/toolframe/python3 \
    && UV_CACHE_DIR=/tmp/uv-build-cache uv cache clean \
    && /opt/toolframe/python3 /usr/local/lib/toolframe/harden.py
VOLUME ["/data"]
EXPOSE 9876
STOPSIGNAL SIGTERM
HEALTHCHECK --interval=30s --timeout=5s --start-period=60s \
    CMD ["/opt/toolframe/python3", "/usr/local/lib/toolframe/healthcheck.py"]
ENTRYPOINT ["/usr/bin/tini", "--", "/usr/local/bin/toolframe", "--home", "/data"]
CMD ["serve", "--host", "0.0.0.0"]

FROM runtime AS distroless-dependencies
USER root
# Core uses ps to reconcile worker ownership. Retain the final base's libc and
# loader, and copy only ps's additional shared libraries under their SONAMEs.
# Include dpkg status fragments so scanners can identify these copied components.
WORKDIR /opt/distroless-files
RUN mkdir -p var/lib/dpkg/status.d \
    && ldd /usr/bin/ps | awk '/=> \// { print $3 }' | while read -r library; do \
         case "$library" in */libc.so.*|*/libm.so.*) continue ;; esac; \
         directory=$(dirname "$(readlink -f "$library")"); \
         install -D "$library" ".$directory/$(basename "$library")"; \
         package=$(dpkg-query -S "$(readlink -f "$library")") || exit 1; \
         package=${package%%:*}; \
         dpkg-query -s "$package" > "var/lib/dpkg/status.d/$package" || exit 1; \
       done \
    && dpkg-query -s procps > var/lib/dpkg/status.d/procps \
    && dpkg-query -s tini > var/lib/dpkg/status.d/tini

# Distroless ships libssl3t64. Use the same Debian security update as runtime,
# including its engines, documentation and package checksums.
WORKDIR /tmp
RUN apt-get update \
    && apt-get download "libssl3t64=$(dpkg-query -W -f='${Version}' libssl3t64)" \
    && dpkg-deb --extract libssl3t64_*.deb /opt/distroless-files \
    && cd /opt/distroless-files/var/lib/dpkg/status.d \
    && dpkg-query -s libssl3t64 > libssl3t64 \
    && dpkg-query --control-show libssl3t64 md5sums > libssl3t64.md5sums

FROM gcr.io/distroless/cc-debian13:nonroot@sha256:29ee70762214fe8190cea04ef1c0a84a8365879e047ce8f911ae5a5ab2355fa2 AS distroless
ARG TOOLFRAME_VERSION=0.8.5
ARG TOOLFRAME_REVISION
LABEL org.opencontainers.image.source="https://github.com/toolframe/toolframe-core" \
      org.opencontainers.image.title="Toolframe (Distroless)" \
      org.opencontainers.image.description="Persistent control host for Python plugins, without a system shell" \
      org.opencontainers.image.licenses="Apache-2.0 AND MIT" \
      org.opencontainers.image.version="${TOOLFRAME_VERSION}" \
      org.opencontainers.image.revision="${TOOLFRAME_REVISION}"
COPY --from=runtime /usr/local/bin/toolframe /usr/local/bin/uv /usr/local/bin/
COPY --from=runtime /usr/bin/tini /usr/bin/tini
COPY --from=runtime /usr/bin/ps /usr/bin/ps
COPY --from=distroless-dependencies /opt/distroless-files/ /
COPY --from=runtime /usr/share/doc/ /usr/share/doc/
COPY --from=runtime /usr/local/lib/toolframe/ /usr/local/lib/toolframe/
COPY --from=runtime --chown=65532:65532 /opt/toolframe/ /opt/toolframe/
COPY --from=runtime --chown=65532:65532 /home/nonroot/ /home/nonroot/
COPY --from=runtime --chown=65532:65532 /data/ /data/
ENV HOME=/home/nonroot \
    TOOLFRAME_UV=/usr/local/bin/uv \
    TOOLFRAME_RUNTIME_ROOT=/opt/toolframe/runtime \
    TOOLFRAME_WHEELHOUSE=/opt/toolframe/wheels \
    UV_PYTHON_INSTALL_DIR=/opt/toolframe/python \
    UV_CACHE_DIR=/data/.toolframe/uv-cache \
    UV_LINK_MODE=copy \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1
USER 65532:65532
WORKDIR /data
VOLUME ["/data"]
EXPOSE 9876
STOPSIGNAL SIGTERM
HEALTHCHECK --interval=30s --timeout=5s --start-period=60s \
    CMD ["/opt/toolframe/python3", "/usr/local/lib/toolframe/healthcheck.py"]
ENTRYPOINT ["/usr/bin/tini", "--", "/usr/local/bin/toolframe", "--home", "/data"]
CMD ["serve", "--host", "0.0.0.0"]

# The default build target is the Debian image.
FROM runtime AS standard
