#!/usr/bin/env bash
# Configure macOS rootfs for headless launchd execution under ikernel:
# removes WindowServer (avoids 30s GPU-less crash loop) and registers dev.demo.runner.
set -euo pipefail

ROOT="${1:?usage: configure-headless-launchd.sh <macos_root>}"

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
    <string>/bin/bash</string>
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
    "ProgramArguments": ["/bin/bash", "/work/run.sh"],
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
