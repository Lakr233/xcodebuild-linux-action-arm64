import hashlib
from pathlib import Path
import stat
import tarfile
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from cross_macos.common import CrossMacOSError
from cross_macos.package import PackageRequest, run_package
from test_cross_macos import _make_synthetic_macho64


class BundleArchives(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        app = root / "Demo.app"
        contents = app / "Contents"
        contents.mkdir(parents=True)
        (contents / "Current").symlink_to("A")
        (contents / "A").mkdir()
        self.req = PackageRequest("Demo", "org.example.demo", app_bundle=str(app),
                                  out_dir=str(root / "out"), verify=False, build_dmg=False)

    @staticmethod
    def sign(bundle, config):
        binary = bundle / "Contents" / "A" / "Demo"
        binary.write_bytes(_make_synthetic_macho64(signed=True))
        binary.chmod(0o755)

    def archive(self, fmt):
        self.req.archive_format = fmt
        with patch("cross_macos.package.sign_bundle", self.sign):
            outputs = run_package(self.req)
        path = Path(outputs["archive-paths"])
        self.assertEqual(outputs["archive-checksums"], hashlib.sha256(path.read_bytes()).hexdigest())
        return path

    def test_tar(self):
        with tarfile.open(self.archive("tar.gz")) as tf:
            self.assertEqual(tf.getmember("Demo.app/Contents/Current").linkname, "A")
            binary = tf.getmember("Demo.app/Contents/A/Demo")
            self.assertEqual(binary.mode, 0o755)
            self.assertEqual(tf.extractfile(binary).read(), _make_synthetic_macho64(signed=True))

    def test_zip(self):
        with zipfile.ZipFile(self.archive("zip")) as zf:
            link = zf.getinfo("Demo.app/Contents/Current")
            self.assertTrue(stat.S_ISLNK(link.external_attr >> 16))
            self.assertEqual(zf.read(link), b"A")
            binary = zf.getinfo("Demo.app/Contents/A/Demo")
            self.assertEqual(stat.S_IMODE(binary.external_attr >> 16), 0o755)
            self.assertEqual(zf.read(binary), _make_synthetic_macho64(signed=True))

    def test_bad_format(self):
        with self.assertRaisesRegex(CrossMacOSError, "archive-format"):
            self.archive("rar")
