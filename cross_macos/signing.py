"""Bottom-up macOS bundle signing and Apple Notary API submission via rcodesign."""

from __future__ import annotations

import base64
import json
import os
import re
import shutil
import stat
import tempfile
import zipfile
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

from .common import (
    CrossMacOSError,
    atomic_write_bytes,
    atomic_write_text,
    ensure_executable,
    log,
    mask_secret,
    register_cleanup_path,
    run_cmd,
)
from .macho import inspect_macho, is_macho_file
from .verify import verify_macho_binary

NESTED_BUNDLE_SUFFIXES = (
    ".framework",
    ".xpc",
    ".appex",
    ".app",
    ".bundle",
    ".plugin",
    ".vst3",
    ".clap",
    ".component",
    ".kext",
    ".qlgenerator",
)


@dataclass
class SigningConfig:
    identity: str = "adhoc"
    p12_base64: str = ""
    p12_file: str = ""
    p12_password: str = ""
    entitlements_path: str = ""
    hardened_runtime: bool = False
    timestamp: bool = True
    rcodesign_bin: str = "rcodesign"


@dataclass
class NotaryConfig:
    key_id: str = ""
    issuer_id: str = ""
    private_key: str = ""
    api_key_path: str = ""
    rcodesign_bin: str = "rcodesign"


_SUBMISSION_ID_RE = re.compile(
    r"(?:created\s+)?submission[\s_-]*id\s*[:=]\s*([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})\b",
    re.IGNORECASE,
)


def _resolve_rcodesign(configured: str) -> str:
    if configured and Path(configured).is_file():
        return configured
    found = shutil.which(configured or "rcodesign")
    if not found:
        raise CrossMacOSError("rcodesign binary not found on PATH")
    return found


def fix_bundle_permissions(bundle_path: Path) -> int:
    """Recursively restore 0755 on Mach-O binaries and #! scripts inside a bundle."""
    fixed = 0
    for root, _dirs, files in os.walk(bundle_path):
        for fname in files:
            p = Path(root) / fname
            if p.is_symlink():
                continue
            needs_exec = False
            if is_macho_file(p):
                needs_exec = True
            else:
                try:
                    with p.open("rb") as fh:
                        if fh.read(2) == b"#!":
                            needs_exec = True
                except OSError:
                    continue
            if needs_exec:
                mode = stat.S_IMODE(p.stat().st_mode)
                if (mode & 0o111) != 0o111:
                    ensure_executable(p)
                    fixed += 1
    return fixed


def _is_nested_bundle(path: Path) -> bool:
    return path.is_dir() and not path.is_symlink() and path.name.lower().endswith(NESTED_BUNDLE_SUFFIXES)


def collect_bottom_up_targets(bundle_path: Path) -> list[Path]:
    """Return signing targets in strict bottom-up order (inner binaries/bundles before outer)."""
    root_resolved = bundle_path.resolve()
    main_exec_dir = root_resolved / "Contents" / "MacOS"
    nested_bundles: list[Path] = []
    inner_binaries: list[Path] = []

    for cur_root, dirs, files in os.walk(root_resolved):
        cur_path = Path(cur_root)
        for d in dirs:
            dp = cur_path / d
            if _is_nested_bundle(dp):
                nested_bundles.append(dp)
        for f in files:
            fp = cur_path / f
            if fp.is_symlink():
                continue
            if not is_macho_file(fp):
                continue
            # Main executable in outer Contents/MacOS is signed with the outer bundle itself
            if fp.parent == main_exec_dir:
                continue
            inner_binaries.append(fp)

    # Sort deepest paths first so inner components are always sealed before parents
    inner_binaries.sort(key=lambda p: (len(p.parts), str(p)), reverse=True)
    nested_bundles.sort(key=lambda p: (len(p.parts), str(p)), reverse=True)

    # Filter out binaries that are the primary executable of a nested bundle (signed with that bundle)
    nested_set = set(nested_bundles)
    standalone_binaries: list[Path] = []
    for b in inner_binaries:
        # Keep standalone dylibs/so/helpers; nested bundle main executables get signed when signing their bundle
        parent_bundle = next((nb for nb in nested_bundles if nb in b.parents), None)
        if parent_bundle is not None and b.parent == parent_bundle / "Contents" / "MacOS":
            continue
        if parent_bundle is not None and parent_bundle.suffix.lower() == ".framework" and b.name == parent_bundle.stem:
            continue
        standalone_binaries.append(b)

    ordered: list[Path] = []
    seen: set[Path] = set()
    for item in [*standalone_binaries, *nested_bundles, root_resolved]:
        if item not in seen:
            seen.add(item)
            ordered.append(item)
    return ordered


