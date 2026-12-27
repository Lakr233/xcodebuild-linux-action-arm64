import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


class ToolchainPins(unittest.TestCase):
    def stage(self, success, extracted, **inputs):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            scratch = root / "tmp"
            scratch.mkdir()
            stubs = {
                "gh": 'printf %s "$7"',
                "curl": "printf primary",
                "zstd": "cat",
                "tar": 'cat >> "$TMPDIR/../extracted"',
            }
            if not shutil.which("sha256sum", path=os.defpath):
                stubs["sha256sum"] = 'exec shasum -a 256 "$@"'
            for tool, command in stubs.items():
                stub = root / tool
                stub.write_text("#!/bin/sh\n" + command + "\n")
                stub.chmod(0o755)
            env = dict(PATH=tmp + ":" + os.defpath, TMPDIR=str(scratch),
                       TOOLCHAIN_ASSET="primary", TOOLCHAIN_URL="https://example.invalid")
            env.update(inputs)
            true_bin = shutil.which("true") or "/usr/bin/true"
            result = subprocess.run(
                ["bash", "scripts/fetch-toolchain.sh", tmp, true_bin],
                env=env, capture_output=True, text=True,
            )
            self.assertEqual(result.returncode == 0, success, result.stderr)
            output = root / "extracted"
            self.assertEqual(output.read_text() if output.exists() else "", extracted)
            self.assertEqual(list(scratch.iterdir()), [])

    def test_release(self):
        pins = dict(TOOLCHAIN_SHA256=hashlib.sha256(b"primary").hexdigest().upper(),
                    TOOLCHAIN_EXTRAS_ASSET="extras",
                    TOOLCHAIN_EXTRAS_SHA256=hashlib.sha256(b"extras").hexdigest())
        self.stage(True, "primaryextras", **pins)
        pins["TOOLCHAIN_EXTRAS_SHA256"] = "0" * 64
        self.stage(False, "primary", **pins)

    def test_url(self):
        self.stage(True, "primary", TOOLCHAIN_MODE="url")
        for digest in ("bad", "0" * 64):
            self.stage(False, "", TOOLCHAIN_MODE="url", TOOLCHAIN_SHA256=digest)

    def test_unused_pins(self):
        self.stage(False, "", TOOLCHAIN_MODE="xcfetch", TOOLCHAIN_SHA256="0" * 64)
        self.stage(False, "", TOOLCHAIN_EXTRAS_ASSET="", TOOLCHAIN_EXTRAS_SHA256="0" * 64)

    def test_private_cache(self):
        with tempfile.TemporaryDirectory() as cache:
            digest = hashlib.sha256(b"primary").hexdigest()
            target = Path(cache) / (digest + ".tar.zst")
            for stale in (None, b"primary", b"corrupt"):
                if stale:
                    target.write_bytes(stale)
                self.stage(True, "primary", TOOLCHAIN_MODE="url", TOOLCHAIN_SHA256=digest,
                           TOOLCHAIN_CACHE_DIR=cache)
                self.assertEqual(target.read_bytes(), b"primary")
