"""macOS packaging orchestrator: .app / plugin / .framework, dSYM, strip, sign, DMG, pkg, xcframework, notarize."""

from __future__ import annotations

import os
import plistlib
import shutil
import tempfile
import zipfile
from xml.parsers.expat import ExpatError
from dataclasses import dataclass, field
from pathlib import Path

from .archives import write_bundle_archive
from .common import CrossMacOSError, ensure_executable, log, run_cmd, set_output, sha256_file
from .dmg import create_udzo_dmg
from .icns import build_icns
from .macho import MH_DYLIB, inspect_macho
from .pkg import create_flat_pkg
from .signing import (
    NotaryConfig,
    SigningConfig,
    notarize_and_staple,
    notarize_artifact,
    sign_artifact,
    sign_bundle,
    sign_macho_binary,
)
from .verify import verify_bundle, verify_dmg, verify_macho_binary, verify_pkg, verify_xcframework
from .xcframework import create_xcframework, parse_slice_spec_string


@dataclass
class PackageRequest:
    app_name: str
    bundle_id: str = ""
    version: str = "1.0.0"
    build_number: str = ""
    min_macos_version: str = "13.0"
    bundle_type: str = "app"  # app | plugin | framework | binary
    bundle_extension: str = ""
    arm64_binary: str = ""
    x64_binary: str = ""
    universal: bool = False
    app_bundle: str = ""
    resources_dir: str = ""
    frameworks_dir: str = ""
    icon_path: str = ""
    info_plist_extra: str = ""
    out_dir: str = "dist-macos"
    strip_symbols: bool = True
    extract_dsym: bool = False
    archive_format: str = ""
    build_dmg: bool = True
    dmg_out: str = ""
    build_pkg: bool = False
    pkg_install_location: str = ""
    pkg_scripts_dir: str = ""
    build_xcframework: bool = False
    xcframework_name: str = ""
    xcframework_slices: list[str] = field(default_factory=list)
    signing: SigningConfig = field(default_factory=SigningConfig)
    installer_signing: SigningConfig | None = None
    notarize: bool = False
    notary: NotaryConfig = field(default_factory=NotaryConfig)
    verify: bool = True


def _find_tool(candidates: tuple[str, ...]) -> str:
    for name in candidates:
        found = shutil.which(name)
        if found:
            return found
    raise CrossMacOSError(f"Required tool not found on PATH: {' / '.join(candidates)}")


