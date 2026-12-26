#!/usr/bin/env python3
"""Generic offline SwiftPM + binary XCFramework + WebUI preparer for ARM64 Linux hosts.

Runs natively on Linux so Xcode (`xcodebuild -clonedSourcePackagesDirPath /work/SourcePackages`)
and SwiftPM (`swift test --package-path Packages/<pkg>`) resolve completely offline inside ikernel.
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


def run(
    cmd: list[str],
    cwd: str | None = None,
    env: dict[str, str] | None = None,
    capture: bool = False,
) -> subprocess.CompletedProcess:
    return subprocess.run(
        cmd,
        cwd=cwd,
        env=env,
        check=True,
        capture_output=capture,
        text=capture,
    )


def repo_subpath(location: str) -> str:
    name = location.rstrip("/").split("/")[-1]
    if name.endswith(".git"):
        name = name[:-4]
    return name


def parse_package_name(pkg_swift: pathlib.Path, fallback: str) -> str:
    if not pkg_swift.exists():
        return fallback
    text = pkg_swift.read_text(errors="replace")
    m = re.search(r'Package\s*\([^)]*?\bname\s*:\s*"([^"]+)"', text, re.S)
    return m.group(1) if m else fallback


def parse_remote_binary_targets_regex(pkg_swift: pathlib.Path) -> tuple[list[tuple[str, str, str]], bool]:
    """Return (found_targets, needs_swift_dump_fallback)."""
    if not pkg_swift.exists():
        return [], False
    text = pkg_swift.read_text(errors="replace")
    if ".binaryTarget" not in text:
        return [], False
    pat = re.compile(
        r'\.binaryTarget\s*\(\s*name\s*:\s*"([^"]+)"\s*,\s*url\s*:\s*"([^"]+)"\s*,\s*checksum\s*:\s*"([^"]+)"\s*\)',
        re.S,
    )
    found = pat.findall(text)
    # If binaryTarget appears with url: (not just local path:) and regex didn't catch them all, use swift dump-package
    url_mentions = len(re.findall(r'\.binaryTarget\s*\([^)]*\burl\s*:', text, re.S))
    needs_fallback = url_mentions > len(found) or (len(found) == 0 and "https://" in text)
    return found, needs_fallback


def dump_package_binary_targets(
    root: pathlib.Path,
    ikernel: str,
    checkout_host_dir: pathlib.Path,
    checkout_guest_dir: str,
) -> tuple[str | None, list[tuple[str, str, str]]]:
    """Evaluate Package.swift with real Apple swift inside ikernel to extract evaluated binaryTarget URLs."""
    cmd = [
        ikernel,
        "--root",
        str(root),
        "--panel-port",
        "0",
        "/bin/sh",
        "-c",
        (
            "export DEVELOPER_DIR=/Applications/Xcode.app/Contents/Developer; "
            "export HOME=/var/root; "
            f"/Applications/Xcode.app/Contents/Developer/Toolchains/XcodeDefault.xctoolchain/usr/bin/swift "
            f"package --package-path '{checkout_guest_dir}' dump-package"
        ),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        print(f"[prepare-swiftpm] warning: dump-package failed for {checkout_host_dir.name}: {res.stderr[:300]}", flush=True)
        return None, []
    # Find JSON object in stdout (skip any ikernel stderr/info lines)
    start = res.stdout.find("{")
    if start < 0:
        return None, []
    try:
        doc = json.loads(res.stdout[start:])
    except json.JSONDecodeError:
        return None, []
    name = doc.get("name")
    out = []
    for t in doc.get("targets", []):
        if t.get("type") == "binary" and t.get("url") and t.get("checksum"):
            out.append((t["name"], t["url"], t["checksum"]))
    return name, out


def clone_checkout(location: str, rev: str, cache_dir: pathlib.Path) -> pathlib.Path:
    """Clone (location, rev) once with full working tree (and git submodules) into cache_dir."""
    sub = repo_subpath(location)
    key = re.sub(r"[^A-Za-z0-9._-]+", "_", f"{sub}-{rev[:12]}")
    cached = cache_dir / key
    git_env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    if not (cached / ".git").exists():
        if cached.exists():
            shutil.rmtree(cached)
        run(["git", "clone", "--quiet", "--filter=blob:none", "--no-checkout", location, str(cached)], env=git_env)
        run(["git", "-C", str(cached), "checkout", "--quiet", rev], env=git_env)
        if (cached / ".gitmodules").exists():
            print(f"[prepare-swiftpm] initializing git submodules for {sub}...", flush=True)
            res = subprocess.run(
                ["git", "-C", str(cached), "submodule", "update", "--init", "--recursive", "--depth", "1"],
                env=git_env,
            )
            if res.returncode != 0:
                run(["git", "-C", str(cached), "submodule", "update", "--init", "--recursive"], env=git_env)
    return cached


def copy_checkout(cached: pathlib.Path, dst: pathlib.Path) -> None:
    if dst.exists():
        shutil.rmtree(dst)
    shutil.copytree(cached, dst, symlinks=True)


def fetch_binary_target(
    identity: str,
    location: str,
    pkg_name: str,
    target_name: str,
    url: str,
    checksum: str,
    artifacts_dir: pathlib.Path,
    guest_artifacts_dir: str,
    zip_cache_dir: pathlib.Path,
) -> dict:
    dst = artifacts_dir / identity / target_name
    if dst.exists():
        shutil.rmtree(dst)
    dst.mkdir(parents=True, exist_ok=True)

    zip_cache_dir.mkdir(parents=True, exist_ok=True)
    cached_zip = zip_cache_dir / f"{checksum}.zip"
    if not cached_zip.exists():
        print(f"[prepare-swiftpm] downloading binary target {target_name} ({url})...", flush=True)
        tmp = cached_zip.with_suffix(".part")
        run(["curl", "-fsSL", url, "-o", str(tmp)])
        tmp.replace(cached_zip)

    # Native unzip preserves .framework symlinks (Python zipfile does not)
    run(["unzip", "-q", str(cached_zip), "-d", str(dst)])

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


def populate_workspace_state(
    resolved_path: pathlib.Path,
    target_dir: pathlib.Path,
    guest_target_dir: str,
    root: pathlib.Path,
    ikernel: str,
    mirror_dir: pathlib.Path,
    zip_cache_dir: pathlib.Path,
) -> None:
    resolved = json.loads(resolved_path.read_text())
    pins = resolved.get("pins", [])
    if not pins:
        return

    checkouts_dir = target_dir / "checkouts"
    artifacts_dir = target_dir / "artifacts"
    checkouts_dir.mkdir(parents=True, exist_ok=True)
    artifacts_dir.mkdir(parents=True, exist_ok=True)

    print(
        f"[prepare-swiftpm] populating {target_dir} from {resolved_path.name} ({len(pins)} pins)...",
        flush=True,
    )

    # 1. Clone unique (location, revision) pairs once with full working trees in parallel
    unique_pairs = sorted(
        {(p["location"], p["state"]["revision"]) for p in pins if p.get("kind") == "remoteSourceControl"}
    )
    cached_checkouts: dict[tuple[str, str], pathlib.Path] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
        futs = {ex.submit(clone_checkout, loc, rev, mirror_dir): (loc, rev) for (loc, rev) in unique_pairs}
        for fut in concurrent.futures.as_completed(futs):
            pair = futs[fut]
            cached_checkouts[pair] = fut.result()

    # 2. Copy checked-out working trees into checkouts/<subpath>
    deps = []
    binary_jobs = []
    for pin in pins:
        if pin.get("kind") != "remoteSourceControl":
            continue
        loc = pin["location"]
        rev = pin["state"]["revision"]
        identity = pin["identity"]
        subpath = repo_subpath(loc)
        dst = checkouts_dir / subpath
        copy_checkout(cached_checkouts[(loc, rev)], dst)

        pkg_swift = dst / "Package.swift"
        pkg_name = parse_package_name(pkg_swift, subpath)
        btargets, needs_dump = parse_remote_binary_targets_regex(pkg_swift)
        if needs_dump:
            dumped_name, dumped_targets = dump_package_binary_targets(
                root, ikernel, dst, f"{guest_target_dir}/checkouts/{subpath}"
            )
            if dumped_name:
                pkg_name = dumped_name
            if dumped_targets:
                btargets = dumped_targets

        checkout_state: dict = {"revision": rev}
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
        for tname, url, csum in btargets:
            binary_jobs.append((identity, loc, pkg_name, tname, url, csum))

    # 3. Download & extract binary XCFrameworks in parallel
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
                f"{guest_target_dir}/artifacts",
                zip_cache_dir,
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
    (target_dir / "workspace-state.json").write_text(json.dumps(ws_state, indent=2) + "\n")
    print(
        f"[prepare-swiftpm] wrote {target_dir}/workspace-state.json ({len(deps)} deps, {len(artifacts)} binary artifacts)",
        flush=True,
    )


def build_webui_if_present(
    root: pathlib.Path,
    project_dir: pathlib.Path,
    guest_project_dir: str,
    ikernel: str,
) -> None:
    webui_dir = project_dir / "WebUI"
    if not (webui_dir / "package.json").exists():
        return

    shim_dir = pathlib.Path("/tmp/xcodebuild-linux-host-shims")
    shim_dir.mkdir(parents=True, exist_ok=True)
    # Translate host project_dir paths into guest_project_dir when WebUI scripts invoke macOS `sips`
    sips_shim = shim_dir / "sips"
    sips_shim.write_text(
        f"""#!/usr/bin/env python3
