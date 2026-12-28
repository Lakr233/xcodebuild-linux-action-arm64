"""Clean-room unit test suite for cross_macos modules and dist/post.mjs."""

from __future__ import annotations

import io
import lzma
import os
import plistlib
import shutil
import stat
import struct
import subprocess
import tempfile
import unittest
import zlib
from pathlib import Path

from cross_macos.apple_clt import (
    extract_cpio_stream,
    fetch_or_locate_sdk,
    iter_pbzx_chunks,
    read_xar_member_span,
)
from cross_macos.common import CrossMacOSError, parse_bool
from cross_macos.dmg import create_udzo_dmg
from cross_macos.icns import build_icns
from cross_macos.macho import (
    CPU_TYPE_ARM64,
    CPU_TYPE_X86_64,
    FAT_MAGIC,
    LC_BUILD_VERSION,
    LC_CODE_SIGNATURE,
    LC_SEGMENT_64,
    MH_EXECUTE,
    MH_MAGIC_64,
    inspect_macho,
    is_macho_file,
)
from cross_macos.pkg import build_odc_cpio_gz, build_xar_archive, create_flat_pkg, _PkgEntry
from cross_macos.signing import collect_bottom_up_targets, fix_bundle_permissions
from cross_macos.verify import verify_bundle, verify_dmg, verify_pkg, verify_xcframework
from cross_macos.wrappers import translate_codesign_args, translate_ld64_args
from cross_macos.xcframework import SliceSpec, create_xcframework

REPO_ROOT = Path(__file__).resolve().parent.parent


def _make_synthetic_macho64(
    cputype: int = CPU_TYPE_ARM64,
    *,
    filetype: int = MH_EXECUTE,
    signed: bool = False,
    linkedit_last: bool = True,
    platform_id: int = 1,
) -> bytes:
    """Build a minimal structurally valid 64-bit Mach-O binary for parser/verifier tests."""
    cmds = bytearray()
    ncmds = 0

    def add_seg(name: str, fileoff: int, filesize: int) -> None:
        nonlocal ncmds
        seg = struct.pack(
            "<II16sQQQQIIII",
            LC_SEGMENT_64,
            72,
            name.encode("ascii").ljust(16, b"\x00"),
            0x100000000,
            max(0x4000, filesize),
            fileoff,
            filesize,
            5,
            5,
            0,
            0,
        )
        cmds.extend(seg)
        ncmds += 1

    # LC_BUILD_VERSION (24 bytes)
    cmds.extend(struct.pack("<IIIIII", LC_BUILD_VERSION, 24, platform_id, 0x000D0000, 0x000F0000, 0))
    ncmds += 1

    if linkedit_last:
        add_seg("__TEXT", 0, 512)
        add_seg("__LINKEDIT", 512, 256)
    else:
        add_seg("__LINKEDIT", 0, 512)
        add_seg("__DATA", 512, 256)

    if signed:
        cmds.extend(struct.pack("<IIII", LC_CODE_SIGNATURE, 16, 640, 128))
        ncmds += 1

    hdr = struct.pack("<IIIIIIII", MH_MAGIC_64, cputype, 0, filetype, ncmds, len(cmds), 0, 0)
    raw = bytearray(hdr + cmds)
    if len(raw) < 768:
        raw.extend(b"\x00" * (768 - len(raw)))
    return bytes(raw)


