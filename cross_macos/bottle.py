"""Stage one pinned Darwin bottle. No formula evaluation or dependency resolution."""

import argparse
from pathlib import Path
import re
import subprocess
import tarfile
import tempfile
from urllib.parse import urlsplit

from .common import sha256_file
from .macho import inspect_archive_arches, inspect_macho, is_macho_file


def stage(url: str, sha256: str, arch: str, dest: Path):
    parsed = urlsplit(url)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username is not None:
        raise ValueError("Expected an HTTPS bottle URL without credentials")
    if not re.fullmatch("[a-fA-F0-9]{64}", sha256) or arch not in ("arm64", "x86_64"):
        raise ValueError("Invalid SHA-256 or Darwin architecture")
    if dest.exists() or dest.is_symlink():
        raise ValueError("Use a new destination for each bottle and architecture")
    with tempfile.TemporaryDirectory(dir=dest.parent) as work:
        archive = Path(work) / "bottle.tar.gz"
        subprocess.run(["curl", "-q", "-fsSL", "--proto", "=https", "-o", str(archive), "--", url], check=True)
        if sha256_file(archive) != sha256.lower():
            raise ValueError("Bottle SHA-256 mismatch")
        root = Path(work) / "stage"
        root.mkdir()
        with tarfile.open(archive, "r:gz") as tf:
            tf.extractall(root, filter="data")
        found = False
        for path in root.rglob("*"):
            if path.is_symlink() or not path.is_file():
                continue
            if path.suffix == ".a":
                arches = inspect_archive_arches(path)
            elif is_macho_file(path):
                arches = inspect_macho(path).arches
            elif path.suffix == ".dylib":
                raise ValueError(f"Invalid library: {path.name}")
            else:
                continue
            if arch not in arches:
                raise ValueError(f"Missing {arch} in {path.name}")
            found = True
        if not found:
            raise ValueError("No Mach-O files or static libraries to validate")
        root.rename(dest)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("url")
    parser.add_argument("sha256")
    parser.add_argument("arch", choices=["arm64", "x86_64"])
    parser.add_argument("dest", type=Path)
    stage(**vars(parser.parse_args()))
