from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from cross_macos import signing as cli


class SignCLI(unittest.TestCase):
    @patch.object(cli, "_resolve_rcodesign", return_value="rcodesign")
    @patch.object(cli, "inspect_macho")
    @patch.object(cli, "verify_macho_binary", return_value=[])
    @patch.object(cli, "_sign_single")
    def test_stage(self, sign, verify, inspect, resolve):
        with tempfile.TemporaryDirectory() as d:
            src, out = Path(d)/"original", Path(d)/"signed"
            src.write_bytes(b"original")
            inspect.return_value.slices = [unittest.mock.Mock(filetype=cli.MH_EXECUTE)]
            cfg = cli.SigningConfig(identity="developer-id", p12_file=str(src), p12_password="test",
                                    entitlements_path="rights.plist")
            sign.side_effect = lambda path, **kw: path.write_bytes(b"signed")
            cli.sign_copy(src, out, cfg)
            self.assertEqual(src.read_bytes(), b"original")
            self.assertEqual(out.read_bytes(), b"signed")
            self.assertTrue(sign.call_args.kwargs["hardened_runtime"])
            self.assertEqual(sign.call_args.kwargs["entitlements_path"], "rights.plist")
            self.assertFalse(sign.call_args.kwargs["p12_password_file"].exists())
            with self.assertRaises(cli.CrossMacOSError):
                cli.sign_copy(src, out, cfg)
            verify.return_value = ["invalid"]
            with self.assertRaises(cli.CrossMacOSError):
                cli.sign_copy(src, Path(d)/"failed", cfg)
            self.assertFalse((Path(d)/"failed").exists())
