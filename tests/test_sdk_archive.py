import hashlib
import io
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from cross_macos.apple_clt import fetch_or_locate_sdk
from cross_macos.common import CrossMacOSError


class SDKArchiveTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cache = Path(tmp.name)
        self.url = "https://example.invalid/sdk.zip"
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as archive:
            for name in ("usr/include/stdio.h", "usr/lib/libSystem.tbd"):
                path = self.cache / "MacOSX.sdk" / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("old")
                archive.writestr("MacOSX.sdk/" + name, "new")
        self.data = buf.getvalue()

    @patch("cross_macos.apple_clt._http_open")
    def test_pin_ignores_warm_cache(self, download):
        download.return_value = io.BytesIO(self.data)
        sdk = fetch_or_locate_sdk(
            cache_dir=self.cache, sdk_archive_url=self.url,
            sdk_archive_sha256=hashlib.sha256(self.data).hexdigest().upper(),
        )
        self.assertEqual(sdk.staging_dir.parent, self.cache)
        self.assertIn(sdk.staging_dir, sdk.sdk_path.parents)
        self.assertEqual((sdk.sdk_path / "usr/include/stdio.h").read_text(), "new")

    @patch("cross_macos.apple_clt._http_open")
    def test_mismatch_before_extraction(self, download):
        download.return_value = io.BytesIO(b"not a zip")
        with self.assertRaisesRegex(CrossMacOSError, "SHA-256 mismatch"):
            fetch_or_locate_sdk(cache_dir=self.cache, sdk_archive_url=self.url, sdk_archive_sha256="0" * 64)
        self.assertEqual(list(self.cache.iterdir()), [self.cache / "MacOSX.sdk"])

    @patch("cross_macos.apple_clt._http_open")
    def test_invalid_inputs_fail_before_download(self, download):
        for url, digest, local in [(self.url, "g" * 64, ""), (self.url, "a", ""),
                                   ("", "a" * 64, ""), (self.url, "a" * 64, str(self.cache))]:
            with self.subTest(url=url, digest=digest, local=local), self.assertRaises(CrossMacOSError):
                fetch_or_locate_sdk(cache_dir=self.cache, sdk_archive_url=url,
                                    sdk_archive_sha256=digest, local_sdk_path=local)
        download.assert_not_called()

    @patch("cross_macos.apple_clt._http_open")
    def test_unpinned_preserves_cache_hit(self, download):
        sdk = fetch_or_locate_sdk(cache_dir=self.cache, sdk_archive_url=self.url)
        self.assertTrue(sdk.from_cache)
        download.assert_not_called()
