#!/usr/bin/env python3
"""Prepare Irisin SwiftPM checkouts, binary xcframeworks, workspace-state.json, and WebUI on Linux host.

This runs natively on the ARM64 Linux host (fast git/curl/unzip/pnpm) so xcodebuild inside ikernel
can resolve the package graph completely offline without needing guest TLS/DNS daemons.
"""

import argparse
import concurrent.futures
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile


def run(cmd: list[str], cwd: str | None = None, env: dict[str, str] | None = None) -> None:
    subprocess.run(cmd, cwd=cwd, env=env, check=True)


def parse_package_name(pkg_swift: pathlib.Path, fallback: str) -> str:
    if not pkg_swift.exists():
        return fallback
    text = pkg_swift.read_text(errors="replace")
    m = re.search(r'Package\s*\([^)]*?\bname\s*:\s*"([^"]+)"', text, re.S)
    return m.group(1) if m else fallback


def parse_remote_binary_targets(pkg_swift: pathlib.Path) -> list[tuple[str, str, str]]:
    if not pkg_swift.exists():
        return []
    text = pkg_swift.read_text(errors="replace")
    pat = re.compile(
        r'\.binaryTarget\s*\(\s*name\s*:\s*"([^"]+)"\s*,\s*url\s*:\s*"([^"]+)"\s*,\s*checksum\s*:\s*"([^"]+)"\s*\)',
        re.S,
    )
    return pat.findall(text)


def repo_subpath(location: str) -> str:
    name = location.rstrip("/").split("/")[-1]
    if name.endswith(".git"):
        name = name[:-4]
    return name


def clone_pin(pin: dict, checkouts_dir: pathlib.Path) -> tuple[dict, pathlib.Path]:
    loc = pin["location"]
    rev = pin["state"]["revision"]
    subpath = repo_subpath(loc)
    dst = checkouts_dir / subpath
    if not dst.exists():
        run(["git", "clone", "--filter=blob:none", "--no-checkout", loc, str(dst)])
        run(["git", "-C", str(dst), "checkout", "--quiet", rev])
    return pin, dst


def fetch_binary_target(
    identity: str,
    location: str,
    pkg_name: str,
    target_name: str,
    url: str,
    checksum: str,
    artifacts_dir: pathlib.Path,
    guest_artifacts_dir: str,
) -> dict:
    dst = artifacts_dir / identity / target_name
    if dst.exists():
        shutil.rmtree(dst)
    dst.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(suffix=".zip", delete=False) as tf:
        zip_path = tf.name
    try:
        print(f"[prepare-deps] downloading {target_name} ({url})...", flush=True)
        run(["curl", "-sSL", url, "-o", zip_path])
        # Use native unzip (preserves framework symlinks, unlike Python zipfile)
        run(["unzip", "-q", zip_path, "-d", str(dst)])
    finally:
        if os.path.exists(zip_path):
            os.unlink(zip_path)

    xcfs = sorted(dst.glob("*.xcframework"))
    if not xcfs:
        xcfs = sorted(dst.rglob("*.xcframework"))
    if not xcfs:
        raise RuntimeError(f"No .xcframework found after extracting {url} into {dst}")
    xcf = xcfs[0]
    rel = xcf.relative_to(artifacts_dir).as_posix()
    return {
        "kind": {"xcframework": {}},
        "packageRef": {
            "identity": identity,
            "kind": "remoteSourceControl",
            "location": location,
            "name": pkg_name,
        },
        "path": f"{guest_artifacts_dir}/{rel}",
        "source": {
            "checksum": checksum,
            "type": "remote",
            "url": url,
        },
        "targetName": target_name,
    }


