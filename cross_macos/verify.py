"""Static structural and signature verifier for macOS .app, plugin, .dmg, .pkg, and .xcframework artifacts."""

from __future__ import annotations

import gzip
import os
import plistlib
import shutil
import stat
import struct
import xml.etree.ElementTree as ET
import zlib
from pathlib import Path

from .common import CrossMacOSError, log, run_cmd
from .macho import inspect_archive_arches, inspect_macho, is_ar_archive, is_macho_file


def _verify_embedded_superblob(path: Path, slice_offset: int, sig_off: int, sig_size: int) -> str | None:
    """Validate Apple CSMAGIC_EMBEDDED_SIGNATURE (0xFADE0CC0) + CodeDirectory (0xFADE0C02)."""
    with path.open("rb") as fh:
        fh.seek(slice_offset + sig_off)
        blob = fh.read(min(sig_size, 4096))
    if len(blob) < 12:
        return "embedded signature SuperBlob is truncated"
    magic, length, count = struct.unpack_from(">III", blob, 0)
    if magic != 0xFADE0CC0:
        return f"unexpected signature SuperBlob magic 0x{magic:08x} (expected 0xfade0cc0)"
    if length > sig_size or count == 0:
        return f"invalid signature SuperBlob header (length={length}, sig_size={sig_size}, count={count})"
    has_cd = False
    for idx in range(count):
        entry_off = 12 + idx * 8
        if entry_off + 8 > len(blob):
            break
        slot_type, blob_off = struct.unpack_from(">II", blob, entry_off)
        if slot_type == 0:  # CSSLOT_CODEDIRECTORY
            with path.open("rb") as fh:
                fh.seek(slice_offset + sig_off + blob_off)
                cd_magic_raw = fh.read(4)
            if len(cd_magic_raw) == 4 and struct.unpack(">I", cd_magic_raw)[0] == 0xFADE0C02:
                has_cd = True
                break
    if not has_cd:
        return "embedded signature SuperBlob is missing a valid CodeDirectory (0xfade0c02)"
    return None


def verify_macho_binary(
    path: Path,
    *,
    expected_arches: set[str] | None = None,
    require_signed: bool = False,
) -> list[str]:
    errors: list[str] = []
    if not path.is_file():
        return [f"Binary not found: {path}"]
    try:
        info = inspect_macho(path)
    except Exception as exc:
        return [f"{path.name}: invalid Mach-O ({exc})"]

    arches = set(info.arches)
    if not arches:
        errors.append(f"{path.name}: Mach-O has zero slices")
    if expected_arches and not expected_arches.issubset(arches):
        errors.append(f"{path.name}: expected arches {sorted(expected_arches)}, found {sorted(arches)}")

    for sl in info.slices:
        if not sl.linkedit_is_last:
            errors.append(f"{path.name} ({sl.arch}): __LINKEDIT is not the final Mach-O segment")
        if require_signed:
            if not sl.has_code_signature:
                errors.append(f"{path.name} ({sl.arch}): missing LC_CODE_SIGNATURE")
            elif not sl.code_sig_within_bounds:
                errors.append(f"{path.name} ({sl.arch}): LC_CODE_SIGNATURE bounds exceed slice size")
            else:
                sb_err = _verify_embedded_superblob(path, sl.offset, sl.code_sig_off, sl.code_sig_size)
                if sb_err:
                    errors.append(f"{path.name} ({sl.arch}): {sb_err}")
    return errors