def _certificate_path(cfg: SigningConfig, stack: ExitStack) -> Path:
    if cfg.p12_file:
        if cfg.p12_base64:
            raise CrossMacOSError("Specify only one of p12-file and p12-base64")
        path = Path(cfg.p12_file).expanduser().resolve()
        if not path.is_file():
            raise CrossMacOSError("p12-file must point to a certificate file")
        return path
    if not cfg.p12_base64:
        raise CrossMacOSError("Developer ID signing requires p12-file or p12-base64")
    return _stage_p12(cfg.p12_base64, stack)


def _stage_p12(p12_base64: str, stack: ExitStack) -> Path:
    mask_secret(p12_base64)
    try:
        raw = base64.b64decode(p12_base64.strip(), validate=False)
    except Exception as exc:
        raise CrossMacOSError(f"Failed to base64-decode p12 certificate: {exc}") from exc
    if not raw:
        raise CrossMacOSError("Decoded p12 certificate is empty")
    sec_dir = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="macos-cross-sec-")))
    os.chmod(sec_dir, 0o700)
    register_cleanup_path(sec_dir)
    p12_path = sec_dir / "signing.p12"
    atomic_write_bytes(p12_path, raw, mode=0o600)
    return p12_path


def _notary_key_path(cfg: NotaryConfig, stack: ExitStack) -> Path:
    has_inline = bool(cfg.key_id or cfg.issuer_id or cfg.private_key)
    if cfg.api_key_path:
        if has_inline:
            raise CrossMacOSError(
                "Specify either app-store-connect-api-key-file or inline App Store Connect key inputs, not both"
            )
        path = Path(cfg.api_key_path).expanduser().resolve()
        if not path.is_file():
            raise CrossMacOSError(f"App Store Connect API key file not found: {path}")
        return path
    if not (cfg.key_id and cfg.issuer_id and cfg.private_key):
        raise CrossMacOSError(
            "Notarization requires app-store-connect-api-key-file or all of "
            "app-store-connect-key-id, app-store-connect-issuer-id, and app-store-connect-private-key"
        )
    return _stage_notary_key(cfg, stack)


def _stage_notary_key(cfg: NotaryConfig, stack: ExitStack) -> Path:
    mask_secret(cfg.private_key)
    key_text = cfg.private_key.strip()
    if "BEGIN PRIVATE KEY" not in key_text:
        try:
            decoded = base64.b64decode(key_text).decode("utf-8")
            if "BEGIN PRIVATE KEY" in decoded:
                key_text = decoded
        except Exception:
            pass
    sec_dir = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="macos-cross-notary-")))
    os.chmod(sec_dir, 0o700)
    register_cleanup_path(sec_dir)
    api_json = sec_dir / "asc-api-key.json"
    payload = {
        "issuer_id": cfg.issuer_id.strip(),
        "key_id": cfg.key_id.strip(),
        "private_key": key_text,
    }
    atomic_write_text(api_json, json.dumps(payload), mode=0o600)
    return api_json


def _stage_p12_password(p12_password: str, stack: ExitStack) -> Path:
    mask_secret(p12_password)
    sec_dir = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="macos-cross-sec-")))
    os.chmod(sec_dir, 0o700)
    register_cleanup_path(sec_dir)
    pw_path = sec_dir / "p12.pass"
    atomic_write_text(pw_path, p12_password, mode=0o600)
    return pw_path


@contextmanager
def _signing_files(cfg: SigningConfig, is_adhoc: bool) -> Iterator[tuple[Path | None, Path | None]]:
    if is_adhoc:
        yield None, None
        return
    # Register each private directory before writing, including on partial staging failures.
    with ExitStack() as stack:
        certificate = _certificate_path(cfg, stack)
        password = _stage_p12_password(cfg.p12_password, stack) if cfg.p12_password else None
        yield certificate, password


