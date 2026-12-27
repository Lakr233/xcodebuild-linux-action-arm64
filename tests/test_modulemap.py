from pathlib import Path
import tempfile
import unittest
import zipfile

from cross_macos.common import CrossMacOSError
from cross_macos.xcframework import create_xcframework, parse_slice_spec_string
from test_cross_macos import _make_synthetic_macho64


class SliceModuleMap(unittest.TestCase):
    def test_external_map(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            lib = root / "libDemo.dylib"
            lib.write_bytes(_make_synthetic_macho64())
            headers = root / "include"
            headers.mkdir()
            (headers / "demo.h").write_text("int demo(void);")
            source = root / "demo.map"
            source.write_text('module Demo { header "demo.h" }')
            spec = parse_slice_spec_string(f"{lib};headers={headers};modulemap={source};platform=macos")
            dest = root / "Demo.xcframework"
            _, archive, _ = create_xcframework([spec], dest)
            with zipfile.ZipFile(archive) as zf:
                key, = [name for name in zf.namelist() if name.endswith("/Headers/module.modulemap")]
                self.assertEqual(zf.read(key), source.read_bytes())
            (headers / "module.modulemap").write_text("existing")
            with self.assertRaises(CrossMacOSError):
                create_xcframework([spec], dest)
