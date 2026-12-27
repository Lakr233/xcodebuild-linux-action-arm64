import plistlib
import struct
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from cross_macos.common import CrossMacOSError
from cross_macos.entitlements import check_entitlements


class EntitlementTests(unittest.TestCase):
    @patch("cross_macos.entitlements.inspect_macho")
    def test_each_slice_and_value_type(self, inspect):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "tool"
            expected = Path(tmp) / "required.plist"
            expected.write_bytes(plistlib.dumps({"flag": True}))
            def blob(value):
                xml = plistlib.dumps({"flag": value, "extra": "ok"})
                return struct.pack(">7I", 0xFADE0CC0, len(xml)+28, 1, 5, 20, 0xFADE7171, len(xml)+8) + xml
            valid = blob(True)
            slices = inspect.return_value.slices = [
                SimpleNamespace(arch=arch, offset=i*len(valid), code_sig_off=0,
                                code_sig_size=len(valid), code_sig_within_bounds=True)
                for i, arch in enumerate(("arm64", "x86_64"))]
            path.write_bytes(valid * 2)
            check_entitlements(path, expected)
            for bad in (blob(1), valid[:16]):
                path.write_bytes(valid + bad)
                slices[1].code_sig_size = len(bad)
                with self.assertRaises(CrossMacOSError):
                    check_entitlements(path, expected)
