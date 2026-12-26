#!/usr/bin/env bash
# Reusable ARM64 Linux step: boots headless macOS launchd inside ikernel, runs a Darwin shell command
# (such as xcodebuild or swift test) in a real XPC/bootstrap session, streams progress, and exits with its exact status.
set -euo pipefail

ROOT=""
IKERNEL=""
TIMEOUT=1200
LOG_FILE=""

while [ "$#" -gt 0 ]; do
  case "$1" in
    --root) ROOT="$2"; shift 2 ;;
    --ikernel) IKERNEL="$2"; shift 2 ;;
    --timeout) TIMEOUT="$2"; shift 2 ;;
    --log) LOG_FILE="$2"; shift 2 ;;
    --) shift; break ;;
    *) break ;;
  esac
done

: "${ROOT:?--root is required}"
: "${IKERNEL:?--ikernel is required}"
if [ "$#" -eq 0 ]; then
  echo "usage: run-xcodebuild-linux.sh --root <dir> --ikernel <bin> [--timeout 1200] -- <command...>" >&2
  exit 2
fi

GUEST_LOG="$ROOT/work/run.log"
GUEST_RC="$ROOT/work/run.rc"
GUEST_SCRIPT="$ROOT/work/run.sh"
LAUNCHD_LOG="${LOG_FILE:-/tmp/ikernel-launchd.log}"

# Build properly quoted guest command line
CMD_STR=""
for arg in "$@"; do
  CMD_STR+=" $(printf '%q' "$arg")"
done

cat << EOF > "$GUEST_SCRIPT"
#!/bin/bash
exec > /work/run.log 2>&1
umask 0022
export DEVELOPER_DIR=/Applications/Xcode.app/Contents/Developer
export HOME=/var/root
export NSUnbufferedIO=YES
export PATH=/Applications/Xcode.app/Contents/Developer/Toolchains/XcodeDefault.xctoolchain/usr/bin:/Applications/Xcode.app/Contents/Developer/usr/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin
mkdir -p /var/root/Library/Caches /var/root/Library/Developer/Xcode
${CMD_STR}
rc=\$?
echo "\$rc" > /work/run.rc.tmp
mv /work/run.rc.tmp /work/run.rc
EOF
chmod +x "$GUEST_SCRIPT"

rm -f "$GUEST_LOG" "$GUEST_RC"

setsid "$IKERNEL" --root "$ROOT" --panel-port 0 /sbin/launchd > "$LAUNCHD_LOG" 2>&1 &
IK_PID=$!
cleanup() {
  kill -TERM -"$IK_PID" 2>/dev/null || true
  sleep 1
  kill -KILL -"$IK_PID" 2>/dev/null || true
}
trap cleanup EXIT

LAST_LINES=0
START_TS="$(date +%s)"
while true; do
  NOW="$(date +%s)"
  ELAPSED=$((NOW - START_TS))

  if [ -f "$GUEST_LOG" ]; then
    CUR_LINES="$(wc -l < "$GUEST_LOG" || echo 0)"
    if [ "$CUR_LINES" -gt "$LAST_LINES" ]; then
      sed -n "$((LAST_LINES + 1)),${CUR_LINES}p" "$GUEST_LOG"
      LAST_LINES="$CUR_LINES"
    fi
  fi

  if [ -f "$GUEST_RC" ]; then
    if [ -f "$GUEST_LOG" ]; then
      CUR_LINES="$(wc -l < "$GUEST_LOG" || echo 0)"
      if [ "$CUR_LINES" -gt "$LAST_LINES" ]; then
        sed -n "$((LAST_LINES + 1)),${CUR_LINES}p" "$GUEST_LOG"
      fi
    fi
    RC="$(cat "$GUEST_RC")"
    echo "[run-xcodebuild-linux] finished in ${ELAPSED}s with exit code ${RC}"
    exit "$RC"
  fi

  if ! kill -0 "$IK_PID" 2>/dev/null; then
    echo "[run-xcodebuild-linux] ERROR: ikernel exited unexpectedly after ${ELAPSED}s" >&2
    tail -n 40 "$LAUNCHD_LOG" >&2 || true
    exit 1
  fi

  if [ "$ELAPSED" -ge "$TIMEOUT" ]; then
    echo "[run-xcodebuild-linux] ERROR: timed out after ${TIMEOUT}s" >&2
    tail -n 40 "$LAUNCHD_LOG" >&2 || true
    exit 124
  fi

  sleep 2
done
