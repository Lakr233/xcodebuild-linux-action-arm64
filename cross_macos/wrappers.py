"""Clean-room ld64.lld wrapper, compiler wrappers, codesign shim, and build-system files."""

from __future__ import annotations

import os
import plistlib
import shlex
import subprocess
import sys
from pathlib import Path

from .apple_clt import SdkBundle
from .common import CrossMacOSError, add_path, atomic_write_text, export_env, log, set_output
from .tools import ReleaseToolsBins, ToolchainBins

# Apple ld64 flags that ld64.lld does not accept or that take an ignored argument.
_DROP_SOLO_FLAGS = {
    "-ld_classic",
    "-ld_new",
    "-no_uuid",
    "-no_adhoc_codesign",
}

_DROP_PAIR_FLAGS = {
    "-object_path_lto",
    "-cache_path_lto",
    "-prune_interval_lto",
    "-prune_after_lto",
    "-max_relative_cache_size_lto",
}


def _expand_response_files(args: list[str]) -> list[str]:
    out: list[str] = []
    for arg in args:
        if arg.startswith("@") and len(arg) > 1 and Path(arg[1:]).is_file():
            content = Path(arg[1:]).read_text(encoding="utf-8", errors="replace")
            out.extend(shlex.split(content))
        else:
            out.append(arg)
    return out


def translate_ld64_args(
    raw_args: list[str],
    *,
    arch: str,
    sdk_path: str,
    sdk_version: str,
    deployment_target: str,
    clang_rt_path: str | None = None,
) -> list[str]:
    """Translate Apple ld64 flags into clean ld64.lld arguments."""
    args = _expand_response_files(raw_args)
    out: list[str] = []
    has_arch = False
    has_syslibroot = False
    has_platform_version = False
    has_clang_rt = False
    min_ver_override: str | None = None

    i = 0
    while i < len(args):
        tok = args[i]
        if tok in _DROP_SOLO_FLAGS:
            i += 1
            continue
        if tok in _DROP_PAIR_FLAGS:
            i += 2
            continue
        if tok == "-arch" and i + 1 < len(args):
            has_arch = True
            out.extend([tok, args[i + 1]])
            i += 2
            continue
        if tok == "-syslibroot" and i + 1 < len(args):
            has_syslibroot = True
            out.extend([tok, args[i + 1]])
            i += 2
            continue
        if tok == "-platform_version" and i + 3 < len(args):
            has_platform_version = True
            out.extend(args[i : i + 4])
            i += 4
            continue
        if tok == "-macosx_version_min" and i + 1 < len(args):
            min_ver_override = args[i + 1]
            i += 2
            continue
        if tok.startswith("-macosx_version_min="):
            min_ver_override = tok.split("=", 1)[1]
            i += 1
            continue
        if "libclang_rt.osx.a" in tok:
            has_clang_rt = True
        out.append(tok)
        i += 1

    prefix: list[str] = []
    if not has_arch:
        prefix.extend(["-arch", arch])
    if not has_syslibroot and sdk_path:
        prefix.extend(["-syslibroot", sdk_path])
    if not has_platform_version:
        min_v = min_ver_override or deployment_target
        prefix.extend(["-platform_version", "macos", min_v, sdk_version])

    final = prefix + out
    if clang_rt_path and not has_clang_rt and Path(clang_rt_path).is_file():
        final.append(clang_rt_path)
    return final


def run_ld64_wrapper(argv: list[str]) -> int:
    """Entrypoint executed by generated macos-ld64-{arm64,x86_64} scripts."""
    ld64_bin = os.environ.get("MACOS_CROSS_LD64_BIN", "ld64.lld")
    arch = os.environ.get("MACOS_CROSS_TARGET_ARCH", "arm64")
    sdk_path = os.environ.get("MACOSX_SDKROOT") or os.environ.get("SDKROOT", "")
    sdk_ver = os.environ.get("MACOS_CROSS_SDK_VERSION", "15.0")
    dep_target = os.environ.get("MACOSX_DEPLOYMENT_TARGET", "13.0")
    clang_rt = os.environ.get("MACOS_CROSS_TARGET_CLANG_RT", "")

    translated = translate_ld64_args(
        argv,
        arch=arch,
        sdk_path=sdk_path,
        sdk_version=sdk_ver,
        deployment_target=dep_target,
        clang_rt_path=clang_rt or None,
    )
    proc = subprocess.run([ld64_bin, *translated], check=False)
    return proc.returncode


