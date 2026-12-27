"""Provisioning and discovery of LLVM cross tools and rcodesign on Linux."""

from __future__ import annotations

import os
import platform
import shutil
import tarfile
import tempfile
import urllib.request
from dataclasses import dataclass
from pathlib import Path

from .common import CrossMacOSError, ensure_executable, host_arch, log, run_cmd, sha256_file

DEFAULT_RCODESIGN_VERSION = "0.29.0"
LLVM_PREFERRED_VERSIONS = (21, 20, 19, 18, 17)


@dataclass
class ToolchainBins:
    clang: Path
    clangxx: Path
    ld64_lld: Path
    llvm_ar: Path
    llvm_ranlib: Path
    llvm_strip: Path
    llvm_lipo: Path
    dsymutil: Path
    llvm_install_name_tool: Path | None
    rcodesign: Path


@dataclass
class ReleaseToolsBins:
    llvm_lipo: Path
    llvm_strip: Path | None
    dsymutil: Path | None
    rcodesign: Path | None


def find_llvm_tool(names: tuple[str, ...]) -> Path | None:
    # Prefer versioned LLVM installs (highest version first) then unversioned PATH lookup
    for ver in LLVM_PREFERRED_VERSIONS:
        for base in names:
            cand = shutil.which(f"{base}-{ver}")
            if cand:
                return Path(cand)
        for base in names:
            p = Path(f"/usr/lib/llvm-{ver}/bin/{base}")
            if p.is_file() and os.access(p, os.X_OK):
                return p
    for base in names:
        cand = shutil.which(base)
        if cand:
            return Path(cand)
    return None


_find_llvm_tool = find_llvm_tool


def _discover_llvm() -> dict[str, Path | None]:
    return {
        "clang": _find_llvm_tool(("clang",)),
        "clangxx": _find_llvm_tool(("clang++",)),
        "ld64_lld": _find_llvm_tool(("ld64.lld",)),
        "llvm_ar": _find_llvm_tool(("llvm-ar", "ar")),
        "llvm_ranlib": _find_llvm_tool(("llvm-ranlib", "ranlib")),
        "llvm_strip": _find_llvm_tool(("llvm-strip", "strip")),
        "llvm_lipo": _find_llvm_tool(("llvm-lipo", "lipo")),
        "dsymutil": _find_llvm_tool(("dsymutil",)),
        "llvm_install_name_tool": _find_llvm_tool(("llvm-install-name-tool", "install_name_tool")),
    }


def _install_apt_packages(*packages: str) -> None:
    if platform.system() != "Linux" or not shutil.which("apt-get"):
        return
    prefix = ["sudo"] if os.geteuid() != 0 and shutil.which("sudo") else []
    log(f"Installing {', '.join(packages)} via apt-get...")
    run_cmd(prefix + ["apt-get", "update", "-qq"])
    run_cmd(
        prefix
        + [
            "apt-get",
            "install",
            "-y",
            "-qq",
            "--no-install-recommends",
            *packages,
        ]
    )


def _install_llvm_apt() -> None:
    _install_apt_packages("clang", "lld", "llvm", "ca-certificates", "curl")


def ensure_llvm_tools(auto_install: bool = True) -> dict[str, Path | None]:
    found = _discover_llvm()
    required = ("clang", "clangxx", "ld64_lld", "llvm_ar", "llvm_strip", "llvm_lipo", "dsymutil")
    missing = [k for k in required if found[k] is None]
    if missing and auto_install and platform.system() == "Linux":
        _install_llvm_apt()
        found = _discover_llvm()
        missing = [k for k in required if found[k] is None]
    if missing:
        raise CrossMacOSError(f"Missing required LLVM cross-compilation tools: {', '.join(missing)}")
    return found


