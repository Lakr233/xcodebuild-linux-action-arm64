"""Pure-Python Apple Flat .pkg (Product Archive: XAR + Distribution + PackageInfo + CPIO.gz + BOM)."""

from __future__ import annotations

import gzip
import hashlib
import io
import os
import stat
import struct
import xml.etree.ElementTree as ET
import zlib
from dataclasses import dataclass
from pathlib import Path
from xml.sax.saxutils import escape as xml_escape

from .common import CrossMacOSError, log


# ---------------------------------------------------------------------------
# POSIX ODC CPIO + gzip builder (standard Apple pkg Payload/Scripts format)
# ---------------------------------------------------------------------------

def _odc_header(
    *,
    ino: int,
    mode: int,
    nlink: int,
    mtime: int,
    namesize: int,
    filesize: int,
) -> bytes:
    text = (
        f"070707"
        f"{0:06o}"
        f"{ino & 0o777777:06o}"
        f"{mode & 0o777777:06o}"
        f"{0:06o}"
        f"{0:06o}"
        f"{nlink & 0o777777:06o}"
        f"{0:06o}"
        f"{mtime & 0o77777777777:011o}"
        f"{namesize & 0o777777:06o}"
        f"{filesize & 0o77777777777:011o}"
    )
    raw = text.encode("ascii")
    assert len(raw) == 76
    return raw


@dataclass
class _PkgEntry:
    rel_path: str  # e.g. "." or "./MyApp.app/Contents/MacOS/MyApp"
    name: str
    parent_rel: str
    kind: str  # "dir", "file", "symlink"
    mode: int
    size: int
    mtime: int
    src_path: Path | None = None
    link_target: str | None = None


def _collect_payload_entries(payload_root: Path) -> list[_PkgEntry]:
    entries: list[_PkgEntry] = [
        _PkgEntry(
            rel_path=".",
            name=".",
            parent_rel="",
            kind="dir",
            mode=stat.S_IFDIR | 0o755,
            size=0,
            mtime=int(payload_root.stat().st_mtime),
        )
    ]
    for cur_root, dirs, files in os.walk(payload_root):
        dirs.sort()
        files.sort()
        cur = Path(cur_root)
        rel_dir = cur.relative_to(payload_root)
        parent_rel = "." if str(rel_dir) == "." else f"./{rel_dir.as_posix()}"

        for name in dirs:
            p = cur / name
            st = os.lstat(p)
            rp = f"{parent_rel}/{name}"
            if stat.S_ISLNK(st.st_mode):
                target = os.readlink(p)
                entries.append(
                    _PkgEntry(
                        rel_path=rp,
                        name=name,
                        parent_rel=parent_rel,
                        kind="symlink",
                        mode=stat.S_IFLNK | 0o777,
                        size=len(target.encode("utf-8")),
                        mtime=int(st.st_mtime),
                        link_target=target,
                    )
                )
            else:
                entries.append(
                    _PkgEntry(
                        rel_path=rp,
                        name=name,
                        parent_rel=parent_rel,
                        kind="dir",
                        mode=stat.S_IFDIR | (stat.S_IMODE(st.st_mode) or 0o755),
                        size=0,
                        mtime=int(st.st_mtime),
                    )
                )

        for name in files:
            p = cur / name
            st = os.lstat(p)
            rp = f"{parent_rel}/{name}"
            if stat.S_ISLNK(st.st_mode):
                target = os.readlink(p)
                entries.append(
                    _PkgEntry(
                        rel_path=rp,
                        name=name,
                        parent_rel=parent_rel,
                        kind="symlink",
                        mode=stat.S_IFLNK | 0o777,
                        size=len(target.encode("utf-8")),
                        mtime=int(st.st_mtime),
                        link_target=target,
                    )
                )
            elif stat.S_ISREG(st.st_mode):
                entries.append(
                    _PkgEntry(
                        rel_path=rp,
                        name=name,
                        parent_rel=parent_rel,
                        kind="file",
                        mode=stat.S_IFREG | (stat.S_IMODE(st.st_mode) or 0o644),
                        size=st.st_size,
                        mtime=int(st.st_mtime),
                        src_path=p,
                    )
                )
    return entries


