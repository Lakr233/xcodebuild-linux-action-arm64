from pathlib import Path
import plistlib
import tempfile
import unittest

from cross_macos.common import CrossMacOSError
from cross_macos.verify import verify_bundle
from test_cross_macos import _make_synthetic_macho64, CPU_TYPE_X86_64


class NestedArches(unittest.TestCase):
    def test_strict_mode_is_opt_in(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = Path(tmp) / "Test.app"
            contents = app / "Contents"
            exe = contents / "MacOS" / "Test"
            exe.parent.mkdir(parents=True)
            exe.write_bytes(_make_synthetic_macho64())
            exe.chmod(0o755)
            (contents / "Info.plist").write_bytes(plistlib.dumps(dict(
                CFBundleExecutable="Test", CFBundleIdentifier="org.example.test",
                CFBundlePackageType="APPL", CFBundleVersion="1", CFBundleShortVersionString="1.0")))
            helper = contents / "Helpers" / "Tool"
            helper.parent.mkdir()
            helper.write_bytes(_make_synthetic_macho64(CPU_TYPE_X86_64))
            verify_bundle(app, expected_arches={"arm64"})
            with self.assertRaisesRegex(CrossMacOSError, "Helpers/Tool"):
                verify_bundle(app, expected_arches={"arm64"}, check_nested_arches=True)
            helper.write_bytes(exe.read_bytes())
            verify_bundle(app, expected_arches={"arm64"}, check_nested_arches=True)