def _sign_single(
    target: Path,
    *,
    rcodesign: str,
    p12_path: Path | None,
    p12_password_file: Path | None,
    hardened_runtime: bool,
    entitlements_path: str,
    timestamp: bool,
    is_outer: bool,
) -> None:
    cmd = [rcodesign, "sign"]
    if p12_path is not None:
        cmd.extend(["--p12-file", str(p12_path)])
        if p12_password_file is not None:
            cmd.extend(["--p12-password-file", str(p12_password_file)])
        if timestamp:
            cmd.extend(["--timestamp-url", "http://timestamp.apple.com/ts01"])
    if hardened_runtime:
        cmd.extend(["--code-signature-flags", "runtime"])
    if is_outer and entitlements_path:
        cmd.extend(["--entitlements-xml-path", entitlements_path])
    cmd.append(str(target))
    run_cmd(cmd)


def sign_bundle(bundle_path: Path, cfg: SigningConfig) -> None:
    """Fix executable permissions and sign a macOS bundle bottom-up via rcodesign."""
    identity = (cfg.identity or "adhoc").strip()
    if identity.lower() in ("none", "skip", "unsigned"):
        log(f"Skipping code signing for {bundle_path.name} (codesign-identity={identity})")
        return

    rcodesign = _resolve_rcodesign(cfg.rcodesign_bin)
    fixed = fix_bundle_permissions(bundle_path)
    if fixed:
        log(f"Restored 0755 executable permissions on {fixed} file(s) inside {bundle_path.name}")

    is_adhoc = identity.lower() in ("adhoc", "-")
    with _signing_files(cfg, is_adhoc) as (p12_path, p12_pw_file):
        targets = collect_bottom_up_targets(bundle_path)
        log(f"Signing {bundle_path.name} bottom-up ({len(targets)} target(s), mode={'adhoc' if is_adhoc else 'developer-id'})")
        outer = bundle_path.resolve()
        for target in targets:
            _sign_single(
                target,
                rcodesign=rcodesign,
                p12_path=p12_path,
                p12_password_file=p12_pw_file,
                hardened_runtime=cfg.hardened_runtime or (not is_adhoc),
                entitlements_path=cfg.entitlements_path,
                timestamp=cfg.timestamp and (not is_adhoc),
                is_outer=(target == outer),
            )


