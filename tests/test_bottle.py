import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from cross_macos.bottle import stage
from cross_macos.common import sha256_file
from test_cross_macos import _make_synthetic_macho64


class BottleTests(unittest.TestCase):
    @patch("cross_macos.bottle.subprocess.run")
    def test_staging(self, download):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            binary = root / "test.dylib"
            binary.write_bytes(_make_synthetic_macho64())
            archive = root / "test.tar.gz"
            with tarfile.open(archive, "w:gz") as tf:
                tf.add(binary, "demo/1/lib/test.dylib")
            def fetch(cmd, **kwargs):
                Path(cmd[cmd.index("-o")+1]).write_bytes(archive.read_bytes())
            download.side_effect = fetch
            dest = root / "output"
            url = "https://example.org/test.tar.gz"
            digest = sha256_file(archive)
            for sha, arch in (("0"*64, "arm64"), (digest, "x86_64")):
                with self.assertRaises(ValueError):
                    stage(url, sha, arch, dest)
                self.assertFalse(dest.exists())
            stage(url, digest, "arm64", dest)
            self.assertTrue((dest / "demo/1/lib/test.dylib").is_file())
