"""Pure-Python PNG to Apple ICNS converter (zero mandatory external dependencies)."""

from __future__ import annotations

import io
import shutil
import struct
import subprocess
import tempfile
from pathlib import Path

from .common import CrossMacOSError, atomic_write_bytes

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
ICNS_MAGIC = b"icns"

# Modern macOS (10.7+) natively renders PNG payloads in these ICNS icon types.
_SIZE_TO_OSTYPE = {
    128: b"ic07",
    256: b"ic08",
    512: b"ic09",
    1024: b"ic10",
}


def read_png_dimensions(data: bytes) -> tuple[int, int]:
    if len(data) < 24 or data[:8] != PNG_SIGNATURE or data[12:16] != b"IHDR":
        raise CrossMacOSError("Input icon is not a valid PNG file")
    width, height = struct.unpack(">II", data[16:24])
    if width == 0 or height == 0:
        raise CrossMacOSError(f"Invalid PNG icon dimensions: {width}x{height}")
    return width, height


def _resize_png_pillow(data: bytes, size: int) -> bytes | None:
    try:
        from PIL import Image  # type: ignore[import-not-found]
    except Exception:
        return None
    img = Image.open(io.BytesIO(data)).convert("RGBA")
    resized = img.resize((size, size), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    resized.save(buf, format="PNG")
    return buf.getvalue()


def _resize_png_cli(src_path: Path, size: int) -> bytes | None:
    convert = shutil.which("magick") or shutil.which("convert")
    sips = shutil.which("sips")
    if not convert and not sips:
        return None
    with tempfile.TemporaryDirectory(prefix="icns-resize-") as tmp:
        out = Path(tmp) / f"icon_{size}.png"
        if convert:
            cmd = [convert, str(src_path), "-resize", f"{size}x{size}!", f"PNG32:{out}"]
        else:
            cmd = [sips, "-z", str(size), str(size), str(src_path), "--out", str(out)]
        proc = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
        if proc.returncode == 0 and out.is_file():
            return out.read_bytes()
    return None


def encode_icns(chunks: list[tuple[bytes, bytes]]) -> bytes:
    body = bytearray()
    for ostype, payload in chunks:
        if len(ostype) != 4:
            raise CrossMacOSError(f"Invalid ICNS OSType: {ostype!r}")
        body.extend(ostype)
        body.extend(struct.pack(">I", 8 + len(payload)))
        body.extend(payload)
    total = 8 + len(body)
    return ICNS_MAGIC + struct.pack(">I", total) + bytes(body)


def build_icns(src: str | Path, dest: str | Path) -> Path:
    """Convert a .png (or validate an existing .icns) into a macOS .icns file."""
    src_path = Path(src)
    dest_path = Path(dest)
    if not src_path.is_file():
        raise CrossMacOSError(f"Icon file not found: {src_path}")

    raw = src_path.read_bytes()
    if raw[:4] == ICNS_MAGIC:
        if len(raw) < 8:
            raise CrossMacOSError(f"Truncated .icns file: {src_path}")
        return atomic_write_bytes(dest_path, raw)

    width, height = read_png_dimensions(raw)
    max_dim = max(width, height)

    chunks: list[tuple[bytes, bytes]] = []
    for target_size, ostype in _SIZE_TO_OSTYPE.items():
        if target_size > max_dim and target_size > 128:
            continue
        if width == target_size and height == target_size:
            chunks.append((ostype, raw))
            continue
        resized = _resize_png_pillow(raw, target_size) or _resize_png_cli(src_path, target_size)
        if resized:
            chunks.append((ostype, resized))

    if not chunks:
        # Pure-Python fallback when neither Pillow nor ImageMagick/sips is installed:
        # embed the original PNG into the closest modern ICNS PNG chunk.
        if max_dim >= 512:
            ostype = b"ic10"
        elif max_dim >= 256:
            ostype = b"ic09"
        elif max_dim >= 128:
            ostype = b"ic08"
        else:
            ostype = b"ic07"
        chunks.append((ostype, raw))

    return atomic_write_bytes(dest_path, encode_icns(chunks))