import subprocess, sys
root = {str(root)!r}
host_proj = {str(project_dir)!r}
guest_proj = {guest_project_dir!r}
args = []
for a in sys.argv[1:]:
    if a.startswith(host_proj):
        args.append(guest_proj + a[len(host_proj):])
    elif a.startswith(root):
        args.append(a[len(root):])
    else:
        args.append(a)
sys.exit(subprocess.call([{ikernel!r}, "--root", root, "--panel-port", "0", "/usr/bin/sips", *args]))
"""
    )
    sips_shim.chmod(0o755)

    env = os.environ.copy()
    env["PATH"] = f"{shim_dir}:{env.get('PATH', '')}"
    env["COREPACK_ENABLE_DOWNLOAD_PROMPT"] = "0"

    guest_bin = root / "usr/local/bin"
    guest_bin.mkdir(parents=True, exist_ok=True)

    if (webui_dir / "pnpm-lock.yaml").exists():
        if shutil.which("pnpm", path=env["PATH"]):
            pnpm = ["pnpm"]
        elif shutil.which("corepack", path=env["PATH"]):
            pnpm = ["corepack", "pnpm"]
        else:
            raise RuntimeError("WebUI uses pnpm-lock.yaml but neither pnpm nor corepack is installed")
        print(f"[prepare-swiftpm] building WebUI with pnpm in {webui_dir}...", flush=True)
        run([*pnpm, "install", "--frozen-lockfile"], cwd=str(webui_dir), env=env)
        run([*pnpm, "run", "build"], cwd=str(webui_dir), env=env)
        shim = guest_bin / "pnpm"
        shim.write_text("#!/bin/sh\nexit 0\n")
        shim.chmod(0o755)
    elif (webui_dir / "package-lock.json").exists():
        print(f"[prepare-swiftpm] building WebUI with npm in {webui_dir}...", flush=True)
        run(["npm", "ci", "--no-fund", "--no-audit"], cwd=str(webui_dir), env=env)
        run(["npm", "run", "build"], cwd=str(webui_dir), env=env)
        shim = guest_bin / "npm"
        shim.write_text("#!/bin/sh\nexit 0\n")
        shim.chmod(0o755)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", required=True, help="macOS rootfs path on Linux host")
    ap.add_argument("--ikernel", required=True, help="ikernel binary path")
    ap.add_argument("--project-dir", required=True, help="Host path to checked-out project")
    ap.add_argument("--guest-project-dir", default="/work/workspace", help="Guest path corresponding to --project-dir")
    ap.add_argument("--source-packages-dir", default="", help="Host path for Xcode SourcePackages (default: <root>/work/SourcePackages)")
    ap.add_argument("--guest-source-packages-dir", default="/work/SourcePackages")
    ap.add_argument("--skip-webui", action="store_true")
    args = ap.parse_args()

    root = pathlib.Path(args.root).resolve()
    project_dir = pathlib.Path(args.project_dir).resolve()
    sp_dir = pathlib.Path(args.source_packages_dir).resolve() if args.source_packages_dir else (root / "work/SourcePackages")

    cache_root = pathlib.Path(tempfile.gettempdir()) / "xcodebuild-linux-spm-cache"
    mirror_dir = cache_root / "mirrors"
    zip_cache_dir = cache_root / "zips"
    mirror_dir.mkdir(parents=True, exist_ok=True)

    # 1. Populate Xcode SourcePackages from primary .xcworkspace or .xcodeproj Package.resolved
    primary_candidates = (
        sorted(project_dir.glob("*.xcworkspace/xcshareddata/swiftpm/Package.resolved"))
        + sorted(project_dir.glob("*.xcodeproj/project.xcworkspace/xcshareddata/swiftpm/Package.resolved"))
    )
    if primary_candidates:
        populate_workspace_state(
            primary_candidates[0],
            sp_dir,
            args.guest_source_packages_dir,
            root,
            args.ikernel,
            mirror_dir,
            zip_cache_dir,
        )

    # 2. Populate every local SwiftPM package's .build directory (for offline `swift test` / `make harness`)
    skip_parts = {".git", ".build", "SourcePackages", "node_modules"}
    for pkg_resolved in sorted(project_dir.rglob("Package.resolved")):
        rel_parts = set(pkg_resolved.relative_to(project_dir).parts)
        if rel_parts & skip_parts or any(p.endswith((".xcodeproj", ".xcworkspace")) for p in rel_parts):
            continue
        pkg_dir = pkg_resolved.parent
        if not (pkg_dir / "Package.swift").exists():
            continue
        rel_pkg = pkg_dir.relative_to(project_dir).as_posix()
        populate_workspace_state(
            pkg_resolved,
            pkg_dir / ".build",
            f"{args.guest_project_dir}/{rel_pkg}/.build",
            root,
            args.ikernel,
            mirror_dir,
            zip_cache_dir,
        )

    # 3. Pre-build WebUI natively on Linux if present
    if not args.skip_webui:
        build_webui_if_present(root, project_dir, args.guest_project_dir, args.ikernel)

    # Clean mirror/zip caches to preserve runner disk space
    shutil.rmtree(cache_root, ignore_errors=True)


if __name__ == "__main__":
    main()