def build_webui(root: pathlib.Path, irisin_dir: pathlib.Path, ikernel: str) -> None:
    webui_dir = irisin_dir / "WebUI"
    if not (webui_dir / "package.json").exists():
        return

    shim_dir = pathlib.Path("/tmp/irisin-host-shims")
    shim_dir.mkdir(parents=True, exist_ok=True)
    sips_shim = shim_dir / "sips"
    sips_shim.write_text(
        f"""#!/usr/bin/env python3
import subprocess, sys
root = {str(root)!r}
args = [a[len(root):] if a.startswith(root) else a for a in sys.argv[1:]]
sys.exit(subprocess.call([{ikernel!r}, "--root", root, "--panel-port", "0", "/usr/bin/sips", *args]))
"""
    )
    sips_shim.chmod(0o755)

    env = os.environ.copy()
    env["PATH"] = f"{shim_dir}:{env.get('PATH', '')}"
    env["COREPACK_ENABLE_DOWNLOAD_PROMPT"] = "0"

    if shutil.which("pnpm", path=env["PATH"]):
        pnpm = ["pnpm"]
    elif shutil.which("corepack", path=env["PATH"]):
        pnpm = ["corepack", "pnpm"]
    else:
        raise RuntimeError("Neither pnpm nor corepack is installed on Linux host")

    print("[prepare-deps] building Irisin WebUI natively on Linux (sips delegated to ikernel)...", flush=True)
    run([*pnpm, "install", "--frozen-lockfile"], cwd=str(webui_dir), env=env)
    run([*pnpm, "run", "build"], cwd=str(webui_dir), env=env)

    # Install a no-op pnpm shim inside guest rootfs so Xcode's Build Web UI phase verifies and copies dist/
    guest_pnpm = root / "usr/local/bin/pnpm"
    guest_pnpm.parent.mkdir(parents=True, exist_ok=True)
    guest_pnpm.write_text("#!/bin/sh\nexit 0\n")
    guest_pnpm.chmod(0o755)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", required=True, help="macOS rootfs path on Linux host")
    ap.add_argument("--ikernel", required=True, help="ikernel binary path")
    ap.add_argument("--irisin-repo", default="https://github.com/Lakr233/Irisin.git")
    ap.add_argument("--irisin-ref", default="main-4.0")
    args = ap.parse_args()

    root = pathlib.Path(args.root).resolve()
    irisin_dir = root / "work/Irisin"
    sp_dir = root / "work/SourcePackages"
    checkouts_dir = sp_dir / "checkouts"
    artifacts_dir = sp_dir / "artifacts"
    checkouts_dir.mkdir(parents=True, exist_ok=True)
    artifacts_dir.mkdir(parents=True, exist_ok=True)

    if not (irisin_dir / ".git").exists():
        print(f"[prepare-deps] cloning {args.irisin_repo} ({args.irisin_ref})...", flush=True)
        run(["git", "clone", "--depth", "1", "--branch", args.irisin_ref, args.irisin_repo, str(irisin_dir)])

    resolved_candidates = [
        irisin_dir / "Irisin.xcworkspace/xcshareddata/swiftpm/Package.resolved",
        irisin_dir / "Irisin.xcodeproj/project.xcworkspace/xcshareddata/swiftpm/Package.resolved",
    ]
    resolved_path = next((p for p in resolved_candidates if p.exists()), None)
    if not resolved_path:
        raise RuntimeError("Package.resolved not found in Irisin")

    resolved = json.loads(resolved_path.read_text())
    pins = resolved["pins"]
    print(f"[prepare-deps] cloning {len(pins)} SwiftPM packages from {resolved_path.name}...", flush=True)

    deps = []
    binary_jobs = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
        futs = [ex.submit(clone_pin, pin, checkouts_dir) for pin in pins]
        for fut in concurrent.futures.as_completed(futs):
            pin, dst = fut.result()
            subpath = dst.name
            identity = pin["identity"]
            loc = pin["location"]
            pkg_name = parse_package_name(dst / "Package.swift", subpath)
            checkout_state: dict = {"revision": pin["state"]["revision"]}
            if "version" in pin["state"]:
                checkout_state["version"] = pin["state"]["version"]
            elif "branch" in pin["state"]:
                checkout_state["branch"] = pin["state"]["branch"]
            deps.append(
                {
                    "basedOn": None,
                    "packageRef": {
                        "identity": identity,
                        "kind": "remoteSourceControl",
                        "location": loc,
                        "name": pkg_name,
                    },
                    "state": {
                        "checkoutState": checkout_state,
                        "name": "sourceControlCheckout",
                    },
                    "subpath": subpath,
                }
            )
            for tname, url, csum in parse_remote_binary_targets(dst / "Package.swift"):
                binary_jobs.append((identity, loc, pkg_name, tname, url, csum))

    artifacts = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
        futs = [
            ex.submit(
                fetch_binary_target,
                identity,
                loc,
                pkg_name,
                tname,
                url,
                csum,
                artifacts_dir,
                "/work/SourcePackages/artifacts",
            )
            for (identity, loc, pkg_name, tname, url, csum) in binary_jobs
        ]
        for fut in concurrent.futures.as_completed(futs):
            artifacts.append(fut.result())

    deps.sort(key=lambda d: d["packageRef"]["identity"])
    artifacts.sort(key=lambda a: (a["packageRef"]["identity"], a["targetName"]))

    ws_state = {
        "object": {
            "artifacts": artifacts,
            "dependencies": deps,
            "prebuilts": [],
        },
        "version": 7,
    }
    (sp_dir / "workspace-state.json").write_text(json.dumps(ws_state, indent=2) + "\n")
    print(f"[prepare-deps] wrote workspace-state.json ({len(deps)} deps, {len(artifacts)} binary artifacts)", flush=True)

    build_webui(root, irisin_dir, args.ikernel)


if __name__ == "__main__":
    main()
