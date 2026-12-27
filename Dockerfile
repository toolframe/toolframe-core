# syntax=docker/dockerfile:1
FROM rust:1.100.1-slim-trixie@sha256:391b75c3f92c9be38199a8c5b93a4e05394f1b33e288aac99f327706f918a578 AS uv-builder
ARG TARGETARCH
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
COPY containers/verify-uv.py /tmp/verify-uv.py
RUN /out/uv --version && python3 /tmp/verify-uv.py /out/uv "$TARGETARCH"

FROM scratch AS container-uv
COPY --from=uv-builder /out/uv /uv
COPY --from=uv-builder /src/uv/LICENSE-APACHE /src/uv/LICENSE-MIT /licenses/

# CI can supply a verified first-party package index for this build step.
FROM scratch AS ci-dependency-index

FROM debian:trixie-slim@sha256:faa19aad47c2bab02ff384beff2e98af8a452d6a089015a639b502e123d48979 AS runtime
ARG TARGETARCH
ARG TOOLFRAME_VERSION=0.10.1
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
RUN --mount=type=bind,from=ci-dependency-index,target=/opt/toolframe-ci-index \
    if [ -d /opt/toolframe-ci-index/toolframe-sdk ]; then \
      export UV_INDEX=file:///opt/toolframe-ci-index UV_INDEX_STRATEGY=first-index; \
    fi \
    && test "$(toolframe --version)" = "toolframe ${TOOLFRAME_VERSION}" \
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
# Core uses ps to reconcile worker ownership. Copy ps's extra libraries under
# their SONAMEs. The complete libc6 package below supplies libc and its loader.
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

# Use the Debian runtime's signed packages for glibc and OpenSSL. Keep each
# library, loader and package inventory at the same revision.
WORKDIR /tmp
RUN set -eu; \
    apt-get update; \
    inventory=/opt/distroless-files/var/lib/dpkg/status.d; \
    for package in libc6 libssl3t64; do \
        version=$(dpkg-query -W -f='${Version}' "$package"); \
        apt-get download "$package=$version"; \
        dpkg-deb --extract "${package}"_*.deb /opt/distroless-files; \
        dpkg-query -s "$package" > "$inventory/$package"; \
        dpkg-query --control-show "$package" md5sums > "$inventory/$package.md5sums"; \
    done

FROM gcr.io/distroless/cc-debian13:nonroot@sha256:147226966a55b5d45e282d5c504872f2b0abcc2ef2a3a7eba44f8e175f872bdd AS distroless
ARG TOOLFRAME_VERSION=0.10.1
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
