#!/usr/bin/env bash
# Enable transparent guest networking (DNS + TLS) inside headless macOS under iDroid:
# 1. Compiles iDroid's macOS idroid-dns daemon natively inside ikernel using Xcode's clang.
# 2. Registers dev.idroid.dns via `fwprep job` (takes over com.apple.dnssd.service for
#    Network.framework/URLSession and serves 127.0.0.1:53 + configd en0 DNS for mDNSResponder/libc).
# 3. Re-applies headless launchd configuration (removes WindowServer, keeps dev.demo.runner).
# 4. Syncs the Linux host's CA bundle into /private/etc/ssl/idroid-host-ca.pem for curl/git/python/ruby.
set -euo pipefail

WORK="${1:?usage: setup-guest-network.sh <work_dir>}"
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
ROOT="$WORK/root"
IKERNEL="$WORK/build-ikernel/ikernel"
FWPREP="$WORK/fwprep"
DNS_SRC_DIR="$WORK/guest-dns"

if [ ! -f "$DNS_SRC_DIR/idroid-dns.c" ]; then
  echo "[setup-guest-network] warning: $DNS_SRC_DIR/idroid-dns.c not found; skipping idroid-dns build" >&2
  exit 0
fi

echo "[setup-guest-network] 1/3 building macOS /usr/libexec/idroid-dns inside ikernel..."
mkdir -p "$ROOT/work/guest-dns" "$ROOT/usr/libexec"
cp -f "$DNS_SRC_DIR/idroid-dns.c" "$DNS_SRC_DIR/idroid-dns.entitlements" "$ROOT/work/guest-dns/"

"$IKERNEL" --root "$ROOT" --panel-port 0 /bin/sh -c '
set -e
export DEVELOPER_DIR=/Applications/Xcode.app/Contents/Developer
export HOME=/var/root
/usr/bin/xcrun --sdk macosx clang -arch arm64 -mmacosx-version-min=15.0 -O1 -Wall -fblocks \
  -framework CoreFoundation -framework SystemConfiguration \
  /work/guest-dns/idroid-dns.c -o /work/guest-dns/idroid-dns
chmod 755 /work/guest-dns/idroid-dns
/usr/bin/codesign -f -s - --entitlements /work/guest-dns/idroid-dns.entitlements /work/guest-dns/idroid-dns || true
/usr/bin/file /work/guest-dns/idroid-dns
'
cp -f "$ROOT/work/guest-dns/idroid-dns" "$ROOT/usr/libexec/idroid-dns"
chmod 755 "$ROOT/usr/libexec/idroid-dns"
rm -rf "$ROOT/work/guest-dns"

echo "[setup-guest-network] 2/3 registering dev.idroid.dns via fwprep job..."
if [ -x "$FWPREP" ]; then
  "$FWPREP" job -root "$ROOT"
else
  echo "[setup-guest-network] warning: $FWPREP not executable; cannot register dev.idroid.dns" >&2
  exit 1
fi

# Re-apply headless launchd setup (fwprep job refreshes launchd.plist from .orig)
"$SCRIPT_DIR/configure-headless-launchd.sh" "$ROOT"

echo "[setup-guest-network] 3/3 syncing Linux host CA certificates into macOS guest..."
mkdir -p "$ROOT/private/etc/ssl"
for ca in /etc/ssl/certs/ca-certificates.crt /etc/pki/tls/certs/ca-bundle.crt; do
  if [ -f "$ca" ]; then
    cp -f "$ca" "$ROOT/private/etc/ssl/idroid-host-ca.pem"
    chmod 644 "$ROOT/private/etc/ssl/idroid-host-ca.pem"
    if [ ! -s "$ROOT/private/etc/ssl/cert.pem" ]; then
      cp -f "$ca" "$ROOT/private/etc/ssl/cert.pem"
      chmod 644 "$ROOT/private/etc/ssl/cert.pem"
    fi
    break
  fi
done

echo "[setup-guest-network] guest DNS + TLS networking configured."
