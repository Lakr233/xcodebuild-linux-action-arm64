// Clean-room zero-dependency Node ESM helper for invoking cross_macos Python CLI.
import { spawnSync } from "node:child_process";
import path from "node:path";
import { fileURLToPath } from "node:url";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
export const REPO_ROOT = path.resolve(__dirname, "..");

export function runCrossMacOS(subcommand, extraArgs = []) {
  const python = process.env.MACOS_CROSS_PYTHON || "python3";
  const env = {
    ...process.env,
    PYTHONPATH: process.env.PYTHONPATH
      ? `${REPO_ROOT}${path.delimiter}${process.env.PYTHONPATH}`
      : REPO_ROOT,
    PYTHONUNBUFFERED: "1",
  };
  const result = spawnSync(python, ["-m", "cross_macos", subcommand, ...extraArgs], {
    stdio: "inherit",
    env,
  });
  if (result.error) {
    console.error(`[macos-cross] Failed to launch ${python}: ${result.error.message}`);
    process.exit(1);
  }
  process.exit(result.status ?? 1);
}
