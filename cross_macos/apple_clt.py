"""Clean-room Apple Command Line Tools (MacOSX.sdk + clang_rt.osx) fetcher and extractor.

Streams official Apple Software Update catalog metadata, parses XAR + PBZX + CPIO
entirely in Python standard library (zero macOS tools required), and extracts only
MacOSX*.sdk and libclang_rt.osx.a.
"""

from __future__ import annotations

import gzip
import io
import json
import lzma
import os
import plistlib
import re
import shutil
import stat
import struct
import tarfile
import tempfile
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Callable, Iterator

from .common import CrossMacOSError, log, run_cmd, sha256_file
from .macho import inspect_archive_arches

USER_AGENT = "SoftwareUpdate/1.0"

SWSCAN_CATALOGS = (
    # macOS 27 / 26 / 15 merged catalogs (newest first)
    "https://swscan.apple.com/content/catalogs/others/index-27-26-15-14-13-12-10.16-10.15-10.14-10.13-10.12-10.11-10.10-10.9-mountainlion-lion-snowleopard-leopard.merged-1.sucatalog.gz",
    "https://swscan.apple.com/content/catalogs/others/index-26-15-14-13-12-10.16-10.15-10.14-10.13-10.12-10.11-10.10-10.9-mountainlion-lion-snowleopard-leopard.merged-1.sucatalog.gz",
    "https://swscan.apple.com/content/catalogs/others/index-15-14-13-12-10.16-10.15-10.14-10.13-10.12-10.11-10.10-10.9-mountainlion-lion-snowleopard-leopard.merged-1.sucatalog.gz",
)


@dataclass
class SdkBundle:
    sdk_path: Path
    sdk_version: str
    clang_rt_path: Path | None
    clang_rt_arches: set[str]
    from_cache: bool = False
    staging_dir: Path | None = None


@dataclass
class CltProduct:
    product_id: str
    post_date: str
    sdk_pkg_url: str
    executables_pkg_url: str | None
    is_universal_exec: bool
    major_hint: int


# ---------------------------------------------------------------------------
# Pure-Python XAR TOC reader
# ---------------------------------------------------------------------------

def read_xar_member_span(fp: BinaryIO, member_name: str) -> tuple[int, int, str]:
    """Return (absolute_offset, compressed_length, encoding) of a member in an Apple .pkg (XAR)."""
    hdr = _read_exact(fp, 28)
    magic, hdr_size, _ver, toc_comp_len, _toc_uncomp_len, _cksum_alg = struct.unpack(">4sHHQQI", hdr)
    if magic != b"xar!":
        raise CrossMacOSError(f"Invalid XAR magic: {magic!r}")
    if hdr_size > 28:
        _read_exact(fp, hdr_size - 28)
    toc_comp = _read_exact(fp, toc_comp_len)
    toc_xml = zlib.decompress(toc_comp)
    heap_start = hdr_size + toc_comp_len

    root = ET.fromstring(toc_xml)
    for file_el in root.iter("file"):
        name_el = file_el.find("name")
        if name_el is None or name_el.text != member_name:
            continue
        data_el = file_el.find("data")
        if data_el is None:
            continue
        offset = int(data_el.findtext("offset", "0"))
        length = int(data_el.findtext("length", "0"))
        enc_el = data_el.find("encoding")
        style = enc_el.attrib.get("style", "") if enc_el is not None else ""
        return heap_start + offset, length, style
    raise CrossMacOSError(f"XAR member {member_name!r} not found in package TOC")


