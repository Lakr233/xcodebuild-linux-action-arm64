from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from cross_macos import signing as cli


@patch.object(cli, "_resolve_rcodesign", return_value="rcodesign")
class NotaryZip(unittest.TestCase):
    @patch.object(cli, "set_output")
    @patch.object(cli.subprocess, "run")
    def test_submit(self, run, output, resolve):
        with tempfile.TemporaryDirectory() as d:
            archive, key = Path(d)/"tool.zip", Path(d)/"key.json"
            key.write_text("{}")
            with self.assertRaises(cli.CrossMacOSError):
                cli.submit_notary_zip(archive, key)
            run.assert_not_called()
            with zipfile.ZipFile(archive, "w") as z:
                z.writestr("tool", "fixture")
            uid = "12345678-1234-1234-1234-123456789012"
            result = run.return_value
            result.stderr = "created submission ID: " + uid
            result.stdout = ""
            result.returncode = 0
            self.assertEqual(cli.submit_notary_zip(archive, key), uid)
            output.assert_called_once_with("submission-id", uid)
            self.assertIn("--wait", run.call_args.args[0])
            self.assertNotIn("--staple", run.call_args.args[0])
            result.returncode = 1
            with self.assertRaisesRegex(cli.CrossMacOSError, uid):
                cli.submit_notary_zip(archive, key)
            result.returncode = 0
            result.stderr = ""
            with self.assertRaises(cli.CrossMacOSError):
                cli.submit_notary_zip(archive, key)
