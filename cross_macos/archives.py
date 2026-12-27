"""Portable macOS bundle archives with Unix modes and relative symlinks."""

import os
from pathlib import Path
import tarfile
import zipfile


def write_bundle_zip(bundle: Path, target: Path) -> None:
    with zipfile.ZipFile(target, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        for root, dirs, files in os.walk(bundle):
            for name in sorted(dirs + files):
                path = Path(root) / name
                arc = path.relative_to(bundle.parent).as_posix()
                if path.is_symlink():
                    entry = zipfile.ZipInfo(arc)
                    entry.create_system = 3
                    entry.external_attr = 0o120777 << 16
                    zf.writestr(entry, os.fsencode(os.readlink(path)))
                else:
                    zf.write(path, arc)


def write_bundle_archive(bundle: Path, target: Path) -> None:
    if target.suffix == ".zip":
        write_bundle_zip(bundle, target)
    else:
        with tarfile.open(target, "w:gz", dereference=False) as archive:
            archive.add(bundle, arcname=bundle.name)