def verify_bundle(
    bundle_path: Path,
    *,
    expected_arches: set[str] | None = None,
    require_signed: bool = False,
    check_nested_arches: bool = False,
    rcodesign_bin: str = "rcodesign",
) -> None:
    """Verify .app / plugin / .framework structure, Mach-O integrity, permissions, and signature."""
    errors: list[str] = []
    if not bundle_path.is_dir():
        raise CrossMacOSError(f"Bundle directory not found: {bundle_path}")

    is_framework = bundle_path.suffix.lower() == ".framework"
    plist_path = (
        bundle_path / "Versions" / "A" / "Resources" / "Info.plist"
        if is_framework and (bundle_path / "Versions" / "A" / "Resources" / "Info.plist").is_file()
        else bundle_path / "Resources" / "Info.plist"
        if is_framework and (bundle_path / "Resources" / "Info.plist").is_file()
        else bundle_path / "Contents" / "Info.plist"
    )
    if not plist_path.is_file():
        errors.append(f"{bundle_path.name}: missing Info.plist at {plist_path}")
        plist_data = {}
    else:
        try:
            with plist_path.open("rb") as fh:
                plist_data = plistlib.load(fh)
        except Exception as exc:
            errors.append(f"{bundle_path.name}: malformed Info.plist ({exc})")
            plist_data = {}

    exe_name = plist_data.get("CFBundleExecutable")
    if not exe_name:
        errors.append(f"{bundle_path.name}: Info.plist missing CFBundleExecutable")
    else:
        if is_framework:
            exe_path = (
                bundle_path / "Versions" / "A" / exe_name
                if (bundle_path / "Versions" / "A" / exe_name).is_file()
                else bundle_path / exe_name
            )
        else:
            exe_path = bundle_path / "Contents" / "MacOS" / exe_name
        if not exe_path.is_file():
            errors.append(f"{bundle_path.name}: CFBundleExecutable missing at {exe_path}")
        else:
            mode = stat.S_IMODE(exe_path.stat().st_mode)
            if (mode & 0o111) == 0:
                errors.append(f"{bundle_path.name}: main executable lacks +x permission ({oct(mode)})")
            errors.extend(
                verify_macho_binary(exe_path, expected_arches=expected_arches, require_signed=require_signed)
            )

    # Scan all Mach-O binaries inside the bundle for __LINKEDIT and signature hygiene
    macho_files: list[Path] = []
    for root, _dirs, files in os.walk(bundle_path):
        for fname in files:
            fp = Path(root) / fname
            if fp.is_symlink() or not is_macho_file(fp):
                continue
            macho_files.append(fp)
            nested = verify_macho_binary(
                fp, require_signed=require_signed,
                expected_arches=expected_arches if check_nested_arches else None,
            )
            errors.extend(f"{fp.relative_to(bundle_path)}: {message}" for message in nested)

    if require_signed:
        code_res = (
            bundle_path / "Versions" / "A" / "_CodeSignature" / "CodeResources"
            if is_framework and (bundle_path / "Versions" / "A").is_dir()
            else bundle_path / "Contents" / "_CodeSignature" / "CodeResources"
        )
        if not code_res.is_file():
            errors.append(f"{bundle_path.name}: missing _CodeSignature/CodeResources")
        rc = rcodesign_bin if Path(rcodesign_bin).is_file() else (shutil.which(rcodesign_bin) or "")
        if rc:
            # Parse embedded signatures via rcodesign (print-signature-info works for both ad-hoc and Developer ID)
            for mf in macho_files:
                proc = run_cmd([rc, "print-signature-info", str(mf)], check=False, capture=True)
                if proc.returncode != 0 or "code_directory" not in (proc.stdout or "").lower() and "codedirectory" not in (proc.stdout or "").lower() and "identifier" not in (proc.stdout or "").lower():
                    errors.append(
                        f"{mf.name}: rcodesign signature inspection failed: {(proc.stderr or proc.stdout).strip()}"
                    )

    if errors:
        raise CrossMacOSError("Bundle verification failed:\n  - " + "\n  - ".join(errors))
    log(f"Verified bundle {bundle_path.name} OK")


def verify_dmg(dmg_path: Path) -> None:
    """Verify UDIF .dmg koly trailer, XML plist, and blkx mish partition entries."""
    if not dmg_path.is_file():
        raise CrossMacOSError(f"DMG not found: {dmg_path}")
    size = dmg_path.stat().st_size
    if size < 512:
        raise CrossMacOSError(f"DMG too small ({size} bytes): {dmg_path}")

    with dmg_path.open("rb") as fh:
        fh.seek(size - 512)
        koly = fh.read(512)
        magic, ver, hdr_size = struct.unpack_from(">4sII", koly, 0)
        if magic != b"koly" or ver != 4 or hdr_size != 512:
            raise CrossMacOSError(f"{dmg_path.name}: invalid UDIF koly trailer (magic={magic!r}, ver={ver})")
        data_off, data_len = struct.unpack_from(">QQ", koly, 24)
        xml_off, xml_len = struct.unpack_from(">QQ", koly, 216)
        if xml_off + xml_len > size - 512:
            raise CrossMacOSError(f"{dmg_path.name}: UDIF XML plist exceeds file bounds")
        if data_off + data_len > xml_off:
            raise CrossMacOSError(f"{dmg_path.name}: UDIF data fork overlaps XML plist")
        fh.seek(xml_off)
        xml_bytes = fh.read(xml_len)

    plist_obj = plistlib.loads(xml_bytes)
    blkx = plist_obj.get("resource-fork", {}).get("blkx", [])
    if not blkx:
        raise CrossMacOSError(f"{dmg_path.name}: UDIF plist contains no blkx entries")
    for entry in blkx:
        data = entry.get("Data", b"")
        if len(data) < 204 or data[:4] != b"mish":
            raise CrossMacOSError(f"{dmg_path.name}: invalid mish block in blkx {entry.get('Name')!r}")

    log(f"Verified UDIF DMG {dmg_path.name} ({len(blkx)} blkx partition(s), {size / 1048576:.2f} MiB) OK")


