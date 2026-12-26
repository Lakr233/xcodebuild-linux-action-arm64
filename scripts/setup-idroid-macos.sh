#!/usr/bin/env bash
# Build tiann/iDroid (ikernel + headless-patched fwprep), fetch macOS 27.2.1 firmware from Apple CDN,
# unpack a pruned headless macOS rootfs, and configure headless launchd.
set -euo pipefail

WORK="${1:?usage: setup-idroid-macos.sh <work_dir>}"
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"

mkdir -p "$WORK"
IDROID_DIR="$WORK/iDroid"
BUILD_DIR="$WORK/build-ikernel"
FW_DIR="$WORK/firmware"
ROOT="$WORK/root"

echo "[setup-idroid] 1/4 cloning tiann/iDroid..."
if [ ! -d "$IDROID_DIR/.git" ]; then
  git clone --depth 1 https://github.com/tiann/iDroid.git "$IDROID_DIR"
fi

echo "[setup-idroid] 2/4 building ikernel + headless-patched fwprep..."
cmake -S "$IDROID_DIR" -B "$BUILD_DIR" -G Ninja -DCMAKE_BUILD_TYPE=RelWithDebInfo
cmake --build "$BUILD_DIR" -j"$(nproc)"
ls -lh "$BUILD_DIR/ikernel"

python3 "$REPO_DIR/patches/fwprep-headless-macos.py" "$IDROID_DIR/tools/fwprep/install.go"

# Ensure Go >= 1.26 for fwprep
GO_BIN="$(command -v go || true)"
NEED_GO=1
if [ -n "$GO_BIN" ]; then
  GO_MINOR="$("$GO_BIN" version | sed -E 's/.*go1\.([0-9]+).*/\1/' || echo 0)"
  if [ "${GO_MINOR:-0}" -ge 26 ] 2>/dev/null; then
    NEED_GO=0
  fi
fi
if [ "$NEED_GO" = "1" ]; then
  if [ ! -x "$WORK/go/bin/go" ]; then
    GO_VER="$(curl -sSL 'https://go.dev/VERSION?m=text' | head -n1)"
    echo "[setup-idroid] downloading ${GO_VER} linux-arm64..."
    curl -sSL "https://go.dev/dl/${GO_VER}.linux-arm64.tar.gz" | tar -xz -C "$WORK"
  fi
  export PATH="$WORK/go/bin:$PATH"
fi
go version
(cd "$IDROID_DIR/tools/fwprep" && CGO_ENABLED=1 ./with-apfs.sh build -trimpath -o "$WORK/fwprep" .)
ls -lh "$WORK/fwprep"

echo "[setup-idroid] 3/4 fetching macOS 27.2.1 IPSW members from Apple CDN..."
python3 "$SCRIPT_DIR/fetch-macos-firmware.py" --out "$FW_DIR"
df -h "$WORK"

echo "[setup-idroid] 4/4 running fwprep install (IDROID_HEADLESS_MACOS=1)..."
mkdir -p "$ROOT"
IDROID_HEADLESS_MACOS=1 "$WORK/fwprep" install \
  -firmware "$FW_DIR" \
  -root "$ROOT" \
  -ikernel "$BUILD_DIR/ikernel" \
  -device MacBookAir10,1

rm -rf "$FW_DIR" "$IDROID_DIR" "$WORK/go" "$ROOT/System/Library/Templates"
du -sh "$ROOT"
df -h "$WORK"

# Configure headless launchd: disable WindowServer and register reusable one-shot runner daemon
rm -f "$ROOT/System/Library/LaunchDaemons/com.apple.WindowServer.plist"
cat << 'EOF' > "$ROOT/System/Library/LaunchDaemons/dev.demo.runner.plist"
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>dev.demo.runner</string>
  <key>ProgramArguments</key>
  <array>
    <string>/bin/sh</string>
    <string>/work/run.sh</string>
  </array>
  <key>RunAtLoad</key>
  <true/>
  <key>UserName</key>
  <string>root</string>
  <key>ProcessType</key>
  <string>Background</string>
</dict>
</plist>
EOF
chmod 444 "$ROOT/System/Library/LaunchDaemons/dev.demo.runner.plist"

chmod u+w "$ROOT/System/Library/xpc/launchd.plist"
python3 - "$ROOT/System/Library/xpc/launchd.plist" << 'EOF'
import plistlib, sys
p = sys.argv[1]
with open(p, "rb") as f:
    d = plistlib.load(f)
ld = d.get("LaunchDaemons", {})
for k in list(ld.keys()):
    if "WindowServer" in k:
        del ld[k]
ld["/System/Library/LaunchDaemons/dev.demo.runner.plist"] = {
    "Label": "dev.demo.runner",
    "ProgramArguments": ["/bin/sh", "/work/run.sh"],
    "RunAtLoad": True,
    "UserName": "root",
    "ProcessType": "Background",
}
d["LaunchDaemons"] = ld
d.pop("SystemLibraryTreeState", None)
with open(p, "wb") as f:
    plistlib.dump(d, f, fmt=plistlib.FMT_BINARY)
EOF
chmod 444 "$ROOT/System/Library/xpc/launchd.plist"

mkdir -p "$ROOT/work" "$ROOT/private/tmp"
echo "[setup-idroid] verifying macOS guest sw_vers + uname..."
"$BUILD_DIR/ikernel" --root "$ROOT" --panel-port 0 /usr/bin/sw_vers
"$BUILD_DIR/ikernel" --root "$ROOT" --panel-port 0 /usr/bin/uname -a
