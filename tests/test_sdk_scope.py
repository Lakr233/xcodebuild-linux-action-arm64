from pathlib import Path
import unittest

from cross_macos.__main__ import _sdk_cache_scope


class SDKCacheScope(unittest.TestCase):
    def test_isolated_sources(self):
        root = Path("cache")
        paths = {_sdk_cache_scope(root, url, version) for url, version in [
            ("", "latest"), ("", "15"), ("", "latest-universal"),
            ("https://example.org/sdk?token=secret", "15"), ("https://example.org/sdk2", "15"),
        ]}
        self.assertEqual(len(paths), 5)
        for path in paths:
            self.assertEqual(path.parent, root)
            self.assertNotIn("secret", path.name)

    def test_equivalent_requests(self):
        root = Path("cache")
        self.assertEqual(_sdk_cache_scope(root, "", "LATEST"), _sdk_cache_scope(root, "", "latest"))
        self.assertEqual(_sdk_cache_scope(root, "url", "15"), _sdk_cache_scope(root, "url", "16"))
