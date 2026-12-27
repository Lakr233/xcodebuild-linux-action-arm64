"""Pure-Python Apple .xcframework builder (frameworks, dylibs, or static libraries + headers)."""

from __future__ import annotations

import os
import plistlib
import shutil
import zipfile
from dataclasses import dataclass
from pathlib import Path

from .common import CrossMacOSError, log, sha256_file
from .macho import inspect_archive_arches, inspect_macho, is_ar_archive, is_macho_file


@dataclass
class SliceSpec:
    library_path: Path
    headers_path: Path | None = None
    platform: str = ""          # macos, ios, tvos, watchos, xros
    platform_variant: str = ""  # simulator, maccatalyst, or ""
    dsym_path: Path | None = None


def _detect_slice_binary(lib_path: Path) -> Path:
    if lib_path.is_dir() and lib_path.suffix.lower() == ".framework":
        # macOS versioned framework or flat iOS framework
        candidates = [
            lib_path / "Versions" / "Current" / lib_path.stem,
            lib_path / "Versions" / "A" / lib_path.stem,
            lib_path / lib_path.stem,
        ]
        for cand in candidates:
            if cand.is_file():
                return cand
        raise CrossMacOSError(f"Cannot locate binary inside framework: {lib_path}")
    if lib_path.is_file():
        return lib_path
    raise CrossMacOSError(f"XCFramework slice path not found: {lib_path}")


def _inspect_slice_meta(lib_path: Path, explicit_platform: str, explicit_variant: str) -> tuple[list[str], str, str]:
    bin_path = _detect_slice_binary(lib_path)
    arches: list[str] = []
    detected_plat = ""

    if is_ar_archive(bin_path):
        arches = sorted(inspect_archive_arches(bin_path))
    elif is_macho_file(bin_path):
        info = inspect_macho(bin_path)
        arches = sorted({s.arch for s in info.slices})
        for s in info.slices:
            if s.platform:
                detected_plat = s.platform
                break
    else:
        raise CrossMacOSError(f"Unsupported XCFramework binary (not Mach-O or archive): {bin_path}")

    if not arches:
        raise CrossMacOSError(f"Could not detect architectures for XCFramework slice: {lib_path}")

    plat_raw = (explicit_platform or detected_plat or "macos").lower()
    variant = explicit_variant.lower()
    if plat_raw.endswith("-simulator"):
        plat = plat_raw[: -len("-simulator")]
        variant = variant or "simulator"
    elif plat_raw == "maccatalyst":
        plat = "ios"
        variant = variant or "maccatalyst"
    else:
        plat = plat_raw

    return arches, plat, variant


def _slice_identifier(platform: str, arches: list[str], variant: str) -> str:
    base = f"{platform}-{'_'.join(sorted(arches))}"
    return f"{base}-{variant}" if variant else base


def parse_slice_spec_string(spec: str) -> SliceSpec:
    """Parse a slice spec formatted as 'path[:headers=<dir>][:platform=<plat>][:variant=<var>][:dsym=<dir>]'."""
    parts = [p for p in spec.strip().split(";") if p.strip()]
    if not parts:
        raise CrossMacOSError(f"Empty XCFramework slice spec: {spec!r}")
    lib = Path(parts[0])
    headers: Path | None = None
    plat = ""
    variant = ""
    dsym: Path | None = None
    for kv in parts[1:]:
        if "=" not in kv:
            continue
        k, v = kv.split("=", 1)
        k = k.strip().lower()
        v = v.strip()
        if k == "headers" and v:
            headers = Path(v)
        elif k == "platform":
            plat = v
        elif k == "variant":
            variant = v
        elif k == "dsym" and v:
            dsym = Path(v)
    return SliceSpec(library_path=lib, headers_path=headers, platform=plat, platform_variant=variant, dsym_path=dsym)