def ensure_rcodesign(
    tools_dir: Path,
    version: str = DEFAULT_RCODESIGN_VERSION,
) -> Path:
    """Locate or download official apple-codesign (rcodesign) binary with SHA-256 verification."""
    cached = tools_dir / "bin" / "rcodesign"
    if cached.is_file() and os.access(cached, os.X_OK):
        return cached
    existing = shutil.which("rcodesign")
    if existing:
        return Path(existing)

    sys_name = platform.system()
    if sys_name != "Linux":
        raise CrossMacOSError(
            f"rcodesign not found in PATH on {sys_name}; install apple-codesign or run on Linux."
        )

    arch = host_arch()
    triple = "aarch64-unknown-linux-musl" if arch == "arm64" else "x86_64-unknown-linux-musl"
    asset = f"apple-codesign-{version}-{triple}.tar.gz"
    base_url = f"https://github.com/indygreg/apple-platform-rs/releases/download/apple-codesign%2F{version}"
    tar_url = f"{base_url}/{asset}"
    sha_url = f"{tar_url}.sha256"

    log(f"Downloading rcodesign {version} ({triple})...")
    tools_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="rcodesign-dl-") as tmp:
        tmp_path = Path(tmp)
        tar_path = tmp_path / asset
        with urllib.request.urlopen(tar_url, timeout=120) as resp, tar_path.open("wb") as out:
            shutil.copyfileobj(resp, out, length=1024 * 1024)

        with urllib.request.urlopen(sha_url, timeout=30) as resp:
            expected_sha = resp.read().decode("utf-8").strip().split()[0].lower()
        actual_sha = sha256_file(tar_path).lower()
        if actual_sha != expected_sha:
            raise CrossMacOSError(
                f"rcodesign SHA-256 mismatch: expected {expected_sha}, got {actual_sha}"
            )

        with tarfile.open(tar_path, "r:gz") as tf:
            for member in tf.getmembers():
                if member.isfile() and Path(member.name).name == "rcodesign":
                    extracted_fh = tf.extractfile(member)
                    if extracted_fh is None:
                        continue
                    cached.parent.mkdir(parents=True, exist_ok=True)
                    with cached.open("wb") as out:
                        shutil.copyfileobj(extracted_fh, out)
                    ensure_executable(cached)
                    log(f"Installed rcodesign {version} to {cached}")
                    return cached

    raise CrossMacOSError(f"rcodesign binary not found inside {asset}")


def provision_release_tools(
    tools_dir: Path,
    *,
    auto_install: bool = True,
    install_rcodesign: bool = True,
    rcodesign_version: str = DEFAULT_RCODESIGN_VERSION,
) -> ReleaseToolsBins:
    """Provision lipo (and optional rcodesign/strip/dsymutil) without downloading an Apple SDK."""
    lipo = find_llvm_tool(("llvm-lipo", "lipo"))
    if lipo is None and auto_install and platform.system() == "Linux":
        _install_apt_packages("llvm", "ca-certificates", "curl")
        lipo = find_llvm_tool(("llvm-lipo", "lipo"))
    if lipo is None:
        raise CrossMacOSError("Missing required llvm-lipo / lipo tool; install LLVM (e.g. llvm on Ubuntu)")

    rcodesign = ensure_rcodesign(tools_dir, version=rcodesign_version) if install_rcodesign else None
    return ReleaseToolsBins(
        llvm_lipo=lipo,
        llvm_strip=find_llvm_tool(("llvm-strip", "strip")),
        dsymutil=find_llvm_tool(("dsymutil",)),
        rcodesign=rcodesign,
    )


def provision_toolchain(
    tools_dir: Path,
    *,
    auto_install: bool = True,
    rcodesign_version: str = DEFAULT_RCODESIGN_VERSION,
) -> ToolchainBins:
    llvm = ensure_llvm_tools(auto_install=auto_install)
    rcodesign = ensure_rcodesign(tools_dir, version=rcodesign_version)
    return ToolchainBins(
        clang=llvm["clang"],  # type: ignore[arg-type]
        clangxx=llvm["clangxx"],  # type: ignore[arg-type]
        ld64_lld=llvm["ld64_lld"],  # type: ignore[arg-type]
        llvm_ar=llvm["llvm_ar"],  # type: ignore[arg-type]
        llvm_ranlib=llvm["llvm_ranlib"] or llvm["llvm_ar"],  # type: ignore[arg-type]
        llvm_strip=llvm["llvm_strip"],  # type: ignore[arg-type]
        llvm_lipo=llvm["llvm_lipo"],  # type: ignore[arg-type]
        dsymutil=llvm["dsymutil"],  # type: ignore[arg-type]
        llvm_install_name_tool=llvm["llvm_install_name_tool"],
        rcodesign=rcodesign,
    )
