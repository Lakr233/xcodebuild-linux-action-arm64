import hashlib
import importlib.util
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import zipfile

spec = importlib.util.spec_from_file_location("swiftpm", "scripts/prepare-swiftpm-offline.py")
swiftpm = importlib.util.module_from_spec(spec)
spec.loader.exec_module(swiftpm)


class SwiftPMArtifacts(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.archive = self.root / "source.zip"
        with zipfile.ZipFile(self.archive, "w") as zf:
            zf.writestr("Demo.xcframework/Info.plist", "demo")
        self.digest = hashlib.sha256(self.archive.read_bytes()).hexdigest()
        self.cache = self.root / "cache"
        self.cached = self.cache / (self.digest + ".zip")

    def fetch(self, digest):
        return swiftpm.fetch_binary_target(
            "demo", "example", "Demo", "Kit", self.archive.as_uri(), digest,
            self.root / "artifacts", "/work/artifacts", self.cache,
        )

    def test_cold_and_warm(self):
        self.fetch(self.digest.upper())
        self.archive.unlink()
        self.assertEqual(self.fetch(self.digest)["source"]["checksum"], self.digest)

    def test_corrupt_cache(self):
        self.cache.mkdir()
        self.cached.write_bytes(b"invalid")
        self.fetch(self.digest)
        self.assertEqual(self.cached.read_bytes(), self.archive.read_bytes())

    def test_mismatch_leaves_previous_target_intact(self):
        self.fetch(self.digest)
        with self.assertRaisesRegex(RuntimeError, "SHA-256 mismatch"):
            self.fetch("0" * 64)
        self.assertEqual(list(self.cache.iterdir()), [self.cached])
        self.assertTrue((self.root / "artifacts/demo/Kit/Demo.xcframework/Info.plist").exists())

    def test_invalid_digest_before_io(self):
        with patch.object(swiftpm, "run") as run, self.assertRaises(ValueError):
            self.fetch("invalid")
        run.assert_not_called()
