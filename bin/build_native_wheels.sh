#!/usr/bin/env bash
# Cloud Build's Linux worker cross-compiles the four Linux abi3 targets. Apple builds use the macOS SDK.
set -euo pipefail
out=${1:?output directory}
mkdir -p "$out"
targets=()
for arch in x86_64 aarch64; do
  targets+=("$arch-unknown-linux-gnu" "$arch-unknown-linux-musl")
done
rustup target add "${targets[@]}"

build_wheel() {
  local target=$1 compatibility=pypi
  case "$target" in
    *-gnu) compatibility=manylinux_2_28 ;;
    *-musl) compatibility=musllinux_1_2 ;;
  esac
  maturin build --manifest-path core/rb2-db/Cargo.toml --release --locked --zig \
    --target "$target" --compatibility "$compatibility" --out "$out"
}

# Cargo serializes writes to a target directory. Give each parallel build its own.
pids=()
for target in "${targets[@]}"; do
  CARGO_TARGET_DIR="$PWD/target/$target" CARGO_BUILD_JOBS=3 build_wheel "$target" &
  pids+=("$!")
done
result=0
for pid in "${pids[@]}"; do wait "$pid" || result=1; done
exit "$result"
