from contextlib import redirect_stderr
from io import StringIO
from pathlib import Path
import tempfile
import unittest

from cross_macos.__main__ import main
from cross_macos.macho import CPU_TYPE_ARM64, CPU_TYPE_X86_64, MH_DYLIB
from test_cross_macos import _make_fat_macho, _make_synthetic_macho64


class VerifyCLI(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tool = Path(tmp.name) / "tool"

    def test_universal(self):
        self.tool.write_bytes(_make_fat_macho([
            (arch, _make_synthetic_macho64(arch)) for arch in (CPU_TYPE_ARM64, CPU_TYPE_X86_64)
        ]))
        self.assertEqual(main(["verify", str(self.tool), "--arches", "arm64,x86_64"]), 0)

    def test_dylib(self):
        path = self.tool.with_suffix(".dylib")
        path.write_bytes(_make_synthetic_macho64(filetype=MH_DYLIB))
        self.assertEqual(main(["verify", str(path), "--arches", "arm64"]), 0)

    def test_rejected_inputs(self):
        for data, args in [
            (b"invalid", []),
            (_make_synthetic_macho64(), ["--arches", "x86_64"]),
            (_make_synthetic_macho64(), ["--require-signed"]),
        ]:
            with self.subTest(args=args), redirect_stderr(StringIO()) as errors:
                self.tool.write_bytes(data)
                self.assertEqual(main(["verify", str(self.tool), *args]), 1)
                self.assertIn("Mach-O verification failed", errors.getvalue())