def build_odc_cpio_gz(entries: list[_PkgEntry]) -> bytes:
    buf = io.BytesIO()
    with gzip.GzipFile(fileobj=buf, mode="wb", mtime=0) as gz:
        for idx, ent in enumerate(entries, start=1):
            name_b = ent.rel_path.encode("utf-8") + b"\x00"
            if ent.kind == "dir":
                gz.write(_odc_header(ino=idx, mode=ent.mode, nlink=2, mtime=ent.mtime, namesize=len(name_b), filesize=0))
                gz.write(name_b)
            elif ent.kind == "symlink":
                raw = (ent.link_target or "").encode("utf-8")
                gz.write(_odc_header(ino=idx, mode=ent.mode, nlink=1, mtime=ent.mtime, namesize=len(name_b), filesize=len(raw)))
                gz.write(name_b)
                gz.write(raw)
            else:
                gz.write(_odc_header(ino=idx, mode=ent.mode, nlink=1, mtime=ent.mtime, namesize=len(name_b), filesize=ent.size))
                gz.write(name_b)
                if ent.src_path is not None:
                    with ent.src_path.open("rb") as fh:
                        while True:
                            chunk = fh.read(1024 * 1024)
                            if not chunk:
                                break
                            gz.write(chunk)
        trailer = b"TRAILER!!!\x00"
        gz.write(_odc_header(ino=0, mode=0, nlink=1, mtime=0, namesize=len(trailer), filesize=0))
        gz.write(trailer)
    return buf.getvalue()


# ---------------------------------------------------------------------------
# Pure-Python Apple BOMStore v1 builder (compatible with lsbom & installer)
# ---------------------------------------------------------------------------

def _cksum_crc(data: bytes) -> int:
    # POSIX cksum CRC-32 used by Apple BOMPathInfo2
    crc = 0
    for b in data:
        crc ^= b << 24
        for _ in range(8):
            if crc & 0x80000000:
                crc = ((crc << 1) ^ 0x04C11DB7) & 0xFFFFFFFF
            else:
                crc = (crc << 1) & 0xFFFFFFFF
    n = len(data)
    while n > 0:
        b = n & 0xFF
        crc ^= b << 24
        for _ in range(8):
            if crc & 0x80000000:
                crc = ((crc << 1) ^ 0x04C11DB7) & 0xFFFFFFFF
            else:
                crc = (crc << 1) & 0xFFFFFFFF
        n >>= 8
    return (~crc) & 0xFFFFFFFF


