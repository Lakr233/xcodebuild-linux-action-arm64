#!/usr/bin/env python3
"""Download only the required macOS 27.2.1 (26B131) IPSW members from Apple's CDN via HTTP Range."""

import argparse
import os
import struct
import sys
import time
import urllib.error
import urllib.request
import zlib

IPSW_URL = (
    "https://updates.cdn-apple.com/2026FallFCS/"
    "c202a724-db7e-4d56-917b-110aa0226507/"
    "UniversalMac_27.2.1_26B131_Restore.ipsw"
)

MEMBERS = {
    "Firmware/all_flash/DeviceTree.j313ap.im4p": "DeviceTree.j313ap.im4p",
    "141-12233-179.dmg": "141-12233-179.dmg",
    "141-12293-176.dmg.aea": "141-12293-176.dmg.aea",
    "141-12228-174.dmg.aea": "141-12228-174.dmg.aea",
}

MAX_ATTEMPTS = 6


def http_range(url: str, start: int, end: int | None = None, tail: int | None = None) -> bytes:
    hdr = f"bytes=-{tail}" if tail is not None else f"bytes={start}-{end}"
    last_err: Exception | None = None
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            req = urllib.request.Request(url, headers={"Range": hdr, "User-Agent": "iDroid-CI/1.0"})
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.read()
        except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, OSError) as exc:
            last_err = exc
            if attempt == MAX_ATTEMPTS:
                break
            delay = min(2**attempt, 30)
            print(
                f"[fetch-macos] range {hdr} failed (attempt {attempt}/{MAX_ATTEMPTS}: {exc}); retrying in {delay}s...",
                file=sys.stderr,
                flush=True,
            )
            time.sleep(delay)
    raise RuntimeError(f"Range request {hdr} failed after {MAX_ATTEMPTS} attempts: {last_err}") from last_err


def parse_zip_directory(url: str) -> dict[str, tuple[int, int, int, int]]:
    tail = http_range(url, 0, tail=65536)
    eocd = tail.rfind(b"PK\x05\x06")
    if eocd < 0:
        raise RuntimeError("ZIP EOCD not found")
    cd_size, cd_off = struct.unpack_from("<II", tail, eocd + 12)
    if cd_off == 0xFFFFFFFF or cd_size == 0xFFFFFFFF:
        loc = eocd - 20
        z64_off = struct.unpack_from("<Q", tail, loc + 8)[0]
        rec = http_range(url, z64_off, z64_off + 55)
        cd_size, cd_off = struct.unpack_from("<QQ", rec, 40)

    cd = http_range(url, cd_off, cd_off + cd_size - 1)
    pos = 0
    entries: dict[str, tuple[int, int, int, int]] = {}
    while pos < len(cd):
        assert cd[pos : pos + 4] == b"PK\x01\x02"
        comp_method, _, _, _, csize, usize, nlen, elen, clen = struct.unpack_from(
            "<HHHIIIHHH", cd, pos + 10
        )
        lh_off = struct.unpack_from("<I", cd, pos + 42)[0]
        name = cd[pos + 46 : pos + 46 + nlen].decode("utf-8", "replace")
        extra = cd[pos + 46 + nlen : pos + 46 + nlen + elen]
        ep = 0
        while ep + 4 <= len(extra):
            eid, esz = struct.unpack_from("<HH", extra, ep)
            ep += 4
            if eid == 0x0001:
                ed = extra[ep : ep + esz]
                idx = 0
                if usize == 0xFFFFFFFF:
                    usize = struct.unpack_from("<Q", ed, idx)[0]
                    idx += 8
                if csize == 0xFFFFFFFF:
                    csize = struct.unpack_from("<Q", ed, idx)[0]
                    idx += 8
                if lh_off == 0xFFFFFFFF:
                    lh_off = struct.unpack_from("<Q", ed, idx)[0]
                    idx += 8
            ep += esz
        if name in MEMBERS:
            entries[name] = (comp_method, csize, usize, lh_off)
        pos += 46 + nlen + elen + clen
    return entries


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True, help="Output firmware directory")
    ap.add_argument("--url", default=IPSW_URL, help="macOS IPSW URL")
    args = ap.parse_args()

    os.makedirs(args.out, exist_ok=True)
    entries = parse_zip_directory(args.url)
    missing = [k for k in MEMBERS if k not in entries]
    if missing:
        raise RuntimeError(f"Missing IPSW members: {missing}")

    for name, dst_name in MEMBERS.items():
        dst = os.path.join(args.out, dst_name)
        method, csize, usize, lh_off = entries[name]
        if os.path.exists(dst) and os.path.getsize(dst) == usize:
            print(f"[fetch-macos] already present: {dst_name} ({usize} bytes)", flush=True)
            continue
        lh = http_range(args.url, lh_off, lh_off + 29)
        nlen, elen = struct.unpack_from("<HH", lh, 26)
        data_off = lh_off + 30 + nlen + elen
        t0 = time.time()
        print(f"[fetch-macos] downloading {dst_name} ({csize / 1e6:.1f} MB, method={method})...", flush=True)
        tmp = dst + ".part"
        last_err: Exception | None = None
        for attempt in range(1, MAX_ATTEMPTS + 1):
            try:
                req = urllib.request.Request(
                    args.url,
                    headers={"Range": f"bytes={data_off}-{data_off + csize - 1}", "User-Agent": "iDroid-CI/1.0"},
                )
                decomp = zlib.decompressobj(-zlib.MAX_WBITS) if method == 8 else None
                with urllib.request.urlopen(req, timeout=180) as r, open(tmp, "wb") as f:
                    while True:
                        chunk = r.read(2 * 1024 * 1024)
                        if not chunk:
                            break
                        f.write(decomp.decompress(chunk) if decomp else chunk)
                    if decomp:
                        f.write(decomp.flush())
                if os.path.getsize(tmp) != usize:
                    raise RuntimeError(f"size mismatch: got {os.path.getsize(tmp)}, expected {usize}")
                last_err = None
                break
            except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, OSError, RuntimeError) as exc:
                last_err = exc
                if attempt == MAX_ATTEMPTS:
                    break
                delay = min(2**attempt, 30)
                print(
                    f"[fetch-macos] download {dst_name} failed (attempt {attempt}/{MAX_ATTEMPTS}: {exc}); retrying in {delay}s...",
                    file=sys.stderr,
                    flush=True,
                )
                time.sleep(delay)
        if last_err is not None:
            raise RuntimeError(f"Failed to download {dst_name} after {MAX_ATTEMPTS} attempts: {last_err}") from last_err
        os.replace(tmp, dst)
        dt = max(time.time() - t0, 0.001)
        print(
            f"[fetch-macos] done {dst_name}: {os.path.getsize(dst) / 1e6:.1f} MB in {dt:.1f}s ({csize / dt / 1e6:.1f} MB/s)",
            flush=True,
        )


if __name__ == "__main__":
    main()