def sign_macho_binary(
    binary_path: Path,
    cfg: SigningConfig,
    *,
    output_path: Path | None = None,
    overwrite: bool = False,
    verify: bool = True,
) -> Path:
    """Sign a standalone Mach-O executable or dylib with ad-hoc or Developer ID credentials.

    When ``output_path`` is provided, stages a copy in a private temp directory alongside the
    destination, signs and verifies it, and moves it into place without modifying ``binary_path``.
    """
    src = Path(binary_path).expanduser().resolve()
    if not src.is_file():
        raise CrossMacOSError(f"Mach-O binary not found: {src}")
    try:
        info = inspect_macho(src)
    except (OSError, ValueError) as exc:
        raise CrossMacOSError(f"Expected a valid Mach-O binary: {src} ({exc})") from exc
    if not info.slices:
        raise CrossMacOSError(f"Expected a valid Mach-O binary: {src}")

    identity = (cfg.identity or "adhoc").strip()
    skip_signing = identity.lower() in ("none", "skip", "unsigned")
    is_adhoc = identity.lower() in ("adhoc", "-")

    def _run_sign(target: Path) -> None:
        if skip_signing:
            log(f"Skipping code signing for {target.name} (codesign-identity={identity})")
            return
        ensure_executable(target)
        rcodesign = _resolve_rcodesign(cfg.rcodesign_bin)
        with _signing_files(cfg, is_adhoc) as (p12_path, p12_pw_file):
            log(f"Signing standalone Mach-O {target.name} (mode={'adhoc' if is_adhoc else 'developer-id'})")
            _sign_single(
                target,
                rcodesign=rcodesign,
                p12_path=p12_path,
                p12_password_file=p12_pw_file,
                hardened_runtime=cfg.hardened_runtime or (not is_adhoc),
                entitlements_path=cfg.entitlements_path,
                timestamp=cfg.timestamp and (not is_adhoc),
                is_outer=True,
            )
        if verify:
            errors = verify_macho_binary(target, require_signed=True)
            if errors:
                raise CrossMacOSError("Signed Mach-O verification failed:\n  - " + "\n  - ".join(errors))

    if output_path is None:
        _run_sign(src)
        return src

    dest = Path(output_path).expanduser().resolve()
    if dest == src and not overwrite:
        raise CrossMacOSError("Refusing to overwrite source binary without overwrite=True")
    if (dest.exists() or dest.is_symlink()) and not overwrite:
        raise CrossMacOSError(f"Output path already exists: {dest}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".macos-sign-", dir=str(dest.parent)) as tmp:
        staged = Path(tmp) / dest.name
        shutil.copy2(src, staged)
        _run_sign(staged)
        if overwrite:
            os.replace(staged, dest)
        else:
            try:
                os.link(staged, dest)
            except OSError:
                if dest.exists() or dest.is_symlink():
                    raise CrossMacOSError(f"Output path already exists: {dest}")
                shutil.move(str(staged), str(dest))
    return dest


def sign_artifact(artifact_path: Path, cfg: SigningConfig) -> None:
    """Sign a standalone artifact (.pkg, .dmg, .xcframework, or single Mach-O)."""
    identity = (cfg.identity or "adhoc").strip()
    if identity.lower() in ("none", "skip", "unsigned"):
        return
    is_adhoc = identity.lower() in ("adhoc", "-")
    if is_adhoc and artifact_path.suffix.lower() in (".pkg", ".dmg", ".xcframework"):
        # Flat .pkg, .dmg, and .xcframework signatures require a Developer ID certificate
        log(f"Skipping ad-hoc signature on {artifact_path.name} (requires Developer ID certificate)")
        return
    rcodesign = _resolve_rcodesign(cfg.rcodesign_bin)
    with _signing_files(cfg, is_adhoc) as (p12_path, p12_pw_file):
        _sign_single(
            artifact_path,
            rcodesign=rcodesign,
            p12_path=p12_path,
            p12_password_file=p12_pw_file,
            hardened_runtime=False,
            entitlements_path="",
            timestamp=cfg.timestamp and (not is_adhoc),
            is_outer=True,
        )


def notarize_artifact(
    artifact_path: Path,
    cfg: NotaryConfig,
    *,
    staple: bool | None = None,
    timeout: int = 1800,
) -> str | None:
    """Submit an artifact (.dmg, .pkg, or .zip) to Apple Notary API and wait for completion.

    Defaults to ``staple=False`` for ``.zip`` archives (Apple does not support stapling ZIPs)
    and ``staple=True`` for ``.dmg`` / ``.pkg`` / ``.app`` artifacts. Returns the Apple
    submission UUID when reported by ``rcodesign``, or ``None``.
    """
    target = Path(artifact_path).expanduser().resolve()
    if not target.exists():
        raise CrossMacOSError(f"Artifact not found for notarization: {target}")
    is_zip = target.suffix.lower() == ".zip"
    if is_zip and (not target.is_file() or not zipfile.is_zipfile(target)):
        raise CrossMacOSError(f"Expected a valid ZIP archive for notarization: {target}")

    do_staple = (not is_zip) if staple is None else bool(staple)
    if is_zip and do_staple:
        raise CrossMacOSError("Apple Notary does not support stapling .zip archives; use staple=False")

    rcodesign = _resolve_rcodesign(cfg.rcodesign_bin)
    with ExitStack() as stack:
        api_json = _notary_key_path(cfg, stack)
        cmd = [
            rcodesign,
            "notary-submit",
            "--api-key-path",
            str(api_json),
            "--wait",
        ]
        if do_staple:
            cmd.append("--staple")
        cmd.append(str(target))

        mode_desc = "wait + staple" if do_staple else "wait, no staple"
        log(f"Submitting {target.name} to Apple Notary API ({mode_desc})...")
        proc = run_cmd(cmd, check=False, capture=True, timeout=timeout)
    combined = "\n".join(part for part in (proc.stdout, proc.stderr) if part)
    submission_id: str | None = None
    match = _SUBMISSION_ID_RE.search(combined)
    if match:
        submission_id = str(UUID(match.group(1)))
        log(f"Apple Notary submission ID for {target.name}: {submission_id}")

    if proc.returncode != 0:
        detail = combined.strip()
        if len(detail) > 2000:
            detail = detail[-2000:]
        id_note = f" (submission ID: {submission_id})" if submission_id else ""
        raise CrossMacOSError(
            f"Notarization failed for {target.name}{id_note} (exit {proc.returncode})"
            + (f"\n{detail}" if detail else "")
        )
    return submission_id


def notarize_and_staple(artifact_path: Path, cfg: NotaryConfig, *, timeout: int = 1800) -> str | None:
    """Submit an artifact (.dmg or .pkg) to Apple Notary API and staple the ticket."""
    return notarize_artifact(artifact_path, cfg, staple=True, timeout=timeout)