def _read_exact(fp: BinaryIO, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = fp.read(n - len(buf))
        if not chunk:
            raise EOFError(f"Unexpected EOF: needed {n} bytes, got {len(buf)}")
        buf.extend(chunk)
    return bytes(buf)


def _skip_bytes(fp: BinaryIO, n: int) -> None:
    if n <= 0:
        return
    if hasattr(fp, "seekable") and fp.seekable():
        fp.seek(n, os.SEEK_CUR)
        return
    remaining = n
    while remaining > 0:
        chunk = fp.read(min(remaining, 1024 * 1024))
        if not chunk:
            raise EOFError("Unexpected EOF while skipping stream")
        remaining -= len(chunk)


# ---------------------------------------------------------------------------
# Pure-Python PBZX streaming decompressor
# ---------------------------------------------------------------------------

def iter_pbzx_chunks(fp: BinaryIO, limit_bytes: int | None = None) -> Iterator[bytes]:
    """Yield decompressed CPIO chunks from a PBZX (or gzip) payload stream."""
    consumed = 0

    def read_n(n: int) -> bytes:
        nonlocal consumed
        if limit_bytes is not None and consumed + n > limit_bytes:
            raise EOFError("Reached payload boundary")
        data = _read_exact(fp, n)
        consumed += len(data)
        return data

    first4 = read_n(4)
    if first4[:2] == b"\x1f\x8b":
        # Legacy gzip payload
        rest = fp.read(limit_bytes - 4) if limit_bytes is not None else fp.read()
        yield gzip.decompress(first4 + rest)
        return
    if first4 != b"pbzx":
        raise CrossMacOSError(f"Unsupported pkg Payload header: {first4!r}")

    _flags = struct.unpack(">Q", read_n(8))[0]
    while limit_bytes is None or consumed < limit_bytes:
        try:
            hdr = read_n(16)
        except EOFError:
            break
        uncomp_len, comp_len = struct.unpack(">QQ", hdr)
        if comp_len == 0:
            break
        payload = read_n(comp_len)
        if comp_len < uncomp_len or payload[:6] == b"\xfd7zXZ\x00":
            yield lzma.decompress(payload)
        else:
            yield payload


# ---------------------------------------------------------------------------
# Pure-Python selective CPIO (odc + newc) streaming extractor
# ---------------------------------------------------------------------------

class _ChunkStream:
    """Buffered byte stream over an iterator of decompressed chunks."""

    def __init__(self, chunks: Iterator[bytes]) -> None:
        self._iter = chunks
        self._buf = bytearray()
        self._pos = 0
        self._eof = False

    def read(self, n: int) -> bytes:
        while len(self._buf) - self._pos < n and not self._eof:
            if self._pos > 0:
                del self._buf[: self._pos]
                self._pos = 0
            try:
                nxt = next(self._iter)
                if nxt:
                    self._buf.extend(nxt)
            except StopIteration:
                self._eof = True
        avail = len(self._buf) - self._pos
        take = min(n, avail)
        out = bytes(self._buf[self._pos : self._pos + take])
        self._pos += take
        if self._pos >= 1024 * 1024:
            del self._buf[: self._pos]
            self._pos = 0
        return out

    def read_exact(self, n: int) -> bytes:
        data = self.read(n)
        if len(data) < n:
            raise EOFError(f"CPIO stream truncated (wanted {n}, got {len(data)})")
        return data

    def skip(self, n: int) -> None:
        rem = n
        while rem > 0:
            chunk = self.read(min(rem, 1024 * 1024))
            if not chunk:
                raise EOFError("CPIO stream truncated during skip")
            rem -= len(chunk)


def _safe_relpath(raw: str) -> str:
    clean = raw.lstrip("./")
    parts = [p for p in clean.split("/") if p not in ("", ".")]
    if any(p == ".." for p in parts):
        raise CrossMacOSError(f"Unsafe path traversal in archive entry: {raw!r}")
    return "/".join(parts)


def extract_cpio_stream(
    chunks: Iterator[bytes],
    dest_dir: Path,
    map_path: Callable[[str], str | None],
    stop_when: Callable[[list[Path]], bool] | None = None,
) -> list[Path]:
    """Selectively extract entries from an odc (070707) or newc (070701/070702) CPIO stream."""
    stream = _ChunkStream(chunks)
    extracted: list[Path] = []
    dest_root = dest_dir.resolve()

    while True:
        magic = stream.read(6)
        if not magic:
            break
        if len(magic) < 6:
            break

        if magic == b"070707":
            # POSIX.1 portable ASCII format (odc) — standard for Apple pkg payloads
            rest = stream.read_exact(70)
            mode = int(rest[12:18], 8)
            namesize = int(rest[53:59], 8)
            filesize = int(rest[59:70], 8)
            name_bytes = stream.read_exact(namesize)
            name_pad = 0
            data_pad = 0
        elif magic in (b"070701", b"070702"):
            # SVR4 newc / crc format
            rest = stream.read_exact(104)
            mode = int(rest[8:16], 16)
            filesize = int(rest[48:56], 16)
            namesize = int(rest[88:96], 16)
            name_bytes = stream.read_exact(namesize)
            name_pad = (4 - ((110 + namesize) % 4)) % 4
            if name_pad:
                stream.skip(name_pad)
            data_pad = (4 - (filesize % 4)) % 4
        else:
            raise CrossMacOSError(f"Unsupported CPIO magic: {magic!r}")

        raw_name = name_bytes.rstrip(b"\x00").decode("utf-8", errors="replace")
        if raw_name == "TRAILER!!!":
            break

        rel = _safe_relpath(raw_name)
        mapped = map_path(rel) if rel else None

        if mapped is None:
            if filesize:
                stream.skip(filesize)
            if data_pad:
                stream.skip(data_pad)
            continue

        target = (dest_root / mapped).resolve()
        if target != dest_root and dest_root not in target.parents:
            raise CrossMacOSError(f"Extracted path escapes destination: {mapped!r}")

        ftype = stat.S_IFMT(mode)
        if ftype == stat.S_IFDIR:
            target.mkdir(parents=True, exist_ok=True)
            if filesize:
                stream.skip(filesize)
        elif ftype == stat.S_IFLNK:
            link_target = stream.read_exact(filesize).decode("utf-8", errors="replace")
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.exists() or target.is_symlink():
                target.unlink()
            os.symlink(link_target, target)
            extracted.append(target)
        elif ftype == stat.S_IFREG:
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.is_symlink():
                target.unlink()
            with target.open("wb") as out_fh:
                rem = filesize
                while rem > 0:
                    chunk = stream.read_exact(min(rem, 1024 * 1024))
                    out_fh.write(chunk)
                    rem -= len(chunk)
            os.chmod(target, stat.S_IMODE(mode) or 0o644)
            extracted.append(target)
        else:
            if filesize:
                stream.skip(filesize)

        if data_pad:
            stream.skip(data_pad)

        if stop_when is not None and stop_when(extracted):
            break

    return extracted


# ---------------------------------------------------------------------------
# Apple Software Update catalog discovery
# ---------------------------------------------------------------------------

def _sanitize_url_for_log(url: str) -> str:
    """Strip credentials, query parameters, and fragments before logging a URL."""
    parsed = urllib.parse.urlsplit(url)
    host = parsed.hostname or ""
    if parsed.port:
        host = f"{host}:{parsed.port}"
    return urllib.parse.urlunsplit((parsed.scheme, host, parsed.path, "", ""))


def _http_open(url: str, timeout: int = 60):
    parsed = urllib.parse.urlsplit(url)
    scheme = parsed.scheme.lower()
    if scheme != "https" and not (scheme == "http" and parsed.hostname in ("localhost", "127.0.0.1", "::1")):
        raise CrossMacOSError(f"Unsupported URL scheme (expected https): {parsed.scheme!r}")
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    return urllib.request.urlopen(req, timeout=timeout)


def _discover_clt_products(sdk_version: str = "latest-universal") -> list[CltProduct]:
    seen_ids: set[str] = set()
    products: list[CltProduct] = []

    for catalog_url in SWSCAN_CATALOGS:
        try:
            with _http_open(catalog_url, timeout=30) as resp:
                raw = resp.read()
            if catalog_url.endswith(".gz"):
                raw = gzip.decompress(raw)
            catalog = plistlib.loads(raw)
        except Exception as exc:
            log(f"Skipping catalog {catalog_url.rsplit('/', 1)[-1]}: {exc}")
            continue

        for pid, entry in catalog.get("Products", {}).items():
            if pid in seen_ids:
                continue
            pkgs = entry.get("Packages", [])
            nmos_url = None
            lmos_url = None
            exec_univ_url = None
            exec_plain_url = None
            for pk in pkgs:
                url = pk.get("URL", "")
                fname = url.rsplit("/", 1)[-1]
                if fname == "CLTools_macOSNMOS_SDK.pkg":
                    nmos_url = url
                elif fname == "CLTools_macOSLMOS_SDK.pkg":
                    lmos_url = url
                elif fname == "CLTools_Executables_Universal.pkg":
                    exec_univ_url = url
                elif fname == "CLTools_Executables.pkg":
                    exec_plain_url = url
            sdk_url = nmos_url or lmos_url
            if not sdk_url:
                continue

            post_date = str(entry.get("PostDate", ""))
            # Estimate macOS major generation from post date / universal naming
            year = int(post_date[:4]) if len(post_date) >= 4 and post_date[:4].isdigit() else 0
            if exec_univ_url:
                major_hint = 26
                is_univ = True
            elif year >= 2026 and post_date >= "2026-07-01":
                major_hint = 27
                is_univ = False
            else:
                major_hint = 15
                is_univ = True

            seen_ids.add(pid)
            products.append(
                CltProduct(
                    product_id=pid,
                    post_date=post_date,
                    sdk_pkg_url=sdk_url,
                    executables_pkg_url=exec_univ_url or exec_plain_url,
                    is_universal_exec=is_univ,
                    major_hint=major_hint,
                )
            )
        if products:
            break

    if not products:
        raise CrossMacOSError("No Apple Command Line Tools packages found in Software Update catalogs")

    products.sort(key=lambda p: p.post_date, reverse=True)
    mode = sdk_version.strip().lower()
    if mode in ("", "latest-universal", "universal"):
        univ = [p for p in products if p.is_universal_exec]
        return univ + [p for p in products if not p.is_universal_exec]
    if mode == "latest":
        return products
    if mode.isdigit():
        wanted = int(mode)
        matched = [p for p in products if p.major_hint == wanted]
        if matched:
            return matched
    return products


def _read_sdk_version(sdk_path: Path) -> str:
    js = sdk_path / "SDKSettings.json"
    if js.is_file():
        data = json.loads(js.read_text(encoding="utf-8"))
        if data.get("Version"):
            return str(data["Version"])
    pl = sdk_path / "SDKSettings.plist"
    if pl.is_file():
        with pl.open("rb") as fh:
            data = plistlib.load(fh)
        if data.get("Version"):
            return str(data["Version"])
    m = re.search(r"MacOSX(\d+(?:\.\d+)*)\.sdk$", sdk_path.name)
    return m.group(1) if m else "15.0"


def _validate_sdk_dir(sdk_path: Path) -> bool:
    return (
        sdk_path.is_dir()
        and (sdk_path / "usr" / "include" / "stdio.h").exists()
        and (
            (sdk_path / "usr" / "lib" / "libSystem.tbd").exists()
            or (sdk_path / "usr" / "lib" / "libSystem.B.tbd").exists()
        )
    )


def _find_sdk_in_tree(root: Path) -> Path | None:
    if _validate_sdk_dir(root):
        return root
    candidates = sorted(
        (p for p in root.rglob("MacOSX*.sdk") if p.is_dir() and not p.is_symlink()),
        key=lambda p: (len(p.parts), p.name),
    )
    for cand in candidates:
        if _validate_sdk_dir(cand):
            return cand
    return None


def _find_clang_rt_in_tree(root: Path) -> Path | None:
    for cand in root.rglob("libclang_rt.osx.a"):
        if cand.is_file():
            return cand
    return None


def _stream_extract_pkg(
    url: str,
    dest_dir: Path,
    map_path: Callable[[str], str | None],
    stop_when: Callable[[list[Path]], bool] | None = None,
) -> list[Path]:
    """Stream-extract selected files from a remote Apple .pkg (XAR -> PBZX -> CPIO)."""
    with _http_open(url, timeout=180) as resp:
        # Buffer initial bytes to read XAR header + TOC, then stream Payload
        header_28 = _read_exact(resp, 28)
        magic, hdr_size, _ver, toc_comp_len, _toc_uncomp_len, _cksum = struct.unpack(">4sHHQQI", header_28)
        if magic != b"xar!":
            raise CrossMacOSError(f"Remote pkg {url} is not XAR (magic={magic!r})")
        extra_hdr = _read_exact(resp, hdr_size - 28) if hdr_size > 28 else b""
        toc_comp = _read_exact(resp, toc_comp_len)
        toc_buf = io.BytesIO(header_28 + extra_hdr + toc_comp)
        payload_off, payload_len, _style = read_xar_member_span(toc_buf, "Payload")
        already_read = hdr_size + toc_comp_len
        if payload_off < already_read:
            raise CrossMacOSError("Unexpected Payload offset before XAR heap")
        _skip_bytes(resp, payload_off - already_read)
        chunks = iter_pbzx_chunks(resp, limit_bytes=payload_len)
        return extract_cpio_stream(chunks, dest_dir, map_path=map_path, stop_when=stop_when)


def _safe_extract_zip(archive: Path, extract_root: Path) -> None:
    """Extract a ZIP archive while blocking ZipSlip path traversal and escaping symlinks."""
    root = extract_root.resolve()
    with zipfile.ZipFile(archive) as zf:
        for info in zf.infolist():
            name = info.filename
            if name.startswith("/") or name.startswith("\\") or ".." in Path(name).parts:
                raise CrossMacOSError(f"Unsafe path traversal in ZIP archive: {name!r}")
            target = (root / name).resolve()
            if target != root and root not in target.parents:
                raise CrossMacOSError(f"ZIP entry escapes extraction root: {name!r}")
            mode = info.external_attr >> 16
            if stat.S_ISLNK(mode):
                link_target = zf.read(info).decode("utf-8", errors="replace")
                if os.path.isabs(link_target):
                    raise CrossMacOSError(f"Unsafe absolute symlink in ZIP archive: {name!r}")
                resolved_link = (target.parent / link_target).resolve()
                if resolved_link != root and root not in resolved_link.parents:
                    raise CrossMacOSError(f"Symlink escapes extraction root in ZIP archive: {name!r}")
                target.parent.mkdir(parents=True, exist_ok=True)
                if target.exists() or target.is_symlink():
                    target.unlink()
                os.symlink(link_target, target)
            elif info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info, "r") as src_fh, target.open("wb") as dst_fh:
                    shutil.copyfileobj(src_fh, dst_fh, length=1024 * 1024)
                perm = stat.S_IMODE(mode)
                if perm:
                    os.chmod(target, perm)


