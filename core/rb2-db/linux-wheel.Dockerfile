# syntax=docker/dockerfile:1
# The rb2-db wheel a Linux image installs, built from the rb2-db sdist for the platform asked for.
#
# `bin/build_agent_wheelhouse.py` runs it for the reference agent image, on a Mac as on CI:
#
#   uv build --sdist --package rb2-db --out-dir <sdist-dir>
#   docker buildx build --platform linux/amd64 -f core/rb2-db/linux-wheel.Dockerfile \
#     --output type=local,dest=<wheel-dir> <sdist-dir>
#
# A wheel built on the host is tagged for the host: macOS on a Mac, the runner's glibc on CI. This
# one is manylinux_2_28 whatever builds it, the tag the published rb2-db wheels carry. The build
# stage runs on the builder's own platform and cross-compiles with zig, so an arm64 Mac builds an
# amd64 wheel without emulation. The pins (Rust image, maturin, ziglang) match the zig cross-build
# of the release packages; move them together.
FROM --platform=$BUILDPLATFORM rust:1.100.1-bookworm@sha256:e8e9a26557403bec5a37ba8b0c3f57ec0992f984ade7dee820071ab418a86b85 AS build
COPY --from=ghcr.io/astral-sh/uv:0.13.9@sha256:d3b601f0c7b118bc1753febf7c41cc80981df678445e0254284eecf84db79a7d \
     /uv /uvx /usr/local/bin/
ARG TARGETARCH
SHELL ["/bin/bash", "-euo", "pipefail", "-c"]
RUN case "$TARGETARCH" in \
      amd64) arch=x86_64 ;; \
      arm64) arch=aarch64 ;; \
      *) echo "rb2-db has no Linux wheel for $TARGETARCH" >&2; exit 1 ;; \
    esac \
 && echo "$arch-unknown-linux-gnu" > /rust-target \
 && rustup target add "$(cat /rust-target)"
COPY rb2_db-*.tar.gz /tmp/
WORKDIR /src
# No `--locked`: the sdist carries the whole workspace's Cargo.lock under a workspace cut down to
# rb2-db, so cargo prunes the launcher's entries and `--locked` refuses the rewrite. Pruning only
# drops packages, so the last two lines stand in for it: they fail the build if any version kept
# is not the one locked.
RUN --mount=type=cache,id=rb2-db-cargo-registry,target=/usr/local/cargo/registry,sharing=locked \
    --mount=type=cache,id=rb2-db-target-${TARGETARCH},target=/cache/target \
    --mount=type=cache,id=rb2-db-uv,target=/root/.cache/uv \
    tar xzf /tmp/rb2_db-*.tar.gz --strip-components=1 \
 && cp Cargo.lock /tmp/Cargo.lock.sdist \
 && CARGO_TARGET_DIR=/cache/target uvx --from maturin==1.16.0 --with ziglang==0.15.2 \
      maturin build --release --zig --target "$(cat /rust-target)" \
      --compatibility manylinux_2_28 --out /out \
 && locked() { awk '/^name = /{name=$3} /^version = "/{print name, $3}' "$1" | sort; } \
 && comm -23 <(locked Cargo.lock) <(locked /tmp/Cargo.lock.sdist) | tee /tmp/moved && test ! -s /tmp/moved

FROM scratch
COPY --from=build /out/*.whl /
