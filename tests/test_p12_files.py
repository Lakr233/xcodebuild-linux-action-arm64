from contextlib import ExitStack
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from cross_macos.common import CrossMacOSError
from cross_macos.signing import SigningConfig, _certificate_path


class CertificateFiles(unittest.TestCase):
    @patch("cross_macos.signing._stage_p12")
    def test_caller_managed(self, stage):
        with tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
            path = Path(tmp) / "certificate.p12"
            config = SigningConfig(p12_file=str(path))
            with self.assertRaises(CrossMacOSError):
                _certificate_path(config, stack)
            path.write_bytes(b"fixture")
            self.assertEqual(_certificate_path(config, stack), path.resolve())
            config.p12_base64 = "fixture"
            with self.assertRaises(CrossMacOSError):
                _certificate_path(config, stack)
            stage.assert_not_called()
            config.p12_file = ""
            _certificate_path(config, stack)
            stage.assert_called_once_with("fixture", stack)
