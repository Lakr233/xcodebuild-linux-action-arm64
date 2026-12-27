import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from cross_macos import tools


class ReleaseTools(unittest.TestCase):
    @patch.object(tools, "ensure_rcodesign")
    @patch.object(tools, "_find_llvm_tool")
    def test_tools(self, find, signer):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, clear=True):
            root = Path(tmp)
            os.environ.update(GITHUB_PATH=str(root / "paths"), GITHUB_OUTPUT=str(root / "out"))
            find.return_value = root / "llvm-lipo-18"
            find.return_value.touch()
            tools.prepare_release_tools(root, "lipo")
            signer.assert_not_called()
            self.assertNotIn("rcodesign", (root / "out").read_text())
            signer.return_value = root / "existing"
            signer.return_value.touch()
            tools.prepare_release_tools(root, "release")
            first, second = (root / "paths").read_text().splitlines()
            self.assertNotEqual(first, second)
            self.assertEqual((Path(first) / "lipo").resolve(), find.return_value)
            self.assertEqual((Path(second) / "rcodesign").resolve(), signer.return_value)
            find.return_value = None
            with self.assertRaises(tools.CrossMacOSError):
                tools.prepare_release_tools(root, "lipo")
            with self.assertRaises(tools.CrossMacOSError):
                tools.prepare_release_tools(root, "yes")