def build_bom(entries: list[_PkgEntry]) -> bytes:
    """Build a valid Apple BOMStore v1 binary Bill of Materials for flat .pkg."""
    # Block table: block 0 is always empty (offset=0, len=0)
    blocks: list[bytes] = [b""]

    def add_block(blob: bytes) -> int:
        idx = len(blocks)
        blocks.append(blob)
        return idx

    path_ids: dict[str, int] = {}
    path_records: list[tuple[int, int]] = []  # (value_block_idx, key_block_idx)

    for path_id, ent in enumerate(entries, start=1):
        path_ids[ent.rel_path] = path_id
        parent_id = path_ids.get(ent.parent_rel, 0) if ent.parent_rel else 0

        if ent.kind == "dir":
            bom_type = 2
            crc = 0
            link_len = 0
            link_bytes = b""
        elif ent.kind == "symlink":
            bom_type = 3
            raw_link = (ent.link_target or "").encode("utf-8")
            crc = _cksum_crc(raw_link)
            link_bytes = raw_link + b"\x00"
            link_len = len(link_bytes)
        else:
            bom_type = 1
            crc = _cksum_crc(ent.src_path.read_bytes()) if ent.src_path else 0
            link_len = 0
            link_bytes = b""

        # BOMPathInfo2
        info2 = struct.pack(
            ">BBHHIIIIBII",
            bom_type,      # type (1=file, 2=dir, 3=link)
            1,             # unknown0
            0,             # architecture
            ent.mode & 0xFFFF,
            0,             # user (root)
            0,             # group (wheel)
            ent.mtime & 0xFFFFFFFF,
            ent.size & 0xFFFFFFFF,
            1,             # unknown1
            crc,           # checksum
            link_len,      # linkNameLength
        ) + link_bytes
        info2_blk = add_block(info2)

        # BOMPathInfo1: (id, index -> info2_blk)
        info1_blk = add_block(struct.pack(">II", path_id, info2_blk))

        # BOMPathIndices key: (parent_id, name_cstr)
        key_blk = add_block(struct.pack(">I", parent_id) + ent.name.encode("utf-8") + b"\x00")
        path_records.append((info1_blk, key_blk))

    # Build Paths B-tree leaf node(s)
    # BOMPaths node: isLeaf(H), count(H), forward(I), backward(I), then count * (valueIndex(I), keyIndex(I))
    max_per_leaf = 400
    leaf_chunks = [path_records[i : i + max_per_leaf] for i in range(0, len(path_records), max_per_leaf)]
    leaf_blks: list[int] = []
    # Reserve block indices for leaves first so forward/backward pointers are exact
    base_leaf_idx = len(blocks)
    for _ in leaf_chunks:
        blocks.append(b"")

    for i, chunk in enumerate(leaf_chunks):
        blk_idx = base_leaf_idx + i
        fwd = (base_leaf_idx + i + 1) if (i + 1 < len(leaf_chunks)) else 0
        bwd = (base_leaf_idx + i - 1) if (i > 0) else 0
        body = bytearray(struct.pack(">HHII", 1, len(chunk), fwd, bwd))
        for val_i, key_i in chunk:
            body.extend(struct.pack(">II", val_i, key_i))
        blocks[blk_idx] = bytes(body)
        leaf_blks.append(blk_idx)

    if len(leaf_blks) == 1:
        root_blk = leaf_blks[0]
    else:
        # Single root index node pointing to leaf nodes
        root_body = bytearray(struct.pack(">HHII", 0, len(leaf_blks), 0, 0))
        for i, lblk in enumerate(leaf_blks):
            first_key_blk = leaf_chunks[i][0][1]
            root_body.extend(struct.pack(">II", lblk, first_key_blk))
        root_blk = add_block(bytes(root_body))

    # BOMTree for "Paths"
    paths_tree_blk = add_block(struct.pack(">4sIIIIB", b"tree", 1, root_blk, 4096, len(path_records), 0))

    # BOMInfo for "BomInfo"
    bom_info_blk = add_block(struct.pack(">IIII", 1, len(entries), 1, 0) + struct.pack(">IIII", 0, 0, 0, 0))

    # Standard optional variables (HLIndex, VIndex -> tree, Size64)
    empty_leaf = add_block(struct.pack(">HHII", 1, 0, 0, 0))
    hl_tree_blk = add_block(struct.pack(">4sIIIIB", b"tree", 1, empty_leaf, 4096, 0, 0))
    vindex_tree_blk = add_block(struct.pack(">4sIIIIB", b"tree", 1, empty_leaf, 4096, 0, 1))
    vindex_blk = add_block(struct.pack(">IIIB", 1, vindex_tree_blk, 0, 0))
    size64_tree_blk = add_block(struct.pack(">4sIIIIB", b"tree", 1, empty_leaf, 4096, 0, 0))

    # Build variables table: count(I) + entries (blockIndex(I), nameLen(B), name)
    vars_list = [
        ("BomInfo", bom_info_blk),
        ("Paths", paths_tree_blk),
        ("HLIndex", hl_tree_blk),
        ("VIndex", vindex_blk),
        ("Size64", size64_tree_blk),
    ]
    vars_buf = bytearray(struct.pack(">I", len(vars_list)))
    for vname, vblk in vars_list:
        vb = vname.encode("ascii")
        vars_buf.extend(struct.pack(">IB", vblk, len(vb)) + vb)

    # Assemble binary file:
    # [512B BOMHeader] [block payloads...] [BOMBlockTable + freeList] [BOMVars]
    header_size = 512
    data_buf = bytearray()
    offsets_lens: list[tuple[int, int]] = []
    for idx, blob in enumerate(blocks):
        if idx == 0 or len(blob) == 0:
            offsets_lens.append((0, 0))
        else:
            off = header_size + len(data_buf)
            data_buf.extend(blob)
            offsets_lens.append((off, len(blob)))

    index_offset = header_size + len(data_buf)
    index_buf = bytearray(struct.pack(">I", len(offsets_lens)))
    for off, length in offsets_lens:
        index_buf.extend(struct.pack(">II", off, length))
    # Free list: 0 entries + two sentinel zero uint32s
    index_buf.extend(struct.pack(">III", 0, 0, 0))

    vars_offset = index_offset + len(index_buf)
    vars_length = len(vars_buf)

    # BOMHeader (32 bytes used, padded to 512 bytes)
    bom_header = struct.pack(
        ">8sIIIIIII",
        b"BOMStore",
        1,                       # version
        len(blocks) - 1,         # numberOfBlocks
        index_offset,            # indexOffset
        len(index_buf),          # indexLength
        vars_offset,             # varsOffset
        vars_length,             # varsLength
        0,
    ).ljust(header_size, b"\x00")

    return bom_header + bytes(data_buf) + bytes(index_buf) + bytes(vars_buf)