def _extract_archive_url(url: str, cache_dir: Path, expected_sha256: str = "") -> SdkBundle:
    safe_url = _sanitize_url_for_log(url)
    log(f"Downloading custom SDK archive from {safe_url} ...")
    cache_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="macos-sdk-dl-") as tmp:
        tmp_path = Path(tmp)
        raw_name = Path(urllib.parse.urlsplit(url).path).name
        fname = raw_name if raw_name not in ("", ".", "..") else "sdk-archive"
        archive = tmp_path / fname
        with _http_open(url, timeout=300) as resp, archive.open("wb") as out:
            shutil.copyfileobj(resp, out, length=1024 * 1024)

        if expected_sha256:
            actual = sha256_file(archive)
            if actual != expected_sha256:
                raise CrossMacOSError(f"SDK archive SHA-256 mismatch: expected {expected_sha256}, got {actual}")

        extract_root = cache_dir / "extracted"
        extract_root.mkdir(parents=True, exist_ok=True)
        lower = fname.lower()
        if lower.endswith(".zip"):
            _safe_extract_zip(archive, extract_root)
        elif lower.endswith(".tar.zst") or lower.endswith(".tzst"):
            run_cmd(["tar", "--zstd", "-xf", str(archive), "-C", str(extract_root)])
        else:
            with tarfile.open(archive, "r:*") as tf:
                tf.extractall(extract_root, filter="data")

    sdk_path = _find_sdk_in_tree(cache_dir)
    if not sdk_path:
        raise CrossMacOSError(f"No valid MacOSX.sdk found inside archive {safe_url}")
    rt = _find_clang_rt_in_tree(cache_dir)
    arches = inspect_archive_arches(rt) if rt else set()
    return SdkBundle(sdk_path=sdk_path, sdk_version=_read_sdk_version(sdk_path), clang_rt_path=rt, clang_rt_arches=arches)