def _resolve_verify_macho_target(target: str) -> str:
    """Resolve a .app / bundle / .framework directory to its main Mach-O for `rcodesign verify`."""
    p = Path(target)
    if not p.is_dir():
        return target
    plist_p = p / "Contents" / "Info.plist"
    if plist_p.is_file():
        try:
            with plist_p.open("rb") as fh:
                exe = plistlib.load(fh).get("CFBundleExecutable", "")
            if exe:
                cand = p / "Contents" / "MacOS" / exe
                if cand.is_file():
                    return str(cand)
        except Exception:
            pass
    if p.suffix.lower() == ".framework":
        for cand in (p / "Versions" / "Current" / p.stem, p / "Versions" / "A" / p.stem, p / p.stem):
            if cand.is_file():
                return str(cand)
    return target


def translate_codesign_args(raw_args: list[str]) -> list[str]:
    """Translate common Apple codesign(1) invocations to rcodesign subcommands."""
    verify_mode = False
    display_mode = False
    remove_mode = False
    identity: str | None = None
    entitlements: str | None = None
    hardened = False
    targets: list[str] = []

    i = 0
    while i < len(raw_args):
        tok = raw_args[i]
        if tok in ("-v", "--verify"):
            verify_mode = True
            i += 1
        elif tok in ("-d", "--display"):
            display_mode = True
            i += 1
        elif tok == "--remove-signature":
            remove_mode = True
            i += 1
        elif tok in ("-s", "--sign") and i + 1 < len(raw_args):
            identity = raw_args[i + 1]
            if identity != "-":
                raise CrossMacOSError(
                    "codesign shim supports only ad-hoc signing (-s -). "
                    "Use cross_macos sign with a P12 for Developer ID."
                )
            i += 2
        elif tok == "--entitlements" and i + 1 < len(raw_args):
            entitlements = raw_args[i + 1]
            i += 2
        elif tok in ("-o", "--options") and i + 1 < len(raw_args):
            if "runtime" in raw_args[i + 1].split(","):
                hardened = True
            i += 2
        elif tok in ("-f", "--force", "--deep", "--strict", "--preserve-metadata=identifier,entitlements,flags"):
            i += 1
        elif tok.startswith("--preserve-metadata=") or tok.startswith("-vv"):
            if tok.startswith("-vv"):
                verify_mode = True
            i += 1
        elif tok in ("-r", "--requirements", "-i", "--identifier", "--keychain", "--prefix", "--digest-algorithm") and i + 1 < len(raw_args):
            i += 2
        elif tok == "--":
            targets.extend(raw_args[i + 1 :])
            break
        elif tok.startswith("-"):
            i += 1
        else:
            targets.append(tok)
            i += 1

    if not targets:
        raise CrossMacOSError("codesign shim: no target path specified")

    target = targets[-1]
    if display_mode:
        return ["print-signature-info", _resolve_verify_macho_target(target)]
    if verify_mode and identity is None:
        return ["print-signature-info", _resolve_verify_macho_target(target)]
    if remove_mode:
        # Ad-hoc re-sign is not removal; report unsupported cleanly
        raise CrossMacOSError("codesign shim: --remove-signature is not supported by rcodesign")

    if identity != "-":
        raise CrossMacOSError("codesign shim requires explicit ad-hoc signing (-s -)")
    cmd = ["sign"]
    if hardened:
        cmd.extend(["--code-signature-flags", "runtime"])
    if entitlements:
        cmd.extend(["--entitlements-xml-path", entitlements])
    cmd.append(target)
    return cmd