def create_xcframework(
    slices: list[SliceSpec],
    out_path: Path,
    *,
    zip_output: bool = True,
) -> tuple[Path, Path | None, str]:
    """Build an .xcframework bundle and optionally zip it + return (xcfwk_path, zip_path, sha256)."""
    if not slices:
        raise CrossMacOSError("At least one slice is required to build an .xcframework")

    if out_path.exists():
        shutil.rmtree(out_path)
    out_path.mkdir(parents=True, exist_ok=True)

    available_libraries: list[dict[str, object]] = []
    seen_ids: set[str] = set()

    for sl in slices:
        arches, plat, variant = _inspect_slice_meta(sl.library_path, sl.platform, sl.platform_variant)
        lib_id = _slice_identifier(plat, arches, variant)
        if lib_id in seen_ids:
            raise CrossMacOSError(f"Duplicate XCFramework slice identifier: {lib_id}")
        seen_ids.add(lib_id)

        slice_dir = out_path / lib_id
        slice_dir.mkdir(parents=True, exist_ok=True)

        dest_lib = slice_dir / sl.library_path.name
        if sl.library_path.is_dir():
            shutil.copytree(sl.library_path, dest_lib, symlinks=True)
        else:
            shutil.copy2(sl.library_path, dest_lib)

        entry: dict[str, object] = {
            "BinaryPath": (
                f"{sl.library_path.name}/{sl.library_path.stem}"
                if sl.library_path.is_dir() and sl.library_path.suffix.lower() == ".framework"
                else sl.library_path.name
            ),
            "LibraryIdentifier": lib_id,
            "LibraryPath": sl.library_path.name,
            "SupportedArchitectures": arches,
            "SupportedPlatform": plat,
        }
        if variant:
            entry["SupportedPlatformVariant"] = variant

        if sl.headers_path and sl.headers_path.is_dir():
            dest_hdr = slice_dir / "Headers"
            shutil.copytree(sl.headers_path, dest_hdr, symlinks=True)
            entry["HeadersPath"] = "Headers"

        if sl.dsym_path and sl.dsym_path.exists():
            dsyms_dir = slice_dir / "dSYMs"
            dsyms_dir.mkdir(parents=True, exist_ok=True)
            dest_dsym = dsyms_dir / sl.dsym_path.name
            if sl.dsym_path.is_dir():
                shutil.copytree(sl.dsym_path, dest_dsym, symlinks=True)
            else:
                shutil.copy2(sl.dsym_path, dest_dsym)
            entry["DebugSymbolsPath"] = "dSYMs"

        available_libraries.append(entry)

    plist_data = {
        "AvailableLibraries": available_libraries,
        "CFBundlePackageType": "XFWK",
        "XCFrameworkFormatVersion": "1.0",
    }
    with (out_path / "Info.plist").open("wb") as fh:
        plistlib.dump(plist_data, fh, fmt=plistlib.FMT_XML)

    zip_path: Path | None = None
    checksum = ""
    if zip_output:
        zip_path = out_path.with_name(f"{out_path.name}.zip")
        with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
            base = out_path.parent
            for root, dirs, files in os.walk(out_path):
                dirs.sort()
                files.sort()
                for d in dirs:
                    dp = Path(root) / d
                    if dp.is_symlink():
                        zi = zipfile.ZipInfo(dp.relative_to(base).as_posix())
                        zi.create_system = 3
                        zi.external_attr = (0o120777 << 16)
                        zf.writestr(zi, os.readlink(dp))
                for f in files:
                    fp = Path(root) / f
                    arc = fp.relative_to(base).as_posix()
                    if fp.is_symlink():
                        zi = zipfile.ZipInfo(arc)
                        zi.create_system = 3
                        zi.external_attr = (0o120777 << 16)
                        zf.writestr(zi, os.readlink(fp))
                    else:
                        zf.write(fp, arc)
        checksum = sha256_file(zip_path)
        log(f"Created {out_path.name} + {zip_path.name} (sha256={checksum[:16]}...)")
    else:
        log(f"Created {out_path.name} ({len(available_libraries)} slice(s))")

    return out_path, zip_path, checksum