def fetch_or_locate_sdk(
    *,
    cache_dir: Path,
    accept_apple_sdk_license: bool = False,
    local_sdk_path: str = "",
    sdk_archive_url: str = "",
    sdk_archive_sha256: str = "",
    sdk_version: str = "latest-universal",
) -> SdkBundle:
    """Resolve MacOSX.sdk + optional libclang_rt.osx.a from local path, archive URL, cache, or Apple CDN."""
    if sdk_archive_sha256:
        if not sdk_archive_url or local_sdk_path:
            raise CrossMacOSError("sdk-archive-sha256 requires sdk-archive-url without local-sdk-path")
        if not re.fullmatch(r"[0-9a-fA-F]{64}", sdk_archive_sha256):
            raise CrossMacOSError("sdk-archive-sha256 must contain exactly 64 hexadecimal digits")
        # Keep pinned extractions and their teardown separate from existing cache entries.
        cache_dir.mkdir(parents=True, exist_ok=True)
        staging = Path(tempfile.mkdtemp(prefix="verified-", dir=cache_dir))
        try:
            sdk = _extract_archive_url(sdk_archive_url, staging, sdk_archive_sha256.lower())
        except Exception:
            shutil.rmtree(staging, ignore_errors=True)
            raise
        sdk.staging_dir = staging
        return sdk

    if local_sdk_path:
        local = Path(local_sdk_path).expanduser().resolve()
        sdk_path = _find_sdk_in_tree(local)
        if not sdk_path:
            raise CrossMacOSError(f"local-sdk-path does not contain a valid MacOSX.sdk: {local}")
        rt = _find_clang_rt_in_tree(local) or _find_clang_rt_in_tree(local.parent)
        arches = inspect_archive_arches(rt) if rt else set()
        ver = _read_sdk_version(sdk_path)
        log(f"Using local MacOSX {ver} SDK at {sdk_path}")
        return SdkBundle(sdk_path=sdk_path, sdk_version=ver, clang_rt_path=rt, clang_rt_arches=arches, from_cache=True)

    # Check warm cache first
    cached_sdk = _find_sdk_in_tree(cache_dir) if cache_dir.exists() else None
    if cached_sdk:
        cached_rt = _find_clang_rt_in_tree(cache_dir)
        arches = inspect_archive_arches(cached_rt) if cached_rt else set()
        ver = _read_sdk_version(cached_sdk)
        log(f"Reusing cached MacOSX {ver} SDK at {cached_sdk}")
        return SdkBundle(sdk_path=cached_sdk, sdk_version=ver, clang_rt_path=cached_rt, clang_rt_arches=arches, from_cache=True)

    if sdk_archive_url:
        return _extract_archive_url(sdk_archive_url, cache_dir)

    if not accept_apple_sdk_license:
        raise CrossMacOSError(
            "Apple SDK download requires accept-apple-sdk-license: 'true' "
            "(confirming acceptance of the Apple Xcode and Apple SDKs Agreement) "
            "or providing local-sdk-path / sdk-archive-url."
        )

    products = _discover_clt_products(sdk_version=sdk_version)
    chosen = products[0]
    log(
        f"Fetching Apple CLT product {chosen.product_id} "
        f"(posted {chosen.post_date}, universal_rt={chosen.is_universal_exec})"
    )

    cache_dir.mkdir(parents=True, exist_ok=True)
    sdk_dest = cache_dir / "SDKs"

    def map_sdk_entry(rel: str) -> str | None:
        m = re.search(r"(MacOSX[^/]*\.sdk(?:/.*)?)$", rel)
        return m.group(1) if m else None

    log(f"Streaming MacOSX SDK from {chosen.sdk_pkg_url.rsplit('/', 1)[-1]} ...")
    _stream_extract_pkg(chosen.sdk_pkg_url, sdk_dest, map_path=map_sdk_entry)

    sdk_path = _find_sdk_in_tree(sdk_dest)
    if not sdk_path:
        raise CrossMacOSError(f"Failed to extract a valid MacOSX.sdk from {chosen.sdk_pkg_url}")

    rt_path: Path | None = None
    if chosen.executables_pkg_url:
        rt_dest = cache_dir / "clang_rt"

        def map_rt_entry(rel: str) -> str | None:
            base = rel.rsplit("/", 1)[-1]
            if base in ("libclang_rt.osx.a", "libclang_rt.eprintf.a"):
                return base
            return None

        def got_rt(found: list[Path]) -> bool:
            return any(p.name == "libclang_rt.osx.a" for p in found)

        log(f"Streaming libclang_rt.osx.a from {chosen.executables_pkg_url.rsplit('/', 1)[-1]} ...")
        try:
            _stream_extract_pkg(
                chosen.executables_pkg_url,
                rt_dest,
                map_path=map_rt_entry,
                stop_when=got_rt,
            )
            rt_path = _find_clang_rt_in_tree(rt_dest)
        except Exception as exc:
            log(f"Warning: could not extract libclang_rt.osx.a ({exc}); proceeding without Apple compiler-rt")

    arches = inspect_archive_arches(rt_path) if rt_path else set()
    ver = _read_sdk_version(sdk_path)
    log(
        f"Staged MacOSX {ver} SDK at {sdk_path}"
        + (f" + libclang_rt.osx.a ({sorted(arches)})" if rt_path else "")
    )
    return SdkBundle(sdk_path=sdk_path, sdk_version=ver, clang_rt_path=rt_path, clang_rt_arches=arches, from_cache=False)
