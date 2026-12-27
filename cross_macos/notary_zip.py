"""Submit an existing signed CLI ZIP and wait without stapling."""
import argparse
from pathlib import Path
import re
import subprocess
from uuid import UUID
import zipfile

from .common import CrossMacOSError, set_output


def submit(archive: Path, key: Path) -> str:
    if archive.suffix.lower() != ".zip" or not zipfile.is_zipfile(archive):
        raise CrossMacOSError("Expected a ZIP archive")
    if not key.is_file():
        raise CrossMacOSError("Expected a unified App Store Connect key file")
    result = subprocess.run(
        ["rcodesign", "notary-submit", "--api-key-path", str(key.resolve()),
         "--wait", str(archive.resolve())],
        capture_output=True, text=True,
    )
    match = re.search(r"created submission ID: ([0-9a-fA-F-]{36})\b",
                      result.stderr + "\n" + result.stdout)
    if not match:
        raise CrossMacOSError("No submission ID reported. Check Apple submission history before retrying.")
    submission = str(UUID(match[1]))
    set_output("submission-id", submission)
    if result.returncode:
        raise CrossMacOSError(f"Notarization failed or timed out for {submission}")
    return submission


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("--api-key-path", required=True, type=Path)
    args = parser.parse_args()
    print(submit(args.archive, args.api_key_path))


if __name__ == "__main__":
    main()