def _make_fat_macho(slices: list[tuple[int, bytes]]) -> bytes:
    header_size = 8 + 20 * len(slices)
    offset = ((header_size + 4095) // 4096) * 4096
    buf = bytearray()
    buf.extend(struct.pack(">II", FAT_MAGIC, len(slices)))
    placed: list[tuple[int, bytes]] = []
    for cputype, blob in slices:
        buf.extend(struct.pack(">IIIII", cputype, 0, offset, len(blob), 12))
        placed.append((offset, blob))
        offset = ((offset + len(blob) + 4095) // 4096) * 4096
    for off, blob in placed:
        if len(buf) < off:
            buf.extend(b"\x00" * (off - len(buf)))
        buf.extend(blob)
    return bytes(buf)


def _make_minimal_png(width: int = 128, height: int = 128) -> bytes:
    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    raw_scanlines = b"".join(b"\x00" + (b"\x20\x80\xff\xff" * width) for _ in range(height))
    idat = zlib.compress(raw_scanlines)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", idat) + chunk(b"IEND", b"")


class TestMachO(unittest.TestCase):
    def test_thin_and_fat_inspection(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p_arm = Path(td) / "bin-arm64"
            p_arm.write_bytes(_make_synthetic_macho64(CPU_TYPE_ARM64, signed=True))
            self.assertTrue(is_macho_file(p_arm))
            info = inspect_macho(p_arm)
            self.assertFalse(info.is_fat)
            self.assertEqual(info.arches, ["arm64"])
            self.assertTrue(info.slices[0].linkedit_is_last)
            self.assertTrue(info.slices[0].has_code_signature)
            self.assertTrue(info.slices[0].code_sig_within_bounds)
            self.assertEqual(info.slices[0].platform, "macos")
            self.assertEqual(info.slices[0].minos, "13.0")

            p_fat = Path(td) / "bin-univ"
            p_fat.write_bytes(
                _make_fat_macho(
                    [
                        (CPU_TYPE_ARM64, _make_synthetic_macho64(CPU_TYPE_ARM64)),
                        (CPU_TYPE_X86_64, _make_synthetic_macho64(CPU_TYPE_X86_64)),
                    ]
                )
            )
            finfo = inspect_macho(p_fat)
            self.assertTrue(finfo.is_fat)
            self.assertEqual(set(finfo.arches), {"arm64", "x86_64"})

    def test_bad_linkedit_order_detected(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "bad"
            p.write_bytes(_make_synthetic_macho64(CPU_TYPE_ARM64, linkedit_last=False))
            info = inspect_macho(p)
            self.assertFalse(info.slices[0].linkedit_is_last)


class TestCltStreamingExtractor(unittest.TestCase):
    def test_xar_pbzx_cpio_selective_extract(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src = root / "src"
            (src / "Library/Developer/CommandLineTools/SDKs/MacOSX15.sdk/usr/include").mkdir(parents=True)
            (src / "Library/Developer/CommandLineTools/SDKs/MacOSX15.sdk/usr/include/stdio.h").write_text("/* ok */\n")
            (src / "Library/Developer/CommandLineTools/usr/bin").mkdir(parents=True)
            (src / "Library/Developer/CommandLineTools/usr/bin/ignored").write_bytes(b"BIG" * 100)

            entries = [
                _PkgEntry("Library/Developer/CommandLineTools/SDKs/MacOSX15.sdk/usr/include", "include", "", "dir", stat.S_IFDIR | 0o755, 0, 0),
                _PkgEntry(
                    "Library/Developer/CommandLineTools/SDKs/MacOSX15.sdk/usr/include/stdio.h",
                    "stdio.h",
                    "",
                    "file",
                    stat.S_IFREG | 0o644,
                    9,
                    0,
                    src_path=src / "Library/Developer/CommandLineTools/SDKs/MacOSX15.sdk/usr/include/stdio.h",
                ),
                _PkgEntry(
                    "Library/Developer/CommandLineTools/usr/bin/ignored",
                    "ignored",
                    "",
                    "file",
                    stat.S_IFREG | 0o755,
                    300,
                    0,
                    src_path=src / "Library/Developer/CommandLineTools/usr/bin/ignored",
                ),
            ]
            # Build raw odc cpio, compress inside PBZX, wrap in XAR
            import gzip
            raw_cpio = gzip.decompress(build_odc_cpio_gz(entries))
            xz_chunk = lzma.compress(raw_cpio)
            pbzx = b"pbzx" + struct.pack(">QQQ", 0x01000000, len(raw_cpio), len(xz_chunk)) + xz_chunk
            pkg = root / "test.pkg"
            build_xar_archive({"Payload": pbzx}, pkg)

            with pkg.open("rb") as fh:
                off, length, _ = read_xar_member_span(fh, "Payload")
                fh.seek(off)
                out_dir = root / "out"
                extracted = extract_cpio_stream(
                    iter_pbzx_chunks(fh, limit_bytes=length),
                    out_dir,
                    map_path=lambda r: r.split("SDKs/", 1)[1] if "SDKs/" in r else None,
                )
            self.assertTrue((out_dir / "MacOSX15.sdk/usr/include/stdio.h").is_file())
            self.assertFalse((out_dir / "ignored").exists())
            self.assertEqual(len(extracted), 1)

    def test_license_guard(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaises(CrossMacOSError):
                fetch_or_locate_sdk(cache_dir=Path(td) / "sdk", accept_apple_sdk_license=False)


class TestWrappers(unittest.TestCase):
    def test_ld64_translation(self) -> None:
        args = translate_ld64_args(
            ["-ld_classic", "-object_path_lto", "/tmp/lto.o", "-macosx_version_min", "14.0", "foo.o", "-o", "foo"],
            arch="arm64",
            sdk_path="/sdk/MacOSX.sdk",
            sdk_version="15.5",
            deployment_target="13.0",
            clang_rt_path=None,
        )
        self.assertNotIn("-ld_classic", args)
        self.assertNotIn("-object_path_lto", args)
        self.assertNotIn("/tmp/lto.o", args)
        self.assertIn("-syslibroot", args)
        self.assertEqual(args[:8], ["-arch", "arm64", "-syslibroot", "/sdk/MacOSX.sdk", "-platform_version", "macos", "14.0", "15.5"])

    def test_codesign_shim_rejects_implicit_or_named_signing(self) -> None:
        name = "Developer ID Application: Example"
        for args in (["--sign", name], ["-s", name], ["--sign=" + name], ["-fs", name], []):
            with self.subTest(args=args), self.assertRaisesRegex(CrossMacOSError, "ad-hoc"):
                translate_codesign_args([*args, "--timestamp", "My.app"])

    def test_codesign_shim_translation(self) -> None:
        self.assertEqual(
            translate_codesign_args(["-s", "-", "--force", "--options", "runtime", "--entitlements", "ent.plist", "My.app"]),
            ["sign", "--code-signature-flags", "runtime", "--entitlements-xml-path", "ent.plist", "My.app"],
        )
        self.assertEqual(translate_codesign_args(["-v", "--deep", "My.app"]), ["print-signature-info", "My.app"])
        self.assertEqual(translate_codesign_args(["-d", "-v", "My.app"]), ["print-signature-info", "My.app"])
        with tempfile.TemporaryDirectory() as td:
            app = Path(td) / "Real.app"
            (app / "Contents/MacOS").mkdir(parents=True)
            exe = app / "Contents/MacOS/Real"
            exe.write_bytes(b"macho")
            with (app / "Contents/Info.plist").open("wb") as fh:
                plistlib.dump({"CFBundleExecutable": "Real"}, fh)
            self.assertEqual(translate_codesign_args(["-v", str(app)]), ["print-signature-info", str(exe)])


class TestPackagingFormats(unittest.TestCase):
    def test_icns_generation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            png = Path(td) / "icon.png"
            png.write_bytes(_make_minimal_png(128, 128))
            icns = build_icns(png, Path(td) / "AppIcon.icns")
            data = icns.read_bytes()
            self.assertEqual(data[:4], b"icns")
            total = struct.unpack(">I", data[4:8])[0]
            self.assertEqual(total, len(data))

    def test_dmg_pkg_and_xcframework_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            stage = root / "stage"
            app = stage / "Demo.app"
            (app / "Contents/MacOS").mkdir(parents=True)
            (app / "Contents/Resources").mkdir(parents=True)
            (app / "Contents/Frameworks/Helper.framework/Versions/A").mkdir(parents=True)

            main_bin = app / "Contents/MacOS/Demo"
            main_bin.write_bytes(_make_synthetic_macho64(CPU_TYPE_ARM64, signed=True))
            os.chmod(main_bin, 0o644)  # intentionally missing +x to test fix_bundle_permissions

            nested_dylib = app / "Contents/Frameworks/libfoo.dylib"
            nested_dylib.write_bytes(_make_synthetic_macho64(CPU_TYPE_ARM64, signed=True))
            os.chmod(nested_dylib, 0o644)

            with (app / "Contents/Info.plist").open("wb") as fh:
                plistlib.dump(
                    {
                        "CFBundleExecutable": "Demo",
                        "CFBundleIdentifier": "com.example.demo",
                        "CFBundleName": "Demo",
                        "CFBundleShortVersionString": "1.2.3",
                    },
                    fh,
                )

            # Create many files to also exercise multi-leaf HFS+ Catalog B-tree index nodes!
            res_many = app / "Contents/Resources/data"
            res_many.mkdir()
            for idx in range(90):
                (res_many / f"asset_{idx:03d}.txt").write_text(f"payload-{idx}\n")

            fixed = fix_bundle_permissions(app)
            self.assertEqual(fixed, 2)
            targets = collect_bottom_up_targets(app)
            self.assertEqual(targets[-1], app.resolve())
            self.assertLess(targets.index(nested_dylib.resolve()), targets.index(app.resolve()))

            # Static bundle verify (rcodesign disabled here since binary is synthetic)
            verify_bundle(app, expected_arches={"arm64"}, require_signed=False)

            # Pure-Python UDIF DMG
            dmg_path = root / "Demo.dmg"
            create_udzo_dmg(stage, dmg_path, volume_name="Demo", include_applications_symlink=True)
            verify_dmg(dmg_path)

            # Pure-Python Flat .pkg
            pkg_path = root / "Demo.pkg"
            create_flat_pkg(
                payload_root=stage,
                pkg_out_path=pkg_path,
                bundle_id="com.example.demo",
                version="1.2.3",
                title="Demo",
                install_location="/Applications",
                arches=["arm64"],
            )
            verify_pkg(pkg_path)

            # Pure-Python XCFramework
            hdrs = root / "headers"
            hdrs.mkdir()
            (hdrs / "demo.h").write_text("int demo(void);\n")
            lib_arm = root / "libdemo.dylib"
            lib_arm.write_bytes(_make_synthetic_macho64(CPU_TYPE_ARM64))
            xc_path, xc_zip, xc_sha = create_xcframework(
                [SliceSpec(library_path=lib_arm, headers_path=hdrs, platform="macos")],
                root / "Demo.xcframework",
            )
            self.assertTrue(xc_zip is not None and xc_zip.is_file())
            self.assertEqual(len(xc_sha), 64)
            verify_xcframework(xc_path)


class TestPostScrubber(unittest.TestCase):
    def test_node_post_scrub_safe_and_forbidden(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")
        with tempfile.TemporaryDirectory() as td:
            victim = Path(td) / "ephemeral-sdk"
            victim.mkdir()
            (victim / "secret.p12").write_bytes(b"secret")
            env = os.environ.copy()
            env["STATE_CLEANUP_PATHS"] = f"{victim}\n/tmp\n/\n"
            proc = subprocess.run([node, str(REPO_ROOT / "dist/post.mjs")], env=env, capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertFalse(victim.exists())
            self.assertIn("Skipping unsafe cleanup path: /tmp", proc.stdout)

    def test_parse_bool(self) -> None:
        self.assertTrue(parse_bool("true"))
        self.assertFalse(parse_bool("false"))
        self.assertTrue(parse_bool("", default=True))


if __name__ == "__main__":
    unittest.main()