def run_codesign_shim(argv: list[str]) -> int:
    rcodesign = os.environ.get("MACOS_CROSS_RCODESIGN", "rcodesign")
    try:
        sub = translate_codesign_args(argv)
    except CrossMacOSError as exc:
        print(f"[macos-cross] ERROR: {exc}", file=sys.stderr)
        return 1
    proc = subprocess.run([rcodesign, *sub], check=False)
    return proc.returncode


def _write_script(path: Path, body: str) -> Path:
    return atomic_write_text(path, body, mode=0o755)


def generate_toolchain_wrappers(
    *,
    work_dir: Path,
    repo_root: Path,
    sdk: SdkBundle,
    bins: ToolchainBins,
    deployment_target: str,
    install_codesign_shim: bool = True,
) -> dict[str, str]:
    """Generate compiler, linker, Go CGO, CMake, Meson, and codesign wrappers and export env."""
    bin_dir = work_dir / "bin"
    cfg_dir = work_dir / "toolchains"
    bin_dir.mkdir(parents=True, exist_ok=True)
    cfg_dir.mkdir(parents=True, exist_ok=True)

    python_exe = sys.executable or "python3"
    py_path = str(repo_root.resolve())
    sdk_str = str(sdk.sdk_path)
    rt_str = str(sdk.clang_rt_path) if sdk.clang_rt_path else ""

    outputs: dict[str, str] = {
        "sdk-path": sdk_str,
        "sdk-version": sdk.sdk_version,
        "clang-rt-path": rt_str,
        "lipo-path": str(bin_dir / "lipo"),
        "rcodesign-path": str(bins.rcodesign),
        "bin-dir": str(bin_dir),
    }

    # Symlink / wrap LLVM utilities
    for name, src in (
        ("macos-ar", bins.llvm_ar),
        ("macos-ranlib", bins.llvm_ranlib),
        ("macos-strip", bins.llvm_strip),
        ("macos-lipo", bins.llvm_lipo),
        ("lipo", bins.llvm_lipo),
        ("macos-dsymutil", bins.dsymutil),
    ):
        _write_script(bin_dir / name, f"#!/usr/bin/env bash\nexec {shlex.quote(str(src))} \"$@\"\n")

    if bins.llvm_install_name_tool:
        _write_script(
            bin_dir / "macos-install-name-tool",
            f"#!/usr/bin/env bash\nexec {shlex.quote(str(bins.llvm_install_name_tool))} \"$@\"\n",
        )

    for arch in ("arm64", "x86_64"):
        rt_for_arch = rt_str if (rt_str and (not sdk.clang_rt_arches or arch in sdk.clang_rt_arches)) else ""
        ld_wrapper = bin_dir / f"macos-ld64-{arch}"
        _write_script(
            ld_wrapper,
            "\n".join(
                [
                    "#!/usr/bin/env bash",
                    "set -euo pipefail",
                    f"export PYTHONPATH={shlex.quote(py_path)}${{PYTHONPATH:+:$PYTHONPATH}}",
                    f"export MACOS_CROSS_LD64_BIN={shlex.quote(str(bins.ld64_lld))}",
                    f"export MACOS_CROSS_TARGET_ARCH={shlex.quote(arch)}",
                    f"export MACOSX_SDKROOT={shlex.quote(sdk_str)}",
                    f"export MACOS_CROSS_SDK_VERSION={shlex.quote(sdk.sdk_version)}",
                    f"export MACOSX_DEPLOYMENT_TARGET=\"${{MACOSX_DEPLOYMENT_TARGET:-{deployment_target}}}\"",
                    f"export MACOS_CROSS_TARGET_CLANG_RT={shlex.quote(rt_for_arch)}",
                    f"exec {shlex.quote(python_exe)} -m cross_macos ld64-wrap \"$@\"",
                    "",
                ]
            ),
        )

        for suffix, compiler in (("clang", bins.clang), ("clang++", bins.clangxx)):
            cc_wrapper = bin_dir / f"macos-{arch}-{suffix}"
            _write_script(
                cc_wrapper,
                "\n".join(
                    [
                        "#!/usr/bin/env bash",
                        "set -euo pipefail",
                        f"DEP=\"${{MACOSX_DEPLOYMENT_TARGET:-{deployment_target}}}\"",
                        f"exec {shlex.quote(str(compiler))} \\",
                        f"  --target={arch}-apple-macos\"$DEP\" \\",
                        f"  -isysroot {shlex.quote(sdk_str)} \\",
                        f"  -fuse-ld={shlex.quote(str(ld_wrapper))} \\",
                        "  -Qunused-arguments \\",
                        "  \"$@\"",
                        "",
                    ]
                ),
            )

        # Go CGO wrapper
        go_arch = "arm64" if arch == "arm64" else "amd64"
        go_short = "arm64" if arch == "arm64" else "x64"
        go_wrapper = bin_dir / f"macos-go-{go_short}"
        _write_script(
            go_wrapper,
            "\n".join(
                [
                    "#!/usr/bin/env bash",
                    "set -euo pipefail",
                    "export GOOS=darwin",
                    f"export GOARCH={go_arch}",
                    "export CGO_ENABLED=1",
                    f"export CC={shlex.quote(str(bin_dir / f'macos-{arch}-clang'))}",
                    f"export CXX={shlex.quote(str(bin_dir / f'macos-{arch}-clang++'))}",
                    f"export AR={shlex.quote(str(bin_dir / 'macos-ar'))}",
                    f"export SDKROOT={shlex.quote(sdk_str)}",
                    f"export MACOSX_DEPLOYMENT_TARGET=\"${{MACOSX_DEPLOYMENT_TARGET:-{deployment_target}}}\"",
                    "# Inject -ldflags=-w on build/install so Go Mach-O __LINKEDIT stays final for rcodesign",
                    'if [ "${1:-}" = "build" ] || [ "${1:-}" = "install" ]; then',
                    '  sub="$1"; shift',
                    '  has_ldflags=0',
                    '  args=()',
                    '  while [ "$#" -gt 0 ]; do',
                    '    case "$1" in',
                    '      -ldflags=*) has_ldflags=1; args+=("-ldflags=${1#-ldflags=} -w") ;;',
                    '      -ldflags) has_ldflags=1; shift; args+=("-ldflags" "${1:-} -w") ;;',
                    '      *) args+=("$1") ;;',
                    '    esac',
                    '    shift',
                    '  done',
                    '  if [ "$has_ldflags" -eq 0 ]; then',
                    '    exec go "$sub" -ldflags=-w "${args[@]}"',
                    '  else',
                    '    exec go "$sub" "${args[@]}"',
                    '  fi',
                    'fi',
                    'exec go "$@"',
                    "",
                ]
            ),
        )

        # CMake toolchain file
        cmake_file = cfg_dir / f"cmake-toolchain-{go_short}.cmake"
        atomic_write_text(
            cmake_file,
            "\n".join(
                [
                    "set(CMAKE_SYSTEM_NAME Darwin)",
                    f"set(CMAKE_SYSTEM_PROCESSOR {arch})",
                    f"set(CMAKE_OSX_ARCHITECTURES \"{arch}\" CACHE STRING \"\" FORCE)",
                    f"set(CMAKE_OSX_SYSROOT \"{sdk_str}\" CACHE PATH \"\" FORCE)",
                    f"set(CMAKE_OSX_DEPLOYMENT_TARGET \"{deployment_target}\" CACHE STRING \"\" FORCE)",
                    f"set(CMAKE_C_COMPILER \"{bin_dir / f'macos-{arch}-clang'}\")",
                    f"set(CMAKE_CXX_COMPILER \"{bin_dir / f'macos-{arch}-clang++'}\")",
                    f"set(CMAKE_OBJC_COMPILER \"{bin_dir / f'macos-{arch}-clang'}\")",
                    f"set(CMAKE_OBJCXX_COMPILER \"{bin_dir / f'macos-{arch}-clang++'}\")",
                    f"set(CMAKE_AR \"{bin_dir / 'macos-ar'}\" CACHE FILEPATH \"\")",
                    f"set(CMAKE_RANLIB \"{bin_dir / 'macos-ranlib'}\" CACHE FILEPATH \"\")",
                    f"set(CMAKE_STRIP \"{bin_dir / 'macos-strip'}\" CACHE FILEPATH \"\")",
                    "set(CMAKE_FIND_ROOT_PATH_MODE_PROGRAM NEVER)",
                    "set(CMAKE_FIND_ROOT_PATH_MODE_LIBRARY ONLY)",
                    "set(CMAKE_FIND_ROOT_PATH_MODE_INCLUDE ONLY)",
                    "set(CMAKE_FIND_ROOT_PATH_MODE_PACKAGE ONLY)",
                    "",
                ]
            ),
        )
        outputs[f"cmake-toolchain-{go_short}"] = str(cmake_file)

        # Meson cross file
        meson_cpu_family = "aarch64" if arch == "arm64" else "x86_64"
        meson_file = cfg_dir / f"meson-cross-{go_short}.ini"
        atomic_write_text(
            meson_file,
            "\n".join(
                [
                    "[binaries]",
                    f"c = '{bin_dir / f'macos-{arch}-clang'}'",
                    f"cpp = '{bin_dir / f'macos-{arch}-clang++'}'",
                    f"objc = '{bin_dir / f'macos-{arch}-clang'}'",
                    f"objcpp = '{bin_dir / f'macos-{arch}-clang++'}'",
                    f"ar = '{bin_dir / 'macos-ar'}'",
                    f"strip = '{bin_dir / 'macos-strip'}'",
                    "",
                    "[host_machine]",
                    "system = 'darwin'",
                    f"cpu_family = '{meson_cpu_family}'",
                    f"cpu = '{arch}'",
                    "endian = 'little'",
                    "",
                ]
            ),
        )
        outputs[f"meson-cross-{go_short}"] = str(meson_file)

    if install_codesign_shim:
        cs_shim = bin_dir / "codesign"
        _write_script(
            cs_shim,
            "\n".join(
                [
                    "#!/usr/bin/env bash",
                    "set -euo pipefail",
                    f"export PYTHONPATH={shlex.quote(py_path)}${{PYTHONPATH:+:$PYTHONPATH}}",
                    f"export MACOS_CROSS_RCODESIGN={shlex.quote(str(bins.rcodesign))}",
                    f"exec {shlex.quote(python_exe)} -m cross_macos codesign-shim \"$@\"",
                    "",
                ]
            ),
        )
        outputs["codesign-shim-path"] = str(cs_shim)

    # Ensure rcodesign is reachable on PATH
    rcodesign_link = bin_dir / "rcodesign"
    if not rcodesign_link.exists() and bins.rcodesign.resolve() != rcodesign_link.resolve():
        os.symlink(bins.rcodesign, rcodesign_link)

    add_path(bin_dir)

    env_map = {
        "SDKROOT": sdk_str,
        "MACOSX_SDKROOT": sdk_str,
        "MACOSX_DEPLOYMENT_TARGET": deployment_target,
        "APPLE_CLANG_RT_OSX": rt_str,
        "MACOS_CROSS_SDK_VERSION": sdk.sdk_version,
        "MACOS_CROSS_RCODESIGN": str(bins.rcodesign),
        "CARGO_TARGET_AARCH64_APPLE_DARWIN_LINKER": str(bin_dir / "macos-arm64-clang"),
        "CARGO_TARGET_X86_64_APPLE_DARWIN_LINKER": str(bin_dir / "macos-x86_64-clang"),
        "CC_aarch64_apple_darwin": str(bin_dir / "macos-arm64-clang"),
        "CXX_aarch64_apple_darwin": str(bin_dir / "macos-arm64-clang++"),
        "AR_aarch64_apple_darwin": str(bin_dir / "macos-ar"),
        "BINDGEN_EXTRA_CLANG_ARGS_aarch64_apple_darwin": f"--target=arm64-apple-macos{deployment_target} -isysroot {sdk_str}",
        "CC_x86_64_apple_darwin": str(bin_dir / "macos-x86_64-clang"),
        "CXX_x86_64_apple_darwin": str(bin_dir / "macos-x86_64-clang++"),
        "AR_x86_64_apple_darwin": str(bin_dir / "macos-ar"),
        "BINDGEN_EXTRA_CLANG_ARGS_x86_64_apple_darwin": f"--target=x86_64-apple-macos{deployment_target} -isysroot {sdk_str}",
        "CMAKE_TOOLCHAIN_MACOS_ARM64": outputs["cmake-toolchain-arm64"],
        "CMAKE_TOOLCHAIN_MACOS_X64": outputs["cmake-toolchain-x64"],
        "MESON_CROSS_MACOS_ARM64": outputs["meson-cross-arm64"],
        "MESON_CROSS_MACOS_X64": outputs["meson-cross-x64"],
        "ZIG_MACOS_SDK_ARGS": f"--sysroot {sdk_str} -F {sdk_str}/System/Library/Frameworks -L {sdk_str}/usr/lib -I {sdk_str}/usr/include",
    }

    for k, v in env_map.items():
        if v:
            export_env(k, v)

    for k, v in outputs.items():
        set_output(k, v)

    log(f"Exported macOS cross-compilation toolchain in {bin_dir}")
    return outputs


