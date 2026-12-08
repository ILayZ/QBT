#!/usr/bin/env bash
# Install and run the pinned standalone Kani release on Linux x86-64.
set -euo pipefail

root=$(cd -- "$(dirname -- "$0")/../.." && pwd)
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
version=0.68.0
toolchain=nightly-2026-08-21-x86_64-unknown-linux-gnu
sha256=32e2b484d73ede0bbf64a2cf0879c4259422497d8aec4ee67d448de9ae7843d3
archive="kani-$version-x86_64-unknown-linux-gnu.tar.gz"

curl --fail --silent --show-error --location --max-time 120 \
    --proto '=https' --proto-redir '=https' \
    "https://github.com/model-checking/kani/releases/download/kani-$version/$archive" \
    -o "$work/$archive"
printf '%s  %s\n' "$sha256" "$work/$archive" | sha256sum --strict --check -
tar -xzf "$work/$archive" -C "$work"
bundle="$work/kani-$version"
test "$(cat "$bundle/rust-toolchain-version")" = "$toolchain"
timeout --kill-after=5s 180s rustup toolchain install "$toolchain" --profile minimal --no-self-update

export PATH="$bundle/bin:$PATH"
cd -- "$root"
timeout --kill-after=5s 90s rustup run "$toolchain" "$bundle/bin/kani-driver" \
    -Z concrete-playback --concrete-playback=print verification/kani/order_stage.rs \
    | tee "$work/results.log"
# Require the explicit proof verdict as well as all reachability witnesses.
grep -Fxq 'VERIFICATION:- SUCCESSFUL' "$work/results.log"
grep -Fq '4 of 4 cover properties satisfied' "$work/results.log"
