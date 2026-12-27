"""Prepare release tools for builds that already produce Mach-O files."""
import os
from pathlib import Path
import tempfile

from .common import CrossMacOSError, add_path, set_output
from .tools import _find_llvm_tool, ensure_rcodesign


def prepare(temp: Path, signing: str) -> None:
    if signing not in ("true", "false"):
        raise CrossMacOSError("install-rcodesign must be true or false")
    lipo = _find_llvm_tool(("llvm-lipo", "lipo"))
    if not lipo:
        raise CrossMacOSError("Install LLVM (e.g. llvm-18 on Ubuntu 24.04) to provide llvm-lipo")
    root = Path(tempfile.mkdtemp(prefix="macos-release-", dir=temp))
    tools = root / "bin"
    tools.mkdir()
    (tools / "lipo").symlink_to(lipo.resolve())
    if signing == "true":
        signer = ensure_rcodesign(root)
        target = tools / "rcodesign"
        if signer != target:
            target.symlink_to(signer.resolve())
        set_output("rcodesign-path", str(target))
    set_output("lipo-path", str(tools / "lipo"))
    add_path(tools)


if __name__ == "__main__":
    prepare(Path(os.environ["RUNNER_TEMP"]), os.environ["SIGNING_TOOLS"])