def verify_pkg(pkg_path: Path) -> None:
    """Verify Flat .pkg XAR header, XML TOC, Distribution, PackageInfo, Payload, and Bom."""
    if not pkg_path.is_file():
        raise CrossMacOSError(f"PKG not found: {pkg_path}")
    with pkg_path.open("rb") as fh:
        hdr = fh.read(28)
        if len(hdr) < 28:
            raise CrossMacOSError(f"{pkg_path.name}: truncated XAR header")
        magic, hdr_size, _ver, toc_comp_len, _toc_uncomp_len, _cksum = struct.unpack(">4sHHQQI", hdr)
        if magic != b"xar!":
            raise CrossMacOSError(f"{pkg_path.name}: invalid XAR magic {magic!r}")
        if hdr_size > 28:
            fh.read(hdr_size - 28)
        toc_xml = zlib.decompress(fh.read(toc_comp_len))
        heap_start = hdr_size + toc_comp_len

        root = ET.fromstring(toc_xml)
        names: dict[str, tuple[int, int]] = {}
        for el in root.iter("file"):
            n = el.findtext("name")
            data_el = el.find("data")
            if n and data_el is not None:
                names[n] = (
                    int(data_el.findtext("offset", "0")),
                    int(data_el.findtext("length", "0")),
                )

        required = ("Distribution", "PackageInfo", "Payload", "Bom")
        missing = [r for r in required if r not in names]
        if missing:
            raise CrossMacOSError(f"{pkg_path.name}: missing flat pkg members: {', '.join(missing)}")

        # Validate Bom magic
        bom_off, bom_len = names["Bom"]
        fh.seek(heap_start + bom_off)
        bom_head = fh.read(min(8, bom_len))
        if bom_head != b"BOMStore":
            raise CrossMacOSError(f"{pkg_path.name}: Bom member has invalid magic {bom_head!r}")

        # Validate Payload is valid gzipped CPIO
        pay_off, pay_len = names["Payload"]
        fh.seek(heap_start + pay_off)
        pay_raw = fh.read(pay_len)
        decompressed = gzip.decompress(pay_raw)
        if not decompressed.startswith(b"070707"):
            raise CrossMacOSError(f"{pkg_path.name}: Payload is not an odc CPIO archive")

    log(f"Verified Flat .pkg {pkg_path.name} ({pkg_path.stat().st_size / 1048576:.2f} MiB) OK")


def verify_xcframework(xcfwk_path: Path) -> None:
    """Verify .xcframework Info.plist and slice libraries."""
    if not xcfwk_path.is_dir():
        raise CrossMacOSError(f"XCFramework not found: {xcfwk_path}")
    plist_file = xcfwk_path / "Info.plist"
    if not plist_file.is_file():
        raise CrossMacOSError(f"{xcfwk_path.name}: missing Info.plist")
    with plist_file.open("rb") as fh:
        data = plistlib.load(fh)
    if data.get("CFBundlePackageType") != "XFWK":
        raise CrossMacOSError(f"{xcfwk_path.name}: unexpected CFBundlePackageType={data.get('CFBundlePackageType')!r}")
    libs = data.get("AvailableLibraries", [])
    if not libs:
        raise CrossMacOSError(f"{xcfwk_path.name}: AvailableLibraries is empty")

    for entry in libs:
        lib_id = entry["LibraryIdentifier"]
        lib_rel = entry["LibraryPath"]
        bin_rel = entry.get("BinaryPath", lib_rel)
        target_bin = xcfwk_path / lib_id / bin_rel
        if not target_bin.exists():
            # Versioned macOS framework fallback
            alt = xcfwk_path / lib_id / lib_rel / "Versions" / "Current" / Path(bin_rel).name
            if alt.exists():
                target_bin = alt
            else:
                raise CrossMacOSError(f"{xcfwk_path.name}: missing slice binary {target_bin}")
        declared_arches = set(entry.get("SupportedArchitectures", []))
        if is_ar_archive(target_bin):
            found_arches = inspect_archive_arches(target_bin)
        elif is_macho_file(target_bin):
            found_arches = set(inspect_macho(target_bin).arches)
        else:
            raise CrossMacOSError(f"{xcfwk_path.name}: slice {target_bin} is not Mach-O or archive")
        if declared_arches and not declared_arches.issubset(found_arches):
            raise CrossMacOSError(
                f"{xcfwk_path.name}/{lib_id}: declared arches {sorted(declared_arches)}, found {sorted(found_arches)}"
            )
    log(f"Verified XCFramework {xcfwk_path.name} ({len(libs)} slice(s)) OK")
