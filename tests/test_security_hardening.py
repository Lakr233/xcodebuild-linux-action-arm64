"""Security hardening unit tests: argv secret avoidance, URL sanitization/scheme checks, and ZipSlip blocking."""

from __future__ import annotations

import io
import stat
import subprocess
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from cross_macos.apple_clt import _http_open, _safe_extract_zip, _sanitize_url_for_log
from cross_macos.common import CrossMacOSError
from cross_macos.signing import NotaryConfig, SigningConfig, notarize_artifact, sign_artifact, sign_bundle


class SecurityHardeningTests(unittest.TestCase):
    def test_p12_password_passed_via_0600_file_not_argv(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            p12 = root / "cert.p12"
            p12.write_bytes(b"p12data")
            target = root / "tool"
            target.write_bytes(b"macho")
            seen_cmds: list[list[str]] = []

            def fake_run_cmd(argv, **_kwargs):
                seen_cmds.append([str(a) for a in argv])
                pw_idx = argv.index("--p12-password-file") + 1
                pw_path = Path(argv[pw_idx])
                self.assertEqual(stat.S_IMODE(pw_path.stat().st_mode), 0o600)
                self.assertEqual(stat.S_IMODE(pw_path.parent.stat().st_mode), 0o700)
                self.assertEqual(pw_path.read_text(encoding="utf-8"), "s3cr3t-pass")

            with patch("cross_macos.signing._resolve_rcodesign", return_value="/usr/bin/rcodesign"), patch(
                "cross_macos.signing.run_cmd", side_effect=fake_run_cmd
            ):
                sign_artifact(
                    target,
                    SigningConfig(
                        identity="Developer ID Application: Test",
                        p12_file=str(p12),
                        p12_password="s3cr3t-pass",
                    ),
                )

            self.assertEqual(len(seen_cmds), 1)
            self.assertIn("--p12-password-file", seen_cmds[0])
            self.assertNotIn("--p12-password", seen_cmds[0])
            self.assertNotIn("s3cr3t-pass", " ".join(seen_cmds[0]))

            self.assertTrue(p12.is_file())
            self.assertFalse(Path(seen_cmds[0][seen_cmds[0].index("--p12-password-file") + 1]).parent.exists())

    @patch("cross_macos.signing._resolve_rcodesign", return_value="rcodesign")
    def test_inline_credentials_removed_without_action_post(self, _resolve):
        with tempfile.TemporaryDirectory() as tmp:
            app = Path(tmp) / "Example.app"
            app.mkdir()
            dmg = Path(tmp) / "Example.dmg"
            dmg.touch()
            cfg = SigningConfig(identity="developer-id", p12_base64="ZmFrZQ==", p12_password="fake")
            notary = NotaryConfig(key_id="id", issuer_id="issuer", private_key="fixture")

            for operation, target, config, expected in (
                (sign_bundle, app, cfg, 2),
                (sign_artifact, dmg, cfg, 2),
                (notarize_artifact, dmg, notary, 1),
            ):
                for fail in (False, True):
                    paths = []

                    def run(argv, **kwargs):
                        for flag in ("--p12-file", "--p12-password-file", "--api-key-path"):
                            if flag in argv:
                                path = Path(argv[argv.index(flag) + 1])
                                self.assertTrue(path.is_file())
                                paths.append(path)
                        if fail:
                            raise OSError("tool failed")
                        return subprocess.CompletedProcess(argv, 0, "", "")

                    with self.subTest(operation=operation.__name__, fail=fail), patch(
                        "cross_macos.signing.run_cmd", side_effect=run
                    ):
                        if fail:
                            with self.assertRaisesRegex(OSError, "tool failed"):
                                operation(target, config)
                        else:
                            operation(target, config)
                        self.assertEqual(len(paths), expected)
                        for path in paths:
                            self.assertFalse(path.parent.exists())

    def test_partial_staging_failure_removes_both_directories(self):
        cfg = SigningConfig(identity="developer-id", p12_base64="ZmFrZQ==", p12_password="fake")
        with (
            patch("cross_macos.signing._resolve_rcodesign", return_value="rcodesign"),
            patch("cross_macos.signing.register_cleanup_path") as register,
            patch("cross_macos.signing.atomic_write_text", side_effect=OSError("disk full")),
            self.assertRaisesRegex(OSError, "disk full"),
        ):
            sign_artifact(Path("example.dmg"), cfg)
        self.assertEqual(register.call_count, 2)
        for call in register.call_args_list:
            self.assertFalse(call.args[0].exists())

    def test_url_scheme_and_log_sanitization(self) -> None:
        self.assertEqual(
            _sanitize_url_for_log("https://user:secret@example.org:8443/sdk.zip?token=abc#frag"),
            "https://example.org:8443/sdk.zip",
        )
        for bad_url in ("file:///etc/passwd", "ftp://example.org/sdk.zip", "http://example.org/sdk.zip"):
            with self.subTest(url=bad_url), self.assertRaises(CrossMacOSError):
                _http_open(bad_url)

    def test_zipslip_and_escaping_symlink_blocked(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            z_traversal = root / "bad-traversal.zip"
            with zipfile.ZipFile(z_traversal, "w") as zf:
                zf.writestr("../escape.txt", "boom")
            with self.assertRaisesRegex(CrossMacOSError, "Unsafe path traversal"):
                _safe_extract_zip(z_traversal, root / "out1")

            z_sym = root / "bad-symlink.zip"
            with zipfile.ZipFile(z_sym, "w") as zf:
                zi = zipfile.ZipInfo("MacOSX.sdk/link")
                zi.create_system = 3
                zi.external_attr = 0o120777 << 16
                zf.writestr(zi, "../../etc/passwd")
            with self.assertRaisesRegex(CrossMacOSError, "Symlink escapes"):
                _safe_extract_zip(z_sym, root / "out2")


if __name__ == "__main__":
    unittest.main()
