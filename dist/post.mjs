// Guaranteed teardown scrubber for staged Apple SDKs and temporary signing/notary credentials.
import fs from "node:fs";
import os from "node:os";
import path from "node:path";

const FORBIDDEN = new Set([
  "/",
  "/tmp",
  "/private/tmp",
  "/var",
  "/usr",
  "/etc",
  "/home",
  "/Users",
  "/root",
  path.resolve(os.homedir()),
  ...(process.env.GITHUB_WORKSPACE ? [path.resolve(process.env.GITHUB_WORKSPACE)] : []),
]);

function isSafeToRemove(target) {
  if (!target || !path.isAbsolute(target)) return false;
  const resolved = path.resolve(target);
  if (FORBIDDEN.has(resolved)) return false;
  const parts = resolved.split(path.sep).filter(Boolean);
  return parts.length >= 2;
}

function scrubAll() {
  const raw = process.env.STATE_CLEANUP_PATHS || "";
  const paths = raw
    .split(/\r?\n/)
    .map((line) => line.trim())
    .filter(Boolean);

  if (paths.length === 0) {
    return;
  }

  for (const target of new Set(paths)) {
    if (!isSafeToRemove(target)) {
      console.log(`[macos-cross:post] Skipping unsafe cleanup path: ${target}`);
      continue;
    }
    try {
      if (fs.existsSync(target) || fs.lstatSync(target, { throwIfNoEntry: false })) {
        fs.rmSync(target, { recursive: true, force: true });
        console.log(`[macos-cross:post] Scrubbed ${target}`);
      }
    } catch (err) {
      console.log(`[macos-cross:post] Warning: could not remove ${target}: ${err.message}`);
    }
  }
}

scrubAll();
