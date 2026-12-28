"""Tests for SDK-free setup (--skip-sdk), standalone CLI signing/packaging, and non-stapled ZIP notarization."""

from __future__ import annotations

from contextlib import redirect_stderr
from io import StringIO
import os
import stat
import subprocess
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from cross_macos import __main__ as cli_main
from cross_macos.common import CrossMacOSError
from cross_macos.package import PackageRequest, run_package
from cross_macos.signing import NotaryConfig, SigningConfig, notarize_artifact, sign_macho_binary
from cross_macos.tools import ReleaseToolsBins
from test_cross_macos import _make_synthetic_macho64


class TestSkipSdkSetup(unittest.TestCase):
    def test_skip_sdk_without_rcodesign_skips_apple_sdk(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            lipo_bin = root / "llvm-lipo-18"
            lipo_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            os.chmod(lipo_bin, 0o755)

            out_file = root / "github_output"
            path_file = root / "github_path"
            env_file = root / "github_env"
            work_dir = root / "work"

            fake_bins = ReleaseToolsBins(
                llvm_lipo=lipo_bin,
                llvm_strip=None,
                dsymutil=None,
                rcodesign=None,
            )

            with (
                patch.dict(
                    os.environ,
                    {
                        "GITHUB_OUTPUT": str(out_file),
                        "GITHUB_PATH": str(path_file),
                        "GITHUB_ENV": str(env_file),
                    },
                    clear=False,
                ),
                patch.object(cli_main, "provision_release_tools", return_value=fake_bins) as prov_rel,
                patch.object(cli_main, "fetch_or_locate_sdk") as fetch_sdk,
            ):
                rc = cli_main.main(["setup", "--skip-sdk", "--no-install-rcodesign", "--work-dir", str(work_dir)])
                self.assertEqual(rc, 0)
                fetch_sdk.assert_not_called()
                prov_rel.assert_called_once()
                self.assertFalse(prov_rel.call_args.kwargs["install_rcodesign"])

            self.assertTrue((work_dir / "bin" / "lipo").is_file())
            self.assertTrue((work_dir / "bin" / "macos-lipo").is_file())
            self.assertFalse((work_dir / "bin" / "codesign").exists())
            outputs = out_file.read_text(encoding="utf-8")
            self.assertIn("lipo-path=", outputs)
            self.assertNotIn("rcodesign-path=", outputs)

    def test_skip_sdk_with_rcodesign_exports_shim_and_env(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            lipo_bin = root / "llvm-lipo"
            rcodesign_bin = root / "rcodesign"
            for p in (lipo_bin, rcodesign_bin):
                p.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                os.chmod(p, 0o755)

            out_file = root / "github_output"
            env_file = root / "github_env"
            work_dir = root / "work"
            fake_bins = ReleaseToolsBins(
                llvm_lipo=lipo_bin,
                llvm_strip=lipo_bin,
                dsymutil=None,
                rcodesign=rcodesign_bin,
            )

            with (
                patch.dict(
                    os.environ,
                    {"GITHUB_OUTPUT": str(out_file), "GITHUB_ENV": str(env_file)},
                    clear=False,
                ),
                patch.object(cli_main, "provision_release_tools", return_value=fake_bins),
            ):
                rc = cli_main.main(["setup", "--skip-sdk", "--work-dir", str(work_dir)])
                self.assertEqual(rc, 0)

            self.assertTrue((work_dir / "bin" / "lipo").is_file())
            self.assertTrue((work_dir / "bin" / "macos-strip").is_file())
            self.assertTrue((work_dir / "bin" / "codesign").is_file())
            self.assertIn("MACOS_CROSS_RCODESIGN=", env_file.read_text(encoding="utf-8"))
            outputs = out_file.read_text(encoding="utf-8")
            self.assertIn("rcodesign-path=", outputs)
            self.assertIn("codesign-shim-path=", outputs)

    def test_skip_sdk_rejects_sdk_source_inputs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rc = cli_main.main(["setup", "--skip-sdk", "--local-sdk-path", tmp])
            self.assertEqual(rc, 1)


class TestStandaloneSignAndNotarize(unittest.TestCase):
    def test_sign_macho_binary_staged_copy_uses_0600_password_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "tool"
            out = root / "tool-signed"
            p12 = root / "cert.p12"
            ent = root / "ent.plist"
            raw_macho = _make_synthetic_macho64()
            src.write_bytes(raw_macho)
            os.chmod(src, 0o755)
            p12.write_bytes(b"fake-p12")
            ent.write_text("<plist/>", encoding="utf-8")

            captured_cmd: list[str] = []
            seen_pw: list[tuple[str, int]] = []

            def fake_run_cmd(argv, **kwargs):
                captured_cmd.extend(str(a) for a in argv)
                pw_idx = captured_cmd.index("--p12-password-file") + 1
                pw_file = Path(captured_cmd[pw_idx])
                seen_pw.append((pw_file.read_text(encoding="utf-8"), stat.S_IMODE(pw_file.stat().st_mode)))
                return subprocess.CompletedProcess(argv, 0, "", "")

            cfg = SigningConfig(
                identity="Developer ID Application: Example",
                p12_file=str(p12),
                p12_password="super-secret-password",
                entitlements_path=str(ent),
                rcodesign_bin="rcodesign",
            )

            with (
                patch("cross_macos.signing._resolve_rcodesign", return_value="rcodesign"),
                patch("cross_macos.signing.run_cmd", side_effect=fake_run_cmd),
                patch("cross_macos.signing.verify_macho_binary", return_value=[]),
            ):
                result = sign_macho_binary(src, cfg, output_path=out, verify=True)

            self.assertEqual(result, out.resolve())
            self.assertEqual(src.read_bytes(), raw_macho)
            self.assertTrue(out.is_file())
            self.assertNotIn("super-secret-password", " ".join(captured_cmd))
            self.assertIn("--code-signature-flags", captured_cmd)
            self.assertIn("--entitlements-xml-path", captured_cmd)
            self.assertIn("--timestamp-url", captured_cmd)
            self.assertEqual(seen_pw, [("super-secret-password", 0o600)])

            # Refuses to overwrite existing output unless overwrite=True
            with (
                patch("cross_macos.signing._resolve_rcodesign", return_value="rcodesign"),
                self.assertRaises(CrossMacOSError),
            ):
                sign_macho_binary(src, cfg, output_path=out)

    def test_sign_macho_binary_rejects_non_macho_and_failed_verify_does_not_publish(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            not_macho = root / "plain.txt"
            not_macho.write_text("hello", encoding="utf-8")
            with self.assertRaises(CrossMacOSError):
                sign_macho_binary(not_macho, SigningConfig())

            src = root / "tool"
            out = root / "failed-out"
            src.write_bytes(_make_synthetic_macho64())
            with (
                patch("cross_macos.signing._resolve_rcodesign", return_value="rcodesign"),
                patch("cross_macos.signing.run_cmd", return_value=subprocess.CompletedProcess([], 0, "", "")),
                patch("cross_macos.signing.verify_macho_binary", return_value=["missing LC_CODE_SIGNATURE"]),
                self.assertRaises(CrossMacOSError),
            ):
                sign_macho_binary(src, SigningConfig(), output_path=out, verify=True)
            self.assertFalse(out.exists())

    def test_notarize_zip_waits_without_staple_and_handles_missing_uuid(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive = root / "cli.zip"
            bad_zip = root / "broken.zip"
            key_file = root / "asc.json"
            key_file.write_text("{}", encoding="utf-8")
            bad_zip.write_text("not a zip", encoding="utf-8")
            with zipfile.ZipFile(archive, "w") as zf:
                zf.writestr("demo-cli", b"bin")

            cfg = NotaryConfig(api_key_path=str(key_file))
            uid = "12345678-1234-1234-1234-1234567890ab"

            with self.assertRaises(CrossMacOSError):
                notarize_artifact(bad_zip, cfg)
            with self.assertRaises(CrossMacOSError):
                notarize_artifact(archive, cfg, staple=True)
            with self.assertRaises(CrossMacOSError):
                notarize_artifact(
                    archive,
                    NotaryConfig(key_id="K", issuer_id="I", private_key="P", api_key_path=str(key_file)),
                )

            with (
                patch("cross_macos.signing._resolve_rcodesign", return_value="rcodesign"),
                patch(
                    "cross_macos.signing.run_cmd",
                    return_value=subprocess.CompletedProcess([], 0, "", f"created submission ID: {uid}\n"),
                ) as run_mock,
            ):
                got = notarize_artifact(archive, cfg)
                self.assertEqual(got, uid)
                cmd = run_mock.call_args.args[0]
                self.assertIn("--wait", cmd)
                self.assertNotIn("--staple", cmd)

            # Successful exit without matching UUID string still succeeds gracefully
            with (
                patch("cross_macos.signing._resolve_rcodesign", return_value="rcodesign"),
                patch(
                    "cross_macos.signing.run_cmd",
                    return_value=subprocess.CompletedProcess([], 0, "accepted\n", ""),
                ),
            ):
                self.assertIsNone(notarize_artifact(archive, cfg))

            # Non-zero exit includes parsed submission ID in error message
            with (
                patch("cross_macos.signing._resolve_rcodesign", return_value="rcodesign"),
                patch(
                    "cross_macos.signing.run_cmd",
                    return_value=subprocess.CompletedProcess([], 1, "", f"created submission ID: {uid}\ninvalid"),
                ),
                self.assertRaisesRegex(CrossMacOSError, uid),
            ):
                notarize_artifact(archive, cfg)


class TestBinaryPackageMode(unittest.TestCase):
    def test_prebuilt_bundle_rejects_ignored_inputs_before_staging(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app = root / "Demo.app"
            app.mkdir()
            out = root / "out"
            args = [
                "package", "--app-name", "Demo", "--bundle-id", "org.example.demo",
                "--app-bundle", str(app), "--out-dir", str(out),
                "--codesign-identity", "none", "--no-build-dmg", "--no-verify",
            ]
            for option in ("--resources-dir", "--info-plist-extra"):
                with self.subTest(option=option), redirect_stderr(StringIO()) as err:
                    self.assertEqual(cli_main.main([*args, option, str(root / "extra")]), 1)
                    self.assertIn("app-bundle", err.getvalue())
                    self.assertIn(option[2:], err.getvalue())
                    self.assertFalse(out.exists())
            self.assertEqual(cli_main.main(args), 0)
            self.assertTrue((out / "bundle-arm64" / "Demo.app").is_dir())

    def test_package_binary_mode_stages_archives_and_notarizes_zip_without_staple(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "src-arm64"
            raw = _make_synthetic_macho64()
            src.write_bytes(raw)
            os.chmod(src, 0o755)
            out_dir = root / "out"
            key_file = root / "asc.json"
            key_file.write_text("{}", encoding="utf-8")
            uid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"

            req = PackageRequest(
                app_name="mycli",
                bundle_type="binary",
                version="2.0.0",
                arm64_binary=str(src),
                out_dir=str(out_dir),
                strip_symbols=False,
                archive_format="zip",
                build_dmg=False,
                signing=SigningConfig(identity="none"),
                notarize=True,
                notary=NotaryConfig(api_key_path=str(key_file)),
                verify=True,
            )

            with patch("cross_macos.package.notarize_artifact", return_value=uid) as notarize_mock:
                outputs = run_package(req)

            self.assertEqual(src.read_bytes(), raw)
            bin_path = Path(outputs["binary-path"])
            self.assertTrue(bin_path.is_file())
            self.assertEqual(bin_path.name, "mycli")
            self.assertEqual(outputs["notary-submission-ids"], uid)
            notarize_mock.assert_called_once()
            self.assertFalse(notarize_mock.call_args.kwargs["staple"])

            zip_path = Path(outputs["archive-paths"])
            self.assertTrue(zip_path.is_file())
            with zipfile.ZipFile(zip_path, "r") as zf:
                info = zf.getinfo("mycli")
                mode = (info.external_attr >> 16) & 0o777
                self.assertEqual(mode & 0o111, 0o111)

    def test_package_binary_mode_pkg_requires_bundle_id_and_uses_usr_local_bin(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "src-arm64"
            src.write_bytes(_make_synthetic_macho64())

            with self.assertRaises(CrossMacOSError):
                run_package(
                    PackageRequest(
                        app_name="mycli",
                        bundle_type="binary",
                        arm64_binary=str(src),
                        out_dir=str(root / "out1"),
                        strip_symbols=False,
                        build_dmg=False,
                        build_pkg=True,
                        signing=SigningConfig(identity="none"),
                    )
                )

            outputs = run_package(
                PackageRequest(
                    app_name="mycli",
                    bundle_id="dev.owngoal.mycli",
                    bundle_type="binary",
                    arm64_binary=str(src),
                    out_dir=str(root / "out2"),
                    strip_symbols=False,
                    build_dmg=False,
                    build_pkg=True,
                    signing=SigningConfig(identity="none"),
                    verify=True,
                )
            )
            self.assertTrue(Path(outputs["pkg-paths"]).is_file())


if __name__ == "__main__":
    unittest.main()
