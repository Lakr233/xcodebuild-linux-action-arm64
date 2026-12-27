"""Sign a copy of an existing Darwin executable with Developer ID."""
import argparse
import os
from pathlib import Path
import shutil
import tempfile

from .common import CrossMacOSError
from .macho import inspect_macho, MH_EXECUTE
from .signing import SigningConfig, _resolve_rcodesign, _certificate_path, _sign_single
from .verify import verify_macho_binary


def sign_copy(source: Path, output: Path, cfg: SigningConfig) -> None:
    cert = _certificate_path(cfg)
    with tempfile.TemporaryDirectory(dir=output.parent) as directory:
        staged = Path(directory) / output.name
        shutil.copy2(source, staged)
        slices = inspect_macho(staged).slices
        if not slices or any(s.filetype != MH_EXECUTE for s in slices):
            raise CrossMacOSError("Expected a Mach-O executable")
        password = None
        if cfg.p12_password:
            password = Path(directory) / ".password"
            with password.open("x") as stream:
                os.fchmod(stream.fileno(), 0o600)
                stream.write(cfg.p12_password)
        _sign_single(
            staged, rcodesign=_resolve_rcodesign(cfg.rcodesign_bin),
            p12_path=cert, p12_password_file=password, hardened_runtime=True,
            entitlements_path=cfg.entitlements_path, timestamp=True, is_outer=True,
        )
        errors = verify_macho_binary(staged, require_signed=True)
        if errors:
            raise CrossMacOSError("\n".join(errors))
        os.link(staged, output)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--p12-file", required=True)
    parser.add_argument("--entitlements", default="")
    args = parser.parse_args()
    sign_copy(args.source, args.output, SigningConfig(
        identity="developer-id", p12_file=args.p12_file,
        p12_password=os.environ.pop("P12_PASSWORD", ""),
        entitlements_path=args.entitlements,
    ))


if __name__ == "__main__":
    main()