# ---------------------------------------------------------------------------
# Pure-Python XAR v1 archiver
# ---------------------------------------------------------------------------

def build_xar_archive(tree: dict[str, object], out_path: Path) -> Path:
    """Write a XAR v1 archive from a nested dict of {name: bytes | dict}."""
    heap = bytearray()
    file_id = 1

    # Always reserve checksum entry (SHA-1 of TOC XML) at heap offset 0..20
    toc_sha1_offset = 0
    heap.extend(b"\x00" * 20)

    def add_node(parent_el: ET.Element, name: str, val: object) -> None:
        nonlocal file_id
        fid = file_id
        file_id += 1
        f_el = ET.SubElement(parent_el, "file", id=str(fid))
        ET.SubElement(f_el, "name").text = name
        if isinstance(val, dict):
            ET.SubElement(f_el, "type").text = "directory"
            for child_name in sorted(val.keys()):
                add_node(f_el, child_name, val[child_name])
        elif isinstance(val, (bytes, bytearray)):
            raw = bytes(val)
            sha1_hex = hashlib.sha1(raw).hexdigest()
            offset = len(heap)
            heap.extend(raw)
            ET.SubElement(f_el, "type").text = "file"
            data_el = ET.SubElement(f_el, "data")
            ET.SubElement(data_el, "length").text = str(len(raw))
            ET.SubElement(data_el, "offset").text = str(offset)
            ET.SubElement(data_el, "size").text = str(len(raw))
            ET.SubElement(data_el, "encoding", style="application/octet-stream")
            ET.SubElement(data_el, "extracted-checksum", style="sha1").text = sha1_hex
            ET.SubElement(data_el, "archived-checksum", style="sha1").text = sha1_hex
        else:
            raise CrossMacOSError(f"Unsupported XAR entry type for {name!r}")

    xar_el = ET.Element("xar")
    toc_el = ET.SubElement(xar_el, "toc")
    ck_el = ET.SubElement(toc_el, "checksum", style="sha1")
    ET.SubElement(ck_el, "offset").text = str(toc_sha1_offset)
    ET.SubElement(ck_el, "size").text = "20"

    for top_name in sorted(tree.keys()):
        add_node(toc_el, top_name, tree[top_name])

    xml_bytes = b'<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(xar_el, encoding="utf-8") + b"\n"
    toc_comp = zlib.compress(xml_bytes, level=9)
    toc_digest = hashlib.sha1(toc_comp).digest()
    heap[0:20] = toc_digest

    hdr = struct.pack(">4sHHQQI", b"xar!", 28, 1, len(toc_comp), len(xml_bytes), 1)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("wb") as fh:
        fh.write(hdr)
        fh.write(toc_comp)
        fh.write(heap)
    return out_path


