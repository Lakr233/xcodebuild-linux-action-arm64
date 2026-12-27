#!/usr/bin/env bash
# Run from a Swift package root with a compatible caller-provided Swift toolchain on PATH.
set -euo pipefail
: "${PRODUCT:?set the executable target name}" "${ARM64_SDK:?Swift SDK ID}" "${X64_SDK:?Swift SDK ID}"
repo="$(cd "$(dirname "$0")/../.." && pwd)"
for arch in arm64 x86_64; do
  sdk="$ARM64_SDK"
  if [[ "$arch" == x86_64 ]]; then sdk="$X64_SDK"; fi
  args=(--swift-sdk "$sdk" --scratch-path ".build/cross-$arch" -c release)
  swift build "${args[@]}" --product "$PRODUCT"
  bin="$(swift build "${args[@]}" --show-bin-path)"
  (cd "$repo" && python3 -m cross_macos verify "$bin/$PRODUCT" --arches "$arch")
done