def generate_release_tool_wrappers(
    *,
    work_dir: Path,
    repo_root: Path,
    bins: ReleaseToolsBins,
    install_codesign_shim: bool = True,
) -> dict[str, str]:
    """Generate SDK-free wrappers (lipo, optional strip/dsymutil, rcodesign, codesign shim)."""
    bin_dir = work_dir / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)

    python_exe = sys.executable or "python3"
    py_path = str(repo_root.resolve())

    for name in ("lipo", "macos-lipo"):
        _write_script(bin_dir / name, f"#!/usr/bin/env bash\nexec {shlex.quote(str(bins.llvm_lipo))} \"$@\"\n")
    if bins.llvm_strip:
        _write_script(bin_dir / "macos-strip", f"#!/usr/bin/env bash\nexec {shlex.quote(str(bins.llvm_strip))} \"$@\"\n")
    if bins.dsymutil:
        _write_script(bin_dir / "macos-dsymutil", f"#!/usr/bin/env bash\nexec {shlex.quote(str(bins.dsymutil))} \"$@\"\n")

    outputs: dict[str, str] = {
        "lipo-path": str(bin_dir / "lipo"),
        "bin-dir": str(bin_dir),
    }

    if bins.rcodesign:
        outputs["rcodesign-path"] = str(bins.rcodesign)
        rcodesign_link = bin_dir / "rcodesign"
        if not rcodesign_link.exists() and bins.rcodesign.resolve() != rcodesign_link.resolve():
            os.symlink(bins.rcodesign, rcodesign_link)
        export_env("MACOS_CROSS_RCODESIGN", str(bins.rcodesign))
        if install_codesign_shim:
            cs_shim = bin_dir / "codesign"
            _write_script(
                cs_shim,
                "\n".join(
                    [
                        "#!/usr/bin/env bash",
                        "set -euo pipefail",
                        f"export PYTHONPATH={shlex.quote(py_path)}${{PYTHONPATH:+:$PYTHONPATH}}",
                        f"export MACOS_CROSS_RCODESIGN={shlex.quote(str(bins.rcodesign))}",
                        f"exec {shlex.quote(python_exe)} -m cross_macos codesign-shim \"$@\"",
                        "",
                    ]
                ),
            )
            outputs["codesign-shim-path"] = str(cs_shim)

    add_path(bin_dir)
    for k, v in outputs.items():
        set_output(k, v)

    log(f"Exported SDK-free macOS release tools in {bin_dir}")
    return outputs
