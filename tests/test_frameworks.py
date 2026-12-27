from pathlib import Path
import tempfile
import unittest

from cross_macos.common import CrossMacOSError
from cross_macos.macho import MH_DYLIB
from cross_macos.package import _embed_frameworks
from cross_macos.signing import collect_bottom_up_targets
from test_cross_macos import _make_synthetic_macho64


class FrameworkTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.src = Path(tmp.name) / "libs"
        self.app = Path(tmp.name) / "Demo.app"
        self.src.mkdir()
        self.lib = self.src / "libDemo.dylib"
        self.lib.write_bytes(_make_synthetic_macho64(filetype=MH_DYLIB))

    def test_versioned_framework_and_dylib(self):
        fw = self.src / "Kit.framework"
        version = fw / "Versions" / "A"
        version.mkdir(parents=True)
        (version / "Kit").write_bytes(self.lib.read_bytes())
        (fw / "Versions" / "Current").symlink_to("A")
        (fw / "Kit").symlink_to("Versions/Current/Kit")
        _embed_frameworks(self.src, self.app, {"arm64"})
        dest = (self.app / "Contents" / "Frameworks").resolve()
        self.assertTrue((dest / fw.name / "Kit").is_symlink())
        self.assertEqual((dest / fw.name / "Kit").read_bytes(), self.lib.read_bytes())
        targets = collect_bottom_up_targets(self.app)
        self.assertIn(dest / fw.name, targets)
        self.assertIn(dest / self.lib.name, targets)

    def test_missing_slice(self):
        with self.assertRaisesRegex(CrossMacOSError, "x86_64"):
            _embed_frameworks(self.src, self.app, {"arm64", "x86_64"})

    def test_external_link(self):
        (self.src / "escape.dylib").symlink_to("..")
        with self.assertRaisesRegex(CrossMacOSError, "Unsafe"):
            _embed_frameworks(self.src, self.app, {"arm64"})

    def test_executable_instead_of_dylib(self):
        self.lib.write_bytes(_make_synthetic_macho64())
        with self.assertRaisesRegex(CrossMacOSError, "dynamic library"):
            _embed_frameworks(self.src, self.app, {"arm64"})