def _zip_directory(src_dir: Path, zip_out: Path) -> Path:
    zip_out.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(zip_out, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        base = src_dir.parent
        for root, _dirs, files in os.walk(src_dir):
            for f in sorted(files):
                fp = Path(root) / f
                zf.write(fp, fp.relative_to(base).as_posix())
    return zip_out


def _default_extension(bundle_type: str, custom_ext: str) -> str:
    if custom_ext:
        return custom_ext if custom_ext.startswith(".") else f".{custom_ext}"
    if bundle_type == "framework":
        return ".framework"
    if bundle_type == "plugin":
        return ".bundle"
    return ".app"


def _package_type_code(bundle_type: str) -> str:
    if bundle_type == "framework":
        return "FMWK"
    if bundle_type == "plugin":
        return "BNDL"
    return "APPL"


def _write_info_plist(
    plist_path: Path,
    *,
    req: PackageRequest,
    executable_name: str,
    icon_file: str = "",
) -> None:
    data: dict[str, object] = {}
    if plist_path.is_file():
        with plist_path.open("rb") as fh:
            data = plistlib.load(fh)

    defaults: dict[str, object] = {
        "CFBundleDevelopmentRegion": "en",
        "CFBundleDisplayName": req.app_name,
        "CFBundleExecutable": executable_name,
        "CFBundleIdentifier": req.bundle_id,
        "CFBundleInfoDictionaryVersion": "6.0",
        "CFBundleName": req.app_name,
        "CFBundlePackageType": _package_type_code(req.bundle_type),
        "CFBundleShortVersionString": req.version,
        "CFBundleVersion": req.build_number or req.version,
        "LSMinimumSystemVersion": req.min_macos_version,
        "NSHighResolutionCapable": True,
    }
    for k, v in defaults.items():
        data.setdefault(k, v)
    if icon_file:
        data["CFBundleIconFile"] = icon_file

    if req.info_plist_extra:
        path = Path(req.info_plist_extra)
        try:
            with path.open("rb") as fh:
                extra = plistlib.load(fh)
        except (OSError, plistlib.InvalidFileException, ValueError, ExpatError) as exc:
            raise CrossMacOSError(f"Cannot read info-plist-extra {path}: {exc}") from exc
        if not isinstance(extra, dict):
            raise CrossMacOSError(f"info-plist-extra must contain a dictionary: {path}")
        data.update(extra)

    plist_path.parent.mkdir(parents=True, exist_ok=True)
    with plist_path.open("wb") as fh:
        plistlib.dump(data, fh, fmt=plistlib.FMT_XML)


def _extract_dsym_and_strip(
    binary_path: Path,
    *,
    label: str,
    out_dir: Path,
    extract_dsym: bool,
    strip_symbols: bool,
) -> Path | None:
    dsym_zip: Path | None = None
    if extract_dsym:
        dsymutil = _find_tool(("macos-dsymutil", "dsymutil"))
        dsym_bundle = out_dir / f"{label}.dSYM"
        if dsym_bundle.exists():
            shutil.rmtree(dsym_bundle)
        proc = run_cmd([dsymutil, str(binary_path), "-o", str(dsym_bundle)], check=False, capture=True)
        if proc.returncode == 0 and dsym_bundle.exists():
            dsym_zip = _zip_directory(dsym_bundle, out_dir / f"{label}.dSYM.zip")
            shutil.rmtree(dsym_bundle)
            log(f"Extracted debug symbols to {dsym_zip.name}")
        else:
            log(f"Note: dsymutil skipped or produced no symbols for {binary_path.name}")

    if strip_symbols:
        strip_bin = _find_tool(("macos-strip", "llvm-strip", "strip"))
        run_cmd([strip_bin, "-x", str(binary_path)], check=False)

    return dsym_zip


def _assemble_bundle_from_binary(
    binary_src: Path,
    *,
    dest_bundle: Path,
    req: PackageRequest,
    arch_label: str,
    dsym_out_dir: Path,
) -> Path | None:
    if dest_bundle.exists():
        shutil.rmtree(dest_bundle)

    exe_name = req.app_name
    if req.bundle_type == "framework":
        # Standard macOS versioned framework layout: Versions/A/{Bin,Resources/Info.plist} + symlinks
        ver_a = dest_bundle / "Versions" / "A"
        res_dir = ver_a / "Resources"
        res_dir.mkdir(parents=True, exist_ok=True)
        exe_dest = ver_a / exe_name
        shutil.copy2(binary_src, exe_dest)
        ensure_executable(exe_dest)
        os.symlink("A", dest_bundle / "Versions" / "Current")
        os.symlink(f"Versions/Current/{exe_name}", dest_bundle / exe_name)
        os.symlink("Versions/Current/Resources", dest_bundle / "Resources")
        plist_dest = res_dir / "Info.plist"
    else:
        macos_dir = dest_bundle / "Contents" / "MacOS"
        res_dir = dest_bundle / "Contents" / "Resources"
        macos_dir.mkdir(parents=True, exist_ok=True)
        res_dir.mkdir(parents=True, exist_ok=True)
        exe_dest = macos_dir / exe_name
        shutil.copy2(binary_src, exe_dest)
        ensure_executable(exe_dest)
        plist_dest = dest_bundle / "Contents" / "Info.plist"

    dsym_zip = _extract_dsym_and_strip(
        exe_dest,
        label=f"{req.app_name}-{arch_label}",
        out_dir=dsym_out_dir,
        extract_dsym=req.extract_dsym,
        strip_symbols=req.strip_symbols,
    )

    icon_file = ""
    if req.icon_path:
        build_icns(req.icon_path, res_dir / "AppIcon.icns")
        icon_file = "AppIcon.icns"

    if req.resources_dir:
        src_res = Path(req.resources_dir)
        if not src_res.is_dir():
            raise CrossMacOSError(f"resources-dir not found: {src_res}")
        for item in src_res.iterdir():
            dst = res_dir / item.name
            if item.is_dir():
                shutil.copytree(item, dst, symlinks=True, dirs_exist_ok=True)
            else:
                shutil.copy2(item, dst)

    _write_info_plist(plist_dest, req=req, executable_name=exe_name, icon_file=icon_file)
    return dsym_zip


def _embed_frameworks(source: Path, bundle: Path, arches: set[str]) -> None:
    source = source.resolve()
    dest = bundle / "Contents" / "Frameworks"
    if not source.is_dir() or dest.resolve().is_relative_to(source):
        raise CrossMacOSError(f"Invalid frameworks-dir: {source}")

    # Preserve versioned frameworks without allowing links outside the staged tree.
    for path in source.rglob("*"):
        if path.is_symlink():
            try:
                target = path.resolve(strict=True)
            except (OSError, RuntimeError) as exc:
                raise CrossMacOSError(f"Broken framework symlink: {path}") from exc
            if path.readlink().is_absolute() or not target.is_relative_to(source):
                raise CrossMacOSError(f"Unsafe framework symlink: {path}")

    for item in source.iterdir():
        if item.suffix == ".framework" and item.is_dir():
            binary = item / item.stem
        elif item.suffix == ".dylib" and item.is_file():
            binary = item
        else:
            raise CrossMacOSError(f"Expected a .framework or .dylib in frameworks-dir: {item}")
        try:
            info = inspect_macho(binary)
        except (OSError, ValueError) as exc:
            raise CrossMacOSError(f"Cannot inspect embedded library: {binary}") from exc
        if any(sl.filetype != MH_DYLIB for sl in info.slices):
            raise CrossMacOSError(f"Expected a dynamic library: {binary}")
        missing = arches.difference(info.arches)
        if missing:
            raise CrossMacOSError(f"{binary} missing architectures: {', '.join(sorted(missing))}")

    shutil.copytree(source, dest, symlinks=True)


def _merge_universal_binary(arm64_path: Path, x64_path: Path, dest: Path) -> Path:
    lipo = _find_tool(("macos-lipo", "llvm-lipo", "lipo"))
    dest.parent.mkdir(parents=True, exist_ok=True)
    run_cmd([lipo, "-create", str(arm64_path), str(x64_path), "-output", str(dest)])
    ensure_executable(dest)
    return dest


def run_package(req: PackageRequest) -> dict[str, str]:
    """Execute the complete packaging, signing, notarization, and verification pipeline."""
    if req.bundle_type not in ("app", "plugin", "framework", "binary"):
        raise CrossMacOSError(
            f"Unsupported bundle-type: {req.bundle_type!r} (expected app, plugin, framework, or binary)"
        )
    if req.bundle_type == "binary":
        if req.app_bundle:
            raise CrossMacOSError("bundle-type 'binary' requires arm64-binary and/or x64-binary, not app-bundle")
        if req.frameworks_dir or req.icon_path or req.resources_dir or req.info_plist_extra:
            raise CrossMacOSError(
                "bundle-type 'binary' does not support frameworks-dir, icon-path, resources-dir, or info-plist-extra"
            )
        if req.build_pkg and not req.bundle_id:
            raise CrossMacOSError("bundle-id is required when build-pkg is enabled for bundle-type 'binary'")
    elif not req.bundle_id and not (req.build_xcframework and not (req.arm64_binary or req.x64_binary or req.app_bundle)):
        raise CrossMacOSError("Both app-name and bundle-id are required")

    if req.app_bundle and (req.resources_dir or req.info_plist_extra):
        raise CrossMacOSError(
            "app-bundle cannot be combined with resources-dir or info-plist-extra. "
            "Add resources and plist entries to the prebuilt bundle before packaging."
        )
    if req.frameworks_dir and (req.app_bundle or req.bundle_type != "app" or not (req.arm64_binary or req.x64_binary)):
        raise CrossMacOSError("frameworks-dir requires an app built from binaries")
    out_dir = Path(req.out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    outputs: dict[str, str] = {}
    if req.archive_format not in ("", "zip", "tar.gz"):
        raise CrossMacOSError("archive-format must be zip or tar.gz")
    if req.archive_format and not (req.app_bundle or req.arm64_binary or req.x64_binary):
        raise CrossMacOSError("archive-format requires a bundle or binary")
    archive_paths: list[str] = []
    archive_checksums: list[str] = []
    app_paths: list[str] = []
    binary_paths: list[str] = []
    dmg_paths: list[str] = []
    pkg_paths: list[str] = []
    dsym_paths: list[str] = []
    notary_submission_ids: list[str] = []

    is_signed = (req.signing.identity or "adhoc").strip().lower() not in ("none", "skip", "unsigned")
    ext = _default_extension(req.bundle_type, req.bundle_extension)

    # Pure XCFramework-only invocation
    if req.build_xcframework and not (req.arm64_binary or req.x64_binary or req.app_bundle):
        specs = [parse_slice_spec_string(s) for s in req.xcframework_slices if s.strip()]
        fwk_name = req.xcframework_name or f"{req.app_name}.xcframework"
        if not fwk_name.endswith(".xcframework"):
            fwk_name += ".xcframework"
        xcfwk_path, zip_path, checksum = create_xcframework(specs, out_dir / fwk_name, zip_output=True)
        if is_signed:
            sign_artifact(xcfwk_path, req.signing)
        if req.verify:
            verify_xcframework(xcfwk_path)
        outputs["xcframework-path"] = str(xcfwk_path)
        outputs["xcframework-zip-path"] = str(zip_path or "")
        outputs["xcframework-checksum"] = checksum
        for k, v in outputs.items():
            set_output(k, v)
        return outputs

    # Determine bundle build variants: [(arch_label, expected_arches, binary_or_none)]
    variants: list[tuple[str, set[str], Path | None]] = []
    if req.app_bundle:
        src_bundle = Path(req.app_bundle).resolve()
        if not src_bundle.is_dir():
            raise CrossMacOSError(f"app-bundle directory not found: {src_bundle}")
        # Detect arch from existing main executable if possible
        arches: set[str] = set()
        plist_p = src_bundle / "Contents" / "Info.plist"
        if plist_p.is_file():
            with plist_p.open("rb") as fh:
                exe = plistlib.load(fh).get("CFBundleExecutable", "")
            exe_p = src_bundle / "Contents" / "MacOS" / exe
            if exe_p.is_file():
                arches = set(inspect_macho(exe_p).arches)
        label = "universal" if len(arches) > 1 else (next(iter(arches), "arm64"))
        variants.append((label, arches, None))
    else:
        has_arm = bool(req.arm64_binary)
        has_x64 = bool(req.x64_binary)
        if not has_arm and not has_x64:
            raise CrossMacOSError("Provide at least one of arm64-binary, x64-binary, or app-bundle")
        if req.universal:
            if not (has_arm and has_x64):
                raise CrossMacOSError("universal: 'true' requires both arm64-binary and x64-binary")
            variants.append(("universal", {"arm64", "x86_64"}, None))
        else:
            if has_arm:
                variants.append(("arm64", {"arm64"}, Path(req.arm64_binary).resolve()))
            if has_x64:
                variants.append(("x64", {"x86_64"}, Path(req.x64_binary).resolve()))

    built_bundles: list[tuple[str, set[str], Path]] = []

    with tempfile.TemporaryDirectory(prefix="macos-pkg-work-") as tmp:
        tmp_dir = Path(tmp)
        for label, expected_arches, bin_path in variants:
            if req.bundle_type == "binary":
                variant_stage = out_dir / f"binary-{label}"
                if variant_stage.exists():
                    shutil.rmtree(variant_stage)
                variant_stage.mkdir(parents=True, exist_ok=True)
                dest_bin = variant_stage / req.app_name

                if label == "universal":
                    _merge_universal_binary(
                        Path(req.arm64_binary).resolve(),
                        Path(req.x64_binary).resolve(),
                        dest_bin,
                    )
                else:
                    assert bin_path is not None
                    if not bin_path.is_file():
                        raise CrossMacOSError(f"Binary not found: {bin_path}")
                    shutil.copy2(bin_path, dest_bin)
                    ensure_executable(dest_bin)

                dsym_zip = _extract_dsym_and_strip(
                    dest_bin,
                    label=f"{req.app_name}-{label}",
                    out_dir=out_dir,
                    extract_dsym=req.extract_dsym,
                    strip_symbols=req.strip_symbols,
                )
                if dsym_zip:
                    dsym_paths.append(str(dsym_zip))

                sign_macho_binary(dest_bin, req.signing, verify=False)
                if req.verify:
                    errors = verify_macho_binary(
                        dest_bin,
                        expected_arches=expected_arches or None,
                        require_signed=is_signed,
                    )
                    if errors:
                        raise CrossMacOSError("Mach-O verification failed:\n  - " + "\n  - ".join(errors))

                binary_paths.append(str(dest_bin))

                if req.archive_format:
                    target = out_dir / f"{req.app_name}-{req.version}-{label}.{req.archive_format}"
                    write_bundle_archive(dest_bin, target)
                    if req.notarize and req.archive_format == "zip":
                        sub_id = notarize_artifact(target, req.notary, staple=False)
                        if sub_id:
                            notary_submission_ids.append(sub_id)
                    archive_paths.append(str(target))
                    archive_checksums.append(sha256_file(target))

                if req.build_dmg:
                    if req.dmg_out and len(variants) == 1:
                        dmg_target = Path(req.dmg_out).resolve()
                    else:
                        dmg_target = out_dir / f"{req.app_name}-{req.version}-{label}.dmg"
                    create_udzo_dmg(
                        variant_stage,
                        dmg_target,
                        volume_name=req.app_name,
                        include_applications_symlink=False,
                    )
                    sign_artifact(dmg_target, req.signing)
                    if req.notarize:
                        sub_id = notarize_and_staple(dmg_target, req.notary)
                        if sub_id:
                            notary_submission_ids.append(sub_id)
                    if req.verify:
                        verify_dmg(dmg_target)
                    dmg_paths.append(str(dmg_target))
                    outputs[f"dmg-{label}-path"] = str(dmg_target)

                if req.build_pkg:
                    install_loc = req.pkg_install_location or "/usr/local/bin"
                    pkg_target = out_dir / f"{req.app_name}-{req.version}-{label}.pkg"
                    scripts_path = Path(req.pkg_scripts_dir).resolve() if req.pkg_scripts_dir else None
                    create_flat_pkg(
                        payload_root=variant_stage,
                        pkg_out_path=pkg_target,
                        bundle_id=req.bundle_id,
                        version=req.version,
                        title=req.app_name,
                        install_location=install_loc,
                        scripts_dir=scripts_path,
                        arches=sorted(expected_arches) if expected_arches else None,
                    )
                    inst_cfg = req.installer_signing or req.signing
                    sign_artifact(pkg_target, inst_cfg)
                    if req.notarize:
                        sub_id = notarize_and_staple(pkg_target, req.notary)
                        if sub_id:
                            notary_submission_ids.append(sub_id)
                    if req.verify:
                        verify_pkg(pkg_target)
                    pkg_paths.append(str(pkg_target))
                continue

            variant_stage = out_dir / f"bundle-{label}"
            variant_stage.mkdir(parents=True, exist_ok=True)
            dest_bundle = variant_stage / f"{req.app_name}{ext}"

            if req.app_bundle:
                if dest_bundle.exists():
                    shutil.rmtree(dest_bundle)
                shutil.copytree(Path(req.app_bundle).resolve(), dest_bundle, symlinks=True)
                if req.icon_path:
                    res_dir = dest_bundle / "Contents" / "Resources"
                    res_dir.mkdir(parents=True, exist_ok=True)
                    build_icns(req.icon_path, res_dir / "AppIcon.icns")
            else:
                if label == "universal":
                    merged = _merge_universal_binary(
                        Path(req.arm64_binary).resolve(),
                        Path(req.x64_binary).resolve(),
                        tmp_dir / f"{req.app_name}-universal",
                    )
                    src_bin = merged
                else:
                    assert bin_path is not None
                    if not bin_path.is_file():
                        raise CrossMacOSError(f"Binary not found: {bin_path}")
                    src_bin = bin_path

                dsym_zip = _assemble_bundle_from_binary(
                    src_bin,
                    dest_bundle=dest_bundle,
                    req=req,
                    arch_label=label,
                    dsym_out_dir=out_dir,
                )
                if dsym_zip:
                    dsym_paths.append(str(dsym_zip))

            if req.frameworks_dir:
                _embed_frameworks(Path(req.frameworks_dir), dest_bundle, expected_arches)
            sign_bundle(dest_bundle, req.signing)
            if req.verify:
                verify_bundle(
                    dest_bundle,
                    expected_arches=expected_arches or None,
                    require_signed=is_signed,
                    rcodesign_bin=req.signing.rcodesign_bin,
                )

            app_paths.append(str(dest_bundle))
            built_bundles.append((label, expected_arches, dest_bundle))

            if req.archive_format:
                target = out_dir / f"{req.app_name}-{req.version}-{label}.{req.archive_format}"
                write_bundle_archive(dest_bundle, target)
                archive_paths.append(str(target))
                archive_checksums.append(sha256_file(target))

            # DMG
            if req.build_dmg and req.bundle_type != "framework":
                if req.dmg_out and len(variants) == 1:
                    dmg_target = Path(req.dmg_out).resolve()
                else:
                    dmg_target = out_dir / f"{req.app_name}-{req.version}-{label}.dmg"
                create_udzo_dmg(
                    variant_stage,
                    dmg_target,
                    volume_name=req.app_name,
                    include_applications_symlink=(req.bundle_type == "app"),
                )
                sign_artifact(dmg_target, req.signing)
                if req.notarize:
                    sub_id = notarize_and_staple(dmg_target, req.notary)
                    if sub_id:
                        notary_submission_ids.append(sub_id)
                if req.verify:
                    verify_dmg(dmg_target)
                dmg_paths.append(str(dmg_target))
                outputs[f"dmg-{label}-path"] = str(dmg_target)

            # Flat .pkg
            if req.build_pkg:
                install_loc = req.pkg_install_location or (
                    "/Library/Audio/Plug-Ins/VST3" if ext.lower() == ".vst3" else "/Applications"
                )
                pkg_target = out_dir / f"{req.app_name}-{req.version}-{label}.pkg"
                scripts_path = Path(req.pkg_scripts_dir).resolve() if req.pkg_scripts_dir else None
                create_flat_pkg(
                    payload_root=variant_stage,
                    pkg_out_path=pkg_target,
                    bundle_id=req.bundle_id,
                    version=req.version,
                    title=req.app_name,
                    install_location=install_loc,
                    scripts_dir=scripts_path,
                    arches=sorted(expected_arches) if expected_arches else None,
                )
                inst_cfg = req.installer_signing or req.signing
                sign_artifact(pkg_target, inst_cfg)
                if req.notarize:
                    sub_id = notarize_and_staple(pkg_target, req.notary)
                    if sub_id:
                        notary_submission_ids.append(sub_id)
                if req.verify:
                    verify_pkg(pkg_target)
                pkg_paths.append(str(pkg_target))

    # Optional XCFramework alongside bundle build
    if req.build_xcframework:
        if req.xcframework_slices:
            specs = [parse_slice_spec_string(s) for s in req.xcframework_slices if s.strip()]
        else:
            specs = [parse_slice_spec_string(str(b)) for (_l, _a, b) in built_bundles]
        fwk_name = req.xcframework_name or f"{req.app_name}.xcframework"
        if not fwk_name.endswith(".xcframework"):
            fwk_name += ".xcframework"
        xcfwk_path, zip_path, checksum = create_xcframework(specs, out_dir / fwk_name, zip_output=True)
        if is_signed:
            sign_artifact(xcfwk_path, req.signing)
        if req.verify:
            verify_xcframework(xcfwk_path)
        outputs["xcframework-path"] = str(xcfwk_path)
        outputs["xcframework-zip-path"] = str(zip_path or "")
        outputs["xcframework-checksum"] = checksum

    if archive_paths:
        outputs["archive-paths"] = "\n".join(archive_paths)
        outputs["archive-checksums"] = "\n".join(archive_checksums)
    if binary_paths:
        outputs["binary-path"] = binary_paths[0]
        outputs["binary-paths"] = "\n".join(binary_paths)
    if notary_submission_ids:
        outputs["notary-submission-ids"] = "\n".join(notary_submission_ids)
    outputs["app-path"] = app_paths[0] if app_paths else ""
    outputs["app-paths"] = "\n".join(app_paths)
    outputs["dmg-paths"] = "\n".join(dmg_paths)
    outputs["pkg-paths"] = "\n".join(pkg_paths)
    outputs["dsym-paths"] = "\n".join(dsym_paths)

    for k, v in outputs.items():
        set_output(k, v)
    return outputs
