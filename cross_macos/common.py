"""Shared utilities for GitHub Actions I/O, safe subprocess execution, and state tracking."""

from __future__ import annotations

import hashlib
import os
import platform
import secrets
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Iterable, Mapping, Sequence

_CLEANUP_PATHS: list[str] = []


class CrossMacOSError(RuntimeError):
    """Base error raised for actionable cross-compilation or packaging failures."""


def log(msg: str) -> None:
    print(f"[macos-cross] {msg}", flush=True)


def warn(msg: str) -> None:
    if os.environ.get("GITHUB_ACTIONS") == "true":
        print(f"::warning::{msg}", flush=True)
    else:
        print(f"[macos-cross] WARNING: {msg}", file=sys.stderr, flush=True)


def mask_secret(value: str) -> None:
    if not value or os.environ.get("GITHUB_ACTIONS") != "true":
        return
    for line in value.splitlines():
        if line:
            print(f"::add-mask::{line}", flush=True)


def parse_bool(raw: str | bool | None, default: bool = False) -> bool:
    if isinstance(raw, bool):
        return raw
    if raw is None:
        return default
    text = str(raw).strip().lower()
    if text == "":
        return default
    if text in {"1", "true", "yes", "y", "on"}:
        return True
    if text in {"0", "false", "no", "n", "off"}:
        return False
    raise CrossMacOSError(f"Invalid boolean value: {raw!r}")


def normalize_arch(raw: str) -> str:
    key = raw.strip().lower()
    if key in {"arm64", "aarch64"}:
        return "arm64"
    if key in {"x86_64", "x64", "amd64"}:
        return "x86_64"
    raise CrossMacOSError(f"Unsupported architecture: {raw!r}")


def host_arch() -> str:
    return normalize_arch(platform.machine())


def _append_kv_file(env_var: str, key: str, value: str) -> None:
    target = os.environ.get(env_var)
    if not target:
        return
    path = Path(target)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        if "\n" in value or "\r" in value:
            delim = f"MACOS_CROSS_EOF_{secrets.token_hex(8)}"
            fh.write(f"{key}<<{delim}\n{value}\n{delim}\n")
        else:
            fh.write(f"{key}={value}\n")


def set_output(name: str, value: str) -> None:
    _append_kv_file("GITHUB_OUTPUT", name, str(value))


def export_env(name: str, value: str) -> None:
    os.environ[name] = str(value)
    _append_kv_file("GITHUB_ENV", name, str(value))


def add_path(directory: str | Path) -> None:
    dir_str = str(directory)
    current = os.environ.get("PATH", "")
    parts = current.split(os.pathsep) if current else []
    if dir_str not in parts:
        os.environ["PATH"] = dir_str + (os.pathsep + current if current else "")
    target = os.environ.get("GITHUB_PATH")
    if target:
        with Path(target).open("a", encoding="utf-8") as fh:
            fh.write(f"{dir_str}\n")


def save_state(name: str, value: str) -> None:
    _append_kv_file("GITHUB_STATE", name, str(value))


def register_cleanup_path(path: str | Path) -> None:
    """Record a path to be wiped unconditionally by dist/post.mjs at job teardown."""
    resolved = str(Path(path).resolve())
    if resolved not in _CLEANUP_PATHS:
        _CLEANUP_PATHS.append(resolved)
    save_state("CLEANUP_PATHS", "\n".join(_CLEANUP_PATHS))


def get_input(name: str, default: str = "") -> str:
    """Read a GitHub Actions input from INPUT_<NAME> environment variable."""
    variants = (
        f"INPUT_{name.upper()}",
        f"INPUT_{name.upper().replace('-', '_')}",
        f"INPUT_{name.upper().replace(' ', '_')}",
    )
    for key in variants:
        val = os.environ.get(key)
        if val is not None:
            return val.strip()
    return default


def sha256_file(path: str | Path) -> str:
    h = hashlib.sha256()
    with Path(path).open("rb") as fh:
        while True:
            chunk = fh.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def atomic_write_bytes(path: str | Path, data: bytes, mode: int | None = None) -> Path:
    dest = Path(path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{dest.name}.", dir=str(dest.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        if mode is not None:
            os.chmod(tmp_path, mode)
        os.replace(tmp_path, dest)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise
    return dest


def atomic_write_text(path: str | Path, text: str, mode: int | None = None) -> Path:
    return atomic_write_bytes(path, text.encode("utf-8"), mode=mode)


def ensure_executable(path: str | Path) -> None:
    p = Path(path)
    st = p.stat()
    os.chmod(p, st.st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH | stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH)


def run_cmd(
    argv: Sequence[str],
    *,
    env: Mapping[str, str] | None = None,
    cwd: str | Path | None = None,
    check: bool = True,
    capture: bool = False,
    redact: Iterable[str] = (),
    timeout: int | float | None = None,
) -> subprocess.CompletedProcess[str]:
    merged_env = os.environ.copy()
    if env:
        merged_env.update({k: str(v) for k, v in env.items()})
    printable = " ".join(str(a) for a in argv)
    for secret in redact:
        if secret:
            printable = printable.replace(secret, "***")
    if not capture:
        log(f"$ {printable}")
    try:
        proc = subprocess.run(
            [str(a) for a in argv],
            env=merged_env,
            cwd=str(cwd) if cwd is not None else None,
            text=True,
            stdout=subprocess.PIPE if capture else None,
            stderr=subprocess.PIPE if capture else None,
            check=False,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        raise CrossMacOSError(f"Command timed out after {timeout}s: {printable}") from exc
    if check and proc.returncode != 0:
        detail = ""
        if capture:
            out = (proc.stderr or proc.stdout or "").strip()
            for secret in redact:
                if secret:
                    out = out.replace(secret, "***")
            if out:
                detail = f"\n{out}"
        raise CrossMacOSError(f"Command failed (exit {proc.returncode}): {printable}{detail}")
    return proc


def safe_rmtree(path: str | Path) -> None:
    p = Path(path)
    if p.is_symlink() or p.is_file():
        p.unlink(missing_ok=True)
    elif p.exists():
        shutil.rmtree(p, ignore_errors=True)
