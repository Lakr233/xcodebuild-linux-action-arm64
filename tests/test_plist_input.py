import plistlib
import tempfile
import unittest
from pathlib import Path

from cross_macos.common import CrossMacOSError
from cross_macos.package import PackageRequest, _write_info_plist


class PlistInputTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.source = Path(tmp.name) / "custom.plist"
        self.dest = Path(tmp.name) / "Info.plist"
        self.req = PackageRequest("Demo", "org.example.demo", info_plist_extra=str(self.source))

    def test_formats_and_precedence(self):
        custom = {"CFBundleDisplayName": "Custom", "CFBundleURLTypes": [{"CFBundleURLSchemes": ["demo"]}]}
        for fmt in (plistlib.FMT_XML, plistlib.FMT_BINARY):
            with self.subTest(fmt=fmt):
                self.source.write_bytes(plistlib.dumps(custom, fmt=fmt))
                _write_info_plist(self.dest, req=self.req, executable_name="Demo")
                data = plistlib.loads(self.dest.read_bytes())
                self.assertEqual(data["CFBundleExecutable"], "Demo")
                for key, value in custom.items():
                    self.assertEqual(data[key], value)
                self.dest.unlink()

    def test_invalid_input_does_not_write_output(self):
        for raw in (None, b"broken", b"<plist><dict>", plistlib.dumps([])):
            with self.subTest(raw=raw):
                if raw is not None:
                    self.source.write_bytes(raw)
                with self.assertRaisesRegex(CrossMacOSError, "info-plist-extra"):
                    _write_info_plist(self.dest, req=self.req, executable_name="Demo")
                self.assertFalse(self.dest.exists())
