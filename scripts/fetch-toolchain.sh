#!/usr/bin/env bash
# Fetch and stage trimmed Xcode + SDKs + first-launch PrivateFrameworks into macOS rootfs.
# Supports three modes:
#   TOOLCHAIN_MODE=release (default): streams GitHub Release asset directly into $ROOT (zero extra disk).
#   TOOLCHAIN_MODE=url: streams a direct HTTPS .tar.zst archive ($TOOLCHAIN_URL) into $ROOT.
#   TOOLCHAIN_MODE=xcfetch: uses lbr77/xcfetch + saagarjha/unxip to pull official Xcode.xip from Apple CDN.
set -euo pipefail

ROOT="${1:?usage: fetch-toolchain.sh <macos_root> <ikernel_bin>}"
IKERNEL="${2:?usage: fetch-toolchain.sh <macos_root> <ikernel_bin>}"
TOOLCHAIN_MODE="${TOOLCHAIN_MODE:-release}"
TOOLCHAIN_REPO="${TOOLCHAIN_REPO:-${GITHUB_REPOSITORY:-owngoal-dev/xcodebuild-linux-action-arm64}}"
TOOLCHAIN_TAG="${TOOLCHAIN_TAG:-toolchain-xcode-27.3}"
TOOLCHAIN_ASSET="${TOOLCHAIN_ASSET:-xcode-27.3-trimmed.tar.zst}"
TOOLCHAIN_EXTRAS_ASSET="${TOOLCHAIN_EXTRAS_ASSET-xcode-27.3-metal.tar.zst}"

primary_sha="${TOOLCHAIN_SHA256:-}"
extras_sha="${TOOLCHAIN_EXTRAS_SHA256:-}"
for digest in "$primary_sha" "$extras_sha"; do
  if [[ -n "$digest" && ! "$digest" =~ ^[0-9A-Fa-f]{64}$ ]]; then
    echo "Expected 64 hexadecimal digits for toolchain SHA-256" >&2
    exit 2
  fi
done
if [[ -n "$extras_sha" && ( "$TOOLCHAIN_MODE" != release || -z "$TOOLCHAIN_EXTRAS_ASSET" ) ]]; then
  echo "toolchain-extras-sha256 requires a release extras asset" >&2
  exit 2
fi
if [[ -n "$primary_sha" && "$TOOLCHAIN_MODE" == xcfetch ]]; then
  echo "toolchain-sha256 requires release or url mode" >&2
  exit 2
fi

# Keep the zero-disk streaming path unless the caller pins this archive.
stage_archive() (
  local expected="$1" archive
  shift
  if [[ -z "$expected" ]]; then
    "$@" | zstd -d -T0 | tar -xf - -C "$ROOT"
    return
  fi
  local cache="${TOOLCHAIN_CACHE_DIR:-}" cached
  if [[ -n "$cache" ]]; then
    umask 077
    mkdir -p "$cache"
    cached="$cache/$expected.tar.zst"
    if [[ -f "$cached" && ! -L "$cached" ]] && printf '%s  %s\n' "$expected" "$cached" | sha256sum --check -; then
      zstd -d -T0 < "$cached" | tar -xf - -C "$ROOT"
      return
    fi
    archive="$(mktemp "$cache/.download.XXXXXXXX")"
  else
    archive="$(mktemp)"
  fi
  trap 'rm -f -- "$archive"' EXIT
  "$@" > "$archive"
  printf '%s  %s\n' "$expected" "$archive" | sha256sum --check -
  if [[ -n "$cache" ]]; then
    mv -f -- "$archive" "$cached"
    trap - EXIT
    archive="$cached"
  fi
  zstd -d -T0 < "$archive" | tar -xf - -C "$ROOT"
)

if [ "$TOOLCHAIN_MODE" = "release" ]; then
  echo "[fetch-toolchain] staging ${TOOLCHAIN_ASSET} from ${TOOLCHAIN_REPO}@${TOOLCHAIN_TAG}..."
  stage_archive "$primary_sha" gh release download "$TOOLCHAIN_TAG" \
    --repo "$TOOLCHAIN_REPO" --pattern "$TOOLCHAIN_ASSET" --output -
  if [ -n "$TOOLCHAIN_EXTRAS_ASSET" ]; then
    echo "[fetch-toolchain] staging companion extras ${TOOLCHAIN_EXTRAS_ASSET}..."
    stage_archive "$extras_sha" gh release download "$TOOLCHAIN_TAG" \
      --repo "$TOOLCHAIN_REPO" --pattern "$TOOLCHAIN_EXTRAS_ASSET" --output -
  fi