# ---------------------------------------------------------------------------
# High-level Flat .pkg builder
# ---------------------------------------------------------------------------

def create_flat_pkg(
    *,
    payload_root: Path,
    pkg_out_path: Path,
    bundle_id: str,
    version: str,
    title: str,
    install_location: str = "/Applications",
    scripts_dir: Path | None = None,
    arches: list[str] | None = None,
) -> Path:
    """Build an Apple Product Archive flat .pkg installer purely in Python."""
    if not payload_root.is_dir():
        raise CrossMacOSError(f"pkg payload root does not exist: {payload_root}")

    entries = _collect_payload_entries(payload_root)
    payload_gz = build_odc_cpio_gz(entries)
    bom_bytes = build_bom(entries)

    total_bytes = sum(e.size for e in entries if e.kind == "file")
    install_kbytes = max(1, (total_bytes + 1023) // 1024)
    num_files = len(entries)

    scripts_xml = ""
    scripts_gz: bytes | None = None
    if scripts_dir and scripts_dir.is_dir():
        script_entries = _collect_payload_entries(scripts_dir)
        scripts_gz = build_odc_cpio_gz(script_entries)
        tags: list[str] = []
        for hook in ("preinstall", "postinstall"):
            if (scripts_dir / hook).is_file():
                tags.append(f'    <{hook} file="./{hook}"/>')
        if tags:
            scripts_xml = "  <scripts>\n" + "\n".join(tags) + "\n  </scripts>\n"

    pkg_info_xml = (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        f'<pkg-info format-version="2" identifier="{xml_escape(bundle_id)}" '
        f'version="{xml_escape(version)}" install-location="{xml_escape(install_location)}" auth="root">\n'
        f'  <payload installKBytes="{install_kbytes}" numberOfFiles="{num_files}"/>\n'
        f"{scripts_xml}"
        "</pkg-info>\n"
    ).encode("utf-8")

    comp_dir_name = f"{bundle_id}.pkg"
    host_arches = ",".join(arches) if arches else "arm64,x86_64"
    distribution_xml = (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<installer-gui-script minSpecVersion="2">\n'
        f"  <title>{xml_escape(title)}</title>\n"
        f'  <options customize="never" require-scripts="false" hostArchitectures="{xml_escape(host_arches)}"/>\n'
        '  <domains enable_anywhere="false" enable_currentUserHome="false" enable_localSystem="true"/>\n'
        '  <choices-outline>\n'
        '    <line choice="default">\n'
        f'      <line choice="{xml_escape(bundle_id)}"/>\n'
        '    </line>\n'
        '  </choices-outline>\n'
        '  <choice id="default"/>\n'
        f'  <choice id="{xml_escape(bundle_id)}" visible="false">\n'
        f'    <pkg-ref id="{xml_escape(bundle_id)}"/>\n'
        '  </choice>\n'
        f'  <pkg-ref id="{xml_escape(bundle_id)}" version="{xml_escape(version)}" '
        f'installKBytes="{install_kbytes}" auth="root">#{xml_escape(comp_dir_name)}</pkg-ref>\n'
        '</installer-gui-script>\n'
    ).encode("utf-8")

    comp_files: dict[str, object] = {
        "Bom": bom_bytes,
        "PackageInfo": pkg_info_xml,
        "Payload": payload_gz,
    }
    if scripts_gz is not None:
        comp_files["Scripts"] = scripts_gz

    xar_tree: dict[str, object] = {
        "Distribution": distribution_xml,
        comp_dir_name: comp_files,
    }
    build_xar_archive(xar_tree, pkg_out_path)
    log(f"Created Flat .pkg {pkg_out_path.name} ({pkg_out_path.stat().st_size / 1048576:.2f} MiB, {num_files} entries)")
    return pkg_out_path
