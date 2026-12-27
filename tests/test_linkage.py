import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from cross_macos.common import CrossMacOSError
from cross_macos.linkage import audit_linkage


class LinkageTests(unittest.TestCase):
    @patch("cross_macos.linkage.inspect_macho")
    def test_direct_loads(self, inspect):
        with tempfile.TemporaryDirectory() as tmp:
            exe = Path(tmp) / "MacOS" / "Demo"
            exe.parent.mkdir()
            sl = SimpleNamespace(arch="arm64", rpaths=["@executable_path/../Frameworks"],
                                 dylibs=["/usr/lib/libSystem.B.dylib", "@rpath/Kit"])
            inspect.return_value.slices = [sl]
            with self.assertRaisesRegex(CrossMacOSError, "@rpath/Kit"):
                audit_linkage(exe)
            kit = Path(tmp) / "Frameworks" / "Kit"
            kit.parent.mkdir()
            kit.touch()
            audit_linkage(exe)
            sl.rpaths.append("/home/runner/build")
            with self.assertRaisesRegex(CrossMacOSError, "LC_RPATH"):
                audit_linkage(exe)