elif [ "$TOOLCHAIN_MODE" = "url" ]; then
  : "${TOOLCHAIN_URL:?set TOOLCHAIN_URL when TOOLCHAIN_MODE=url}"
  stage_archive "$primary_sha" curl -fsSL "$TOOLCHAIN_URL"
elif [ "$TOOLCHAIN_MODE" = "xcfetch" ]; then
  : "${XCFETCH_COOKIES_B64:?set XCFETCH_COOKIES_B64 when TOOLCHAIN_MODE=xcfetch}"
  : "${XCODE_VERSION:=Xcode 27.3}"
  (
    umask 077
    work="$(mktemp -d)"
    trap 'rm -rf -- "$work"' EXIT
    mkdir -p "$work/home/.config/xcfetch"
    printf '%s' "$XCFETCH_COOKIES_B64" | base64 -d > "$work/home/.config/xcfetch/cookies.json"
    unset XCFETCH_COOKIES_B64
    GOBIN="$work/bin" go install github.com/lbr77/xcfetch@latest
    HOME="$work/home" XDG_CONFIG_HOME="$work/home/.config" "$work/bin/xcfetch" xcode download "$XCODE_VERSION" --out "$work"
    rm -f "$work/home/.config/xcfetch/cookies.json"
    XIP="$(find "$work" -maxdepth 1 -name '*.xip' -print -quit)"
    test -n "$XIP"
    git clone --depth 1 https://github.com/saagarjha/unxip "$work/unxip"
    (cd "$work/unxip" && go build -o "$work/unxip-bin" .)
    (cd "$ROOT/Applications" && "$work/unxip-bin" "$XIP")
  )
  unset XCFETCH_COOKIES_B64
else
  echo "error: unknown TOOLCHAIN_MODE=$TOOLCHAIN_MODE" >&2
  exit 2
fi

mkdir -p "$ROOT/private/var/db" "$ROOT/Library/Preferences" "$ROOT/var/root/Library/Preferences"
ln -sfn /Applications/Xcode.app/Contents/Developer "$ROOT/private/var/db/xcode_select_link"

if [ -d "$ROOT/Applications/Xcode.app/Contents/Developer/Toolchains/Metal.xctoolchain/usr/bin" ]; then
  XCODE_TC="$ROOT/Applications/Xcode.app/Contents/Developer/Toolchains/XcodeDefault.xctoolchain/usr"
  ln -sfn ../../Metal.xctoolchain/usr/metal "$XCODE_TC/metal"
  for tool in "$ROOT/Applications/Xcode.app/Contents/Developer/Toolchains/Metal.xctoolchain/usr/bin"/*; do
    base="$(basename "$tool")"
    ln -sfn "../../../Metal.xctoolchain/usr/bin/$base" "$XCODE_TC/bin/$base"
  done
fi

echo "[fetch-toolchain] accepting Xcode license and verifying toolchain inside ikernel..."
"$IKERNEL" --root "$ROOT" --panel-port 0 /bin/sh -c '
set -e
export DEVELOPER_DIR=/Applications/Xcode.app/Contents/Developer
export HOME=/var/root
/Applications/Xcode.app/Contents/Developer/usr/bin/xcodebuild -license accept || true
/Applications/Xcode.app/Contents/Developer/Toolchains/XcodeDefault.xctoolchain/usr/bin/clang --version | head -n 2
/Applications/Xcode.app/Contents/Developer/Toolchains/XcodeDefault.xctoolchain/usr/bin/swiftc --version | head -n 2
echo "iPhoneOS SDK: $(/usr/bin/xcrun --sdk iphoneos --show-sdk-version)"
/Applications/Xcode.app/Contents/Developer/Toolchains/XcodeDefault.xctoolchain/usr/bin/metal --version 2>&1 | head -n 2 || true
/Applications/Xcode.app/Contents/Developer/usr/bin/xcodebuild -version
'
