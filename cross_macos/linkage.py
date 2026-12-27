"""Static checks for relocatable Darwin executables."""

from pathlib import Path

from .common import CrossMacOSError, log
from .macho import inspect_macho


def audit_linkage(binary: Path) -> None:
    """Inspect direct dependencies in each slice without using the host filesystem for system libraries."""
    errors = []
    try:
        info = inspect_macho(binary)
    except (ValueError, OSError) as exc:
        raise CrossMacOSError(f"Cannot inspect {binary}: {exc}") from exc

    def expand(path):
        for prefix in ("@loader_path/", "@executable_path/"):
            if path.startswith(prefix):
                return binary.parent / path[len(prefix):]
        return None

    for sl in info.slices:
        roots = []
        for path in sl.rpaths:
            root = expand(path + "/")
            if root is None:
                errors.append(f"{sl.arch}: non-relative LC_RPATH {path}")
            else:
                roots.append(root)
        for name in sl.dylibs:
            if name.startswith(("/System/Library/", "/usr/lib/")):
                continue
            if name.startswith("@rpath/"):
                candidates = [root / name[len("@rpath/"):] for root in roots]
            else:
                candidates = [expand(name)]
            if not any(p and p.is_file() for p in candidates):
                errors.append(f"{sl.arch}: unresolved or non-relocatable dependency {name}")
    if errors:
        raise CrossMacOSError("\n".join(errors))
    log(f"Checked direct dependencies of {binary.name}")
