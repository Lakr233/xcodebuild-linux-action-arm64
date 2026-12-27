"""Pure-Python HFS+ read-only filesystem image + UDIF (UDZO zlib-compressed) .dmg builder.

Builds genuine Apple HFS+ compressed UDIF .dmg disk images on any Linux/macOS host
with zero external binaries, zero root/mount privileges, and full symlink/POSIX mode support.
"""

from __future__ import annotations

import base64
import math
import os
import plistlib
import secrets
import stat
import struct
import time
import zlib
from dataclasses import dataclass, field
from pathlib import Path

from .common import CrossMacOSError, log

HFS_EPOCH_OFFSET = 2082844800  # Seconds from 1904-01-01 to 1970-01-01
BLOCK_SIZE = 4096
CATALOG_NODE_SIZE = 8192
EXTENTS_NODE_SIZE = 4096
SECTOR_SIZE = 512

# B-tree node kinds
BT_LEAF_NODE = 0xFF
BT_INDEX_NODE = 0x00
BT_HEADER_NODE = 0x01
BT_MAP_NODE = 0x02

# HFS+ catalog record types
REC_FOLDER = 0x0001
REC_FILE = 0x0002
REC_FOLDER_THREAD = 0x0003
REC_FILE_THREAD = 0x0004

# UDIF BLKX chunk types
BLKX_ZERO = 0x00000002
BLKX_RAW = 0x00000001
BLKX_ZLIB = 0x80000005
BLKX_COMMENT = 0x7FFFFFFE
BLKX_TERM = 0xFFFFFFFF

UDIF_CHUNK_SECTORS = 2048  # 1 MiB uncompressed per UDZO chunk


@dataclass
class _FsNode:
    cnid: int
    parent_cnid: int
    name: str
    kind: str  # "dir", "file", "symlink"
    mode: int
    mtime: int
    src_path: Path | None = None
    link_target: str | None = None
    size: int = 0
    start_block: int = 0
    block_count: int = 0
    children: list[_FsNode] = field(default_factory=list)


def _hfs_time(unix_ts: float | int) -> int:
    val = int(unix_ts) + HFS_EPOCH_OFFSET
    return max(0, min(val, 0xFFFFFFFF))


def _hfs_casefold_key(parent_cnid: int, name: str) -> tuple[int, tuple[int, ...]]:
    # HFS+ kHFSCaseFolding compares UTF-16BE code units case-insensitively.
    folded = name.lower().encode("utf-16-be")
    units = struct.unpack(f">{len(folded) // 2}H", folded)
    return (parent_cnid, units)


def _pack_catalog_key(parent_cnid: int, name: str) -> bytes:
    u16 = name.encode("utf-16-be")
    nchars = len(u16) // 2
    key_len = 4 + 2 + len(u16)
    return struct.pack(">HIH", key_len, parent_cnid, nchars) + u16


def _pack_fork_data(logical_size: int, clump_size: int, start_block: int, block_count: int) -> bytes:
    extents = bytearray(64)
    if block_count > 0:
        struct.pack_into(">II", extents, 0, start_block, block_count)
    return struct.pack(">QII", logical_size, clump_size, block_count) + bytes(extents)


def _pack_thread_record(rec_type: int, parent_cnid: int, name: str) -> bytes:
    u16 = name.encode("utf-16-be")
    nchars = len(u16) // 2
    return struct.pack(">HHIH", rec_type, 0, parent_cnid, nchars) + u16


def _pack_folder_record(node: _FsNode) -> bytes:
    # HFSPlusCatalogFolder = 88 bytes
    perms = struct.pack(">IIBBHI", 0, 0, 0, 0, stat.S_IFDIR | (node.mode & 0o7777), 0)
    return (
        struct.pack(
            ">HHIIIIIII",
            REC_FOLDER,
            0,
            len(node.children),
            node.cnid,
            node.mtime,
            node.mtime,
            node.mtime,
            node.mtime,
            0,
        )
        + perms
        + (b"\x00" * 16)  # userInfo
        + (b"\x00" * 16)  # finderInfo
        + struct.pack(">II", 0, 0)
    )


def _pack_file_record(node: _FsNode) -> bytes:
    # HFSPlusCatalogFile = 248 bytes
    if node.kind == "symlink":
        file_mode = stat.S_IFLNK | 0o777
        # Apple HFS+ symlink FinderInfo: type='slnk', creator='rhap'
        user_info = b"slnk" + b"rhap" + (b"\x00" * 8)
    else:
        file_mode = stat.S_IFREG | (node.mode & 0o7777)
        user_info = b"\x00" * 16
    perms = struct.pack(">IIBBHI", 0, 0, 0, 0, file_mode, 0)
    data_fork = _pack_fork_data(node.size, BLOCK_SIZE, node.start_block, node.block_count)
    rsrc_fork = _pack_fork_data(0, 0, 0, 0)
    return (
        struct.pack(
            ">HHIIIIIII",
            REC_FILE,
            0,
            0,
            node.cnid,
            node.mtime,
            node.mtime,
            node.mtime,
            node.mtime,
            0,
        )
        + perms
        + user_info
        + (b"\x00" * 16)  # finderInfo
        + struct.pack(">II", 0, 0)
        + data_fork
        + rsrc_fork
    )


def _pack_btree_node(kind: int, height: int, f_link: int, b_link: int, records: list[bytes], node_size: int) -> bytes:
    buf = bytearray(node_size)
    struct.pack_into(">IIBBH", buf, 0, f_link, b_link, kind, height, len(records))
    offsets: list[int] = []
    pos = 14
    for rec in records:
        offsets.append(pos)
        buf[pos : pos + len(rec)] = rec
        pos += len(rec)
        if pos & 1:
            pos += 1
    offsets.append(pos)  # free space offset
    for idx, off in enumerate(offsets):
        struct.pack_into(">H", buf, node_size - 2 * (idx + 1), off)
    return bytes(buf)


def _build_catalog_btree(records: list[tuple[tuple[int, tuple[int, ...]], bytes, bytes]]) -> bytes:
    """Build a multi-level HFS+ Catalog B-tree (nodeSize=8192) from (sort_key, key_bytes, data_bytes)."""
    records.sort(key=lambda r: r[0])

    # Pack leaf nodes (max payload per node = node_size - 14 - 2*(num_records + 1))
    leaf_groups: list[list[tuple[bytes, bytes]]] = []
    cur_group: list[tuple[bytes, bytes]] = []
    cur_used = 14 + 2  # header + free-space offset slot

    for _sk, key_b, data_b in records:
        rec = key_b + data_b
        rec_padded = len(rec) + (len(rec) & 1)
        if cur_group and (cur_used + rec_padded + 2 > CATALOG_NODE_SIZE):
            leaf_groups.append(cur_group)
            cur_group = []
            cur_used = 14 + 2
        if 14 + 2 + rec_padded + 2 > CATALOG_NODE_SIZE:
            raise CrossMacOSError("Catalog record exceeds HFS+ B-tree node size")
        cur_group.append((key_b, rec))
        cur_used += rec_padded + 2
    if cur_group:
        leaf_groups.append(cur_group)

    # Node 0 is always the Header Node; leaves start at node 1.
    # If there is >1 leaf node, build index level(s) right after the leaf nodes.
    leaf_node_ids = list(range(1, 1 + len(leaf_groups)))
    node_blobs: dict[int, bytes] = {}
    for idx, grp in enumerate(leaf_groups):
        nid = leaf_node_ids[idx]
        b_link = leaf_node_ids[idx - 1] if idx > 0 else 0
        f_link = leaf_node_ids[idx + 1] if idx + 1 < len(leaf_groups) else 0
        node_blobs[nid] = _pack_btree_node(
            BT_LEAF_NODE, 1, f_link, b_link, [rec for (_k, rec) in grp], CATALOG_NODE_SIZE
        )

    next_nid = 1 + len(leaf_groups)
    cur_level: list[tuple[bytes, int]] = [(grp[0][0], leaf_node_ids[i]) for i, grp in enumerate(leaf_groups)]
    height = 1

    while len(cur_level) > 1:
        height += 1
        idx_groups: list[list[tuple[bytes, bytes]]] = []
        grp_cur: list[tuple[bytes, bytes]] = []
        used = 14 + 2
        for first_key, child_nid in cur_level:
            rec = first_key + struct.pack(">I", child_nid)
            rec_padded = len(rec) + (len(rec) & 1)
            if grp_cur and (used + rec_padded + 2 > CATALOG_NODE_SIZE):
                idx_groups.append(grp_cur)
                grp_cur = []
                used = 14 + 2
            grp_cur.append((first_key, rec))
            used += rec_padded + 2
        if grp_cur:
            idx_groups.append(grp_cur)

        level_nids = list(range(next_nid, next_nid + len(idx_groups)))
        next_nid += len(idx_groups)
        for i, grp in enumerate(idx_groups):
            nid = level_nids[i]
            b_link = level_nids[i - 1] if i > 0 else 0
            f_link = level_nids[i + 1] if i + 1 < len(idx_groups) else 0
            node_blobs[nid] = _pack_btree_node(
                BT_INDEX_NODE, height, f_link, b_link, [rec for (_k, rec) in grp], CATALOG_NODE_SIZE
            )
        cur_level = [(grp[0][0], level_nids[i]) for i, grp in enumerate(idx_groups)]

    root_node = cur_level[0][1]
    total_nodes = next_nid

    # Header node map record size = remaining bytes in node 0:
    # 14 (descriptor) + 106 (BTHeaderRec) + 128 (userData) + mapLen + 8 (4 offsets) = node_size
    map_len = CATALOG_NODE_SIZE - 14 - 106 - 128 - 8
    if total_nodes > map_len * 8:
        raise CrossMacOSError(f"Catalog B-tree too large ({total_nodes} nodes exceeds single header map node)")

    header_rec = struct.pack(
        ">HIIIIHHIIHIBBI16I",
        height,                  # treeDepth
        root_node,               # rootNode
        len(records),            # leafRecords
        leaf_node_ids[0],        # firstLeafNode
        leaf_node_ids[-1],       # lastLeafNode
        CATALOG_NODE_SIZE,       # nodeSize
        516,                     # maxKeyLength
        total_nodes,             # totalNodes
        0,                       # freeNodes
        0,                       # reserved1
        CATALOG_NODE_SIZE * 4,   # clumpSize
        0,                       # btreeType (kHFSBTreeType)
        0xCF,                    # keyCompareType (kHFSCaseFolding)
        0x00000006,              # attributes (kBTBigKeysMask | kBTVariableIndexKeysMask)
        *([0] * 16),             # reserved3[16]
    )
    assert len(header_rec) == 106
    user_data = b"\x00" * 128
    bitmap = bytearray(map_len)
    for n in range(total_nodes):
        bitmap[n // 8] |= 1 << (7 - (n % 8))

    node_blobs[0] = _pack_btree_node(
        BT_HEADER_NODE, 0, 0, 0, [header_rec, user_data, bytes(bitmap)], CATALOG_NODE_SIZE
    )

    out = bytearray()
    for nid in range(total_nodes):
        out.extend(node_blobs[nid])
    return bytes(out)


def _build_empty_extents_btree() -> bytes:
    map_len = EXTENTS_NODE_SIZE - 14 - 106 - 128 - 8
    header_rec = struct.pack(
        ">HIIIIHHIIHIBBI16I",
        0, 0, 0, 0, 0,
        EXTENTS_NODE_SIZE,
        10,
        1, 0, 0,
        EXTENTS_NODE_SIZE,
        0, 0,
        0x00000002,  # kBTBigKeysMask
        *([0] * 16),
    )
    bitmap = bytearray(map_len)
    bitmap[0] = 0x80  # node 0 allocated
    return _pack_btree_node(BT_HEADER_NODE, 0, 0, 0, [header_rec, b"\x00" * 128, bytes(bitmap)], EXTENTS_NODE_SIZE)


def _scan_staging_tree(src_dir: Path, volume_name: str) -> tuple[_FsNode, list[_FsNode], int]:
    now_hfs = _hfs_time(time.time())
    root = _FsNode(cnid=2, parent_cnid=1, name=volume_name, kind="dir", mode=0o755, mtime=now_hfs)
    all_nodes: list[_FsNode] = [root]
    next_cnid = 16

    def walk_dir(host_dir: Path, parent: _FsNode) -> None:
        nonlocal next_cnid
        entries = sorted(os.scandir(host_dir), key=lambda e: e.name)
        for entry in entries:
            st = os.lstat(entry.path)
            mtime = _hfs_time(st.st_mtime)
            mode = stat.S_IMODE(st.st_mode)
            cnid = next_cnid
            next_cnid += 1
            if stat.S_ISLNK(st.st_mode):
                target = os.readlink(entry.path)
                target_bytes = target.encode("utf-8")
                node = _FsNode(
                    cnid=cnid,
                    parent_cnid=parent.cnid,
                    name=entry.name,
                    kind="symlink",
                    mode=0o777,
                    mtime=mtime,
                    link_target=target,
                    size=len(target_bytes),
                )
                parent.children.append(node)
                all_nodes.append(node)
            elif stat.S_ISDIR(st.st_mode):
                node = _FsNode(
                    cnid=cnid,
                    parent_cnid=parent.cnid,
                    name=entry.name,
                    kind="dir",
                    mode=mode or 0o755,
                    mtime=mtime,
                )
                parent.children.append(node)
                all_nodes.append(node)
                walk_dir(Path(entry.path), node)
            elif stat.S_ISREG(st.st_mode):
                node = _FsNode(
                    cnid=cnid,
                    parent_cnid=parent.cnid,
                    name=entry.name,
                    kind="file",
                    mode=mode or 0o644,
                    mtime=mtime,
                    src_path=Path(entry.path),
                    size=st.st_size,
                )
                parent.children.append(node)
                all_nodes.append(node)

    walk_dir(src_dir, root)
    return root, all_nodes, next_cnid


def build_hfsplus_image(src_dir: Path, volume_name: str, out_raw_path: Path) -> int:
    """Build a raw read-only HFS+ volume image from src_dir and return total byte size."""
    root, all_nodes, next_cnid = _scan_staging_tree(src_dir, volume_name)
    file_nodes = [n for n in all_nodes if n.kind in ("file", "symlink")]
    folder_nodes = [n for n in all_nodes if n.kind == "dir"]
    extents_bytes = _build_empty_extents_btree()
    extents_blocks = len(extents_bytes) // BLOCK_SIZE

    # First pass: estimate catalog size (build once with placeholder block offsets to get exact catalog block count)
    def make_catalog() -> bytes:
        recs: list[tuple[tuple[int, tuple[int, ...]], bytes, bytes]] = []
        for n in all_nodes:
            if n.kind == "dir":
                # Thread record AND folder record for every dir (including root CNID 2 with parentID=1)
                recs.append(
                    (
                        _hfs_casefold_key(n.cnid, ""),
                        _pack_catalog_key(n.cnid, ""),
                        _pack_thread_record(REC_FOLDER_THREAD, n.parent_cnid, n.name),
                    )
                )
                recs.append(
                    (
                        _hfs_casefold_key(n.parent_cnid, n.name),
                        _pack_catalog_key(n.parent_cnid, n.name),
                        _pack_folder_record(n),
                    )
                )
            else:
                recs.append(
                    (
                        _hfs_casefold_key(n.cnid, ""),
                        _pack_catalog_key(n.cnid, ""),
                        _pack_thread_record(REC_FILE_THREAD, n.parent_cnid, n.name),
                    )
                )
                recs.append(
                    (
                        _hfs_casefold_key(n.parent_cnid, n.name),
                        _pack_catalog_key(n.parent_cnid, n.name),
                        _pack_file_record(n),
                    )
                )
        return _build_catalog_btree(recs)

    catalog_placeholder = make_catalog()
    catalog_blocks = len(catalog_placeholder) // BLOCK_SIZE

    data_blocks_total = sum(math.ceil(n.size / BLOCK_SIZE) for n in file_nodes if n.size > 0)

    # Iteratively compute allocationFile blocks (converges in 1-2 steps)
    alloc_blocks = 1
    while True:
        # Layout: [block 0: hdr] [alloc] [extents] [catalog] [file data...] [8 free pad blocks] [last block: alt hdr]
        total_blocks = 1 + alloc_blocks + extents_blocks + catalog_blocks + data_blocks_total + 8 + 1
        needed_alloc_bytes = math.ceil(total_blocks / 8)
        needed_alloc_blocks = max(1, math.ceil(needed_alloc_bytes / BLOCK_SIZE))
        if needed_alloc_blocks == alloc_blocks:
            break
        alloc_blocks = needed_alloc_blocks

    alloc_start = 1
    extents_start = alloc_start + alloc_blocks
    catalog_start = extents_start + extents_blocks
    cur_block = catalog_start + catalog_blocks

    for n in file_nodes:
        if n.size > 0:
            cnt = math.ceil(n.size / BLOCK_SIZE)
            n.start_block = cur_block
            n.block_count = cnt
            cur_block += cnt
        else:
            n.start_block = 0
            n.block_count = 0

    used_end_block = cur_block
    free_blocks = (total_blocks - 1) - used_end_block

    # Rebuild catalog B-tree with final start_block / block_count values
    catalog_bytes = make_catalog()
    assert len(catalog_bytes) == catalog_blocks * BLOCK_SIZE

    # Build allocation bitmap (MSB-first per byte)
    alloc_bitmap = bytearray(alloc_blocks * BLOCK_SIZE)

    def mark_used(start: int, count: int) -> None:
        for b in range(start, start + count):
            alloc_bitmap[b // 8] |= 1 << (7 - (b % 8))

    mark_used(0, used_end_block)
    mark_used(total_blocks - 1, 1)  # Alternate volume header block

    now_hfs = _hfs_time(time.time())
    vol_header = (
        struct.pack(
            ">2sHI4sIIIIIIIIIIIIIIIQ",
            b"H+",                 # signature
            4,                     # version
            0x00000100,            # kHFSVolumeUnmountedBit
            b"10.0",               # lastMountedVersion
            0,                     # journalInfoBlock
            now_hfs,               # createDate
            now_hfs,               # modifyDate
            0,                     # backupDate
            now_hfs,               # checkedDate
            len(file_nodes),       # fileCount
            len(folder_nodes) - 1, # folderCount (excluding root)
            BLOCK_SIZE,            # blockSize
            total_blocks,          # totalBlocks
            free_blocks,           # freeBlocks
            used_end_block,        # nextAllocation
            65536,                 # rsrcClumpSize
            65536,                 # dataClumpSize
            next_cnid,             # nextCatalogID
            1,                     # writeCount
            1,                     # encodingsBitmap
        )
        + (b"\x00" * 32)  # finderInfo
        + _pack_fork_data(alloc_blocks * BLOCK_SIZE, BLOCK_SIZE, alloc_start, alloc_blocks)
        + _pack_fork_data(len(extents_bytes), BLOCK_SIZE, extents_start, extents_blocks)
        + _pack_fork_data(len(catalog_bytes), CATALOG_NODE_SIZE, catalog_start, catalog_blocks)
        + _pack_fork_data(0, 0, 0, 0)  # attributesFile
        + _pack_fork_data(0, 0, 0, 0)  # startupFile
    )
    assert len(vol_header) == 512

    out_raw_path.parent.mkdir(parents=True, exist_ok=True)
    with out_raw_path.open("wb") as fh:
        # Block 0: 1024 zero boot bytes + 512 volume header + 2560 zero padding
        fh.write(b"\x00" * 1024)
        fh.write(vol_header)
        fh.write(b"\x00" * (BLOCK_SIZE - 1536))
        # Allocation, Extents, Catalog
        fh.write(alloc_bitmap)
        fh.write(extents_bytes)
        fh.write(catalog_bytes)
        # File & symlink data blocks
        for n in file_nodes:
            if n.size == 0:
                continue
            if n.kind == "symlink":
                raw = (n.link_target or "").encode("utf-8")
                fh.write(raw)
                rem = (BLOCK_SIZE - (len(raw) % BLOCK_SIZE)) % BLOCK_SIZE
                if rem:
                    fh.write(b"\x00" * rem)
            elif n.src_path is not None:
                written = 0
                with n.src_path.open("rb") as src_fh:
                    while True:
                        buf = src_fh.read(1024 * 1024)
                        if not buf:
                            break
                        fh.write(buf)
                        written += len(buf)
                rem = (BLOCK_SIZE - (written % BLOCK_SIZE)) % BLOCK_SIZE
                if rem:
                    fh.write(b"\x00" * rem)
        # Free blocks padding
        if free_blocks > 0:
            fh.write(b"\x00" * (free_blocks * BLOCK_SIZE))
        # Final block: 3072 zeros + 512 Alternate Volume Header + 512 reserved zeros
        fh.write(b"\x00" * (BLOCK_SIZE - 1024))
        fh.write(vol_header)
        fh.write(b"\x00" * 512)

    total_size = total_blocks * BLOCK_SIZE
    assert out_raw_path.stat().st_size == total_size
    return total_size


def _make_udif_checksum(crc_value: int) -> bytes:
    # UDIFChecksum: type(I)=2 (CRC-32), size(I)=32 bits, data[32](I) = 136 bytes
    return struct.pack(">II", 2, 32) + struct.pack(">I", crc_value & 0xFFFFFFFF) + (b"\x00" * 124)


def _pack_mish_block(
    *,
    sector_start: int,
    sector_count: int,
    data_offset: int,
    block_descriptors: int,
    checksum_crc: int,
    chunks: list[tuple[int, int, int, int, int, int]],
) -> bytes:
    header = (
        struct.pack(
            ">4sIQQQII6I",
            b"mish",
            1,
            sector_start,
            sector_count,
            data_offset,
            UDIF_CHUNK_SECTORS + 8,
            block_descriptors,
            0, 0, 0, 0, 0, 0,
        )
        + _make_udif_checksum(checksum_crc)
        + struct.pack(">I", len(chunks))
    )
    assert len(header) == 204
    body = bytearray(header)
    for ctype, comment, sec_num, sec_cnt, comp_off, comp_len in chunks:
        body.extend(struct.pack(">IIQQQQ", ctype, comment, sec_num, sec_cnt, comp_off, comp_len))
    return bytes(body)


def _build_apm_sectors(total_sectors: int, hfs_start_sector: int, hfs_sectors: int, volume_name: str) -> bytes:
    """Create a minimal Apple Partition Map (DDM + APM + Apple_HFS partition table)."""
    # Sector 0: Driver Descriptor Map (ER)
    ddm = bytearray(SECTOR_SIZE)
    struct.pack_into(">2sHI", ddm, 0, b"ER", SECTOR_SIZE, total_sectors)

    def pm_entry(map_count: int, p_start: int, p_cnt: int, p_name: bytes, p_type: bytes) -> bytes:
        sec = bytearray(SECTOR_SIZE)
        struct.pack_into(
            ">2sHIII32s32sIII",
            sec,
            0,
            b"PM",
            0,
            map_count,
            p_start,
            p_cnt,
            p_name[:32].ljust(32, b"\x00"),
            p_type[:32].ljust(32, b"\x00"),
            0,
            p_cnt,
            0x00000033,  # valid | allocated | readable | writable
        )
        return bytes(sec)

    # 2 partition map entries: partition map itself (sectors 1..63) + Apple_HFS volume
    pm1 = pm_entry(2, 1, hfs_start_sector - 1, b"Apple", b"Apple_partition_map")
    pm2 = pm_entry(
        2,
        hfs_start_sector,
        hfs_sectors,
        volume_name.encode("ascii", errors="ignore") or b"Disk Image",
        b"Apple_HFS",
    )
    pad = b"\x00" * ((hfs_start_sector - 3) * SECTOR_SIZE)
    return bytes(ddm) + pm1 + pm2 + pad


def wrap_raw_image_to_udzo_dmg(
    raw_hfs_path: Path,
    dmg_out_path: Path,
    *,
    volume_name: str,
    zlib_level: int = 9,
) -> Path:
    """Wrap a raw HFS+ image into a compressed UDIF (UDZO) .dmg with Apple Partition Map."""
    hfs_size = raw_hfs_path.stat().st_size
    if hfs_size % SECTOR_SIZE != 0:
        raise CrossMacOSError("HFS+ image size must be sector-aligned")
    hfs_sectors = hfs_size // SECTOR_SIZE
    hfs_start_sector = 64  # Standard APM offset (sectors 0..63)
    total_sectors = hfs_start_sector + hfs_sectors

    apm_bytes = _build_apm_sectors(total_sectors, hfs_start_sector, hfs_sectors, volume_name)
    assert len(apm_bytes) == hfs_start_sector * SECTOR_SIZE

    dmg_out_path.parent.mkdir(parents=True, exist_ok=True)
    data_fork_crc = 0
    blkx_entries: list[dict[str, object]] = []
    blkx_crcs: list[int] = []

    with dmg_out_path.open("wb") as out_fh:
        # Partition 0: Driver Descriptor Map (sector 0)
        ddm_comp = zlib.compress(apm_bytes[:SECTOR_SIZE], level=zlib_level)
        ddm_off = out_fh.tell()
        out_fh.write(ddm_comp)
        data_fork_crc = zlib.crc32(ddm_comp, data_fork_crc)
        ddm_crc = zlib.crc32(apm_bytes[:SECTOR_SIZE]) & 0xFFFFFFFF
        blkx_crcs.append(ddm_crc)
        blkx_entries.append(
            {
                "Attributes": "0x0050",
                "CFName": "Driver Descriptor Map (DDM : 0)",
                "Data": _pack_mish_block(
                    sector_start=0,
                    sector_count=1,
                    data_offset=0,
                    block_descriptors=0,
                    checksum_crc=ddm_crc,
                    chunks=[
                        (BLKX_ZLIB, 0, 0, 1, ddm_off, len(ddm_comp)),
                        (BLKX_TERM, 0, 1, 0, 0, 0),
                    ],
                ),
                "ID": "-1",
                "Name": "Driver Descriptor Map (DDM : 0)",
            }
        )

        # Partition 1: Apple Partition Map (sectors 1..63)
        pm_raw = apm_bytes[SECTOR_SIZE:]
        pm_comp = zlib.compress(pm_raw, level=zlib_level)
        pm_off = out_fh.tell()
        out_fh.write(pm_comp)
        data_fork_crc = zlib.crc32(pm_comp, data_fork_crc)
        pm_crc = zlib.crc32(pm_raw) & 0xFFFFFFFF
        blkx_crcs.append(pm_crc)
        blkx_entries.append(
            {
                "Attributes": "0x0050",
                "CFName": "Apple (Apple_partition_map : 1)",
                "Data": _pack_mish_block(
                    sector_start=1,
                    sector_count=hfs_start_sector - 1,
                    data_offset=0,
                    block_descriptors=1,
                    checksum_crc=pm_crc,
                    chunks=[
                        (BLKX_ZLIB, 0, 0, hfs_start_sector - 1, pm_off, len(pm_comp)),
                        (BLKX_TERM, 0, hfs_start_sector - 1, 0, 0, 0),
                    ],
                ),
                "ID": "0",
                "Name": "Apple (Apple_partition_map : 1)",
            }
        )

        # Partition 2: Apple_HFS volume (sectors 64..total_sectors-1)
        hfs_chunks: list[tuple[int, int, int, int, int, int]] = []
        hfs_crc = 0
        sec_cursor = 0
        with raw_hfs_path.open("rb") as hfs_fh:
            while sec_cursor < hfs_sectors:
                n_sec = min(UDIF_CHUNK_SECTORS, hfs_sectors - sec_cursor)
                raw_chunk = hfs_fh.read(n_sec * SECTOR_SIZE)
                hfs_crc = zlib.crc32(raw_chunk, hfs_crc)
                if not any(raw_chunk):
                    hfs_chunks.append((BLKX_ZERO, 0, sec_cursor, n_sec, 0, 0))
                else:
                    comp = zlib.compress(raw_chunk, level=zlib_level)
                    off = out_fh.tell()
                    if len(comp) < len(raw_chunk):
                        out_fh.write(comp)
                        data_fork_crc = zlib.crc32(comp, data_fork_crc)
                        hfs_chunks.append((BLKX_ZLIB, 0, sec_cursor, n_sec, off, len(comp)))
                    else:
                        out_fh.write(raw_chunk)
                        data_fork_crc = zlib.crc32(raw_chunk, data_fork_crc)
                        hfs_chunks.append((BLKX_RAW, 0, sec_cursor, n_sec, off, len(raw_chunk)))
                sec_cursor += n_sec
        hfs_chunks.append((BLKX_TERM, 0, hfs_sectors, 0, 0, 0))
        hfs_crc &= 0xFFFFFFFF
        blkx_crcs.append(hfs_crc)
        blkx_entries.append(
            {
                "Attributes": "0x0050",
                "CFName": f"{volume_name} (Apple_HFS : 2)",
                "Data": _pack_mish_block(
                    sector_start=hfs_start_sector,
                    sector_count=hfs_sectors,
                    data_offset=0,
                    block_descriptors=2,
                    checksum_crc=hfs_crc,
                    chunks=hfs_chunks,
                ),
                "ID": "1",
                "Name": f"{volume_name} (Apple_HFS : 2)",
            }
        )

        data_fork_len = out_fh.tell()

        # Master checksum = CRC-32 of concatenated big-endian uint32 partition CRCs
        master_crc = zlib.crc32(b"".join(struct.pack(">I", c) for c in blkx_crcs)) & 0xFFFFFFFF

        plist_obj = {"resource-fork": {"blkx": blkx_entries}}
        xml_bytes = plistlib.dumps(plist_obj, fmt=plistlib.FMT_XML)
        xml_offset = out_fh.tell()
        out_fh.write(xml_bytes)
        xml_length = len(xml_bytes)

        # 512-byte koly trailer
        seg_id = secrets.token_bytes(16)
        koly = (
            struct.pack(
                ">4sIIIQQQQQII16s",
                b"koly",
                4,                # version
                512,              # headerSize
                1,                # flags (flattened)
                0,                # runningDataForkOffset
                0,                # dataForkOffset
                data_fork_len,    # dataForkLength
                0,                # rsrcForkOffset
                0,                # rsrcForkLength
                1,                # segmentNumber
                1,                # segmentCount
                seg_id,           # segmentID
            )
            + _make_udif_checksum(data_fork_crc & 0xFFFFFFFF)
            + struct.pack(">QQ", xml_offset, xml_length)
            + (b"\x00" * 120)
            + _make_udif_checksum(master_crc)
            + struct.pack(">IQIII", 1, total_sectors, 0, 0, 0)
        )
        assert len(koly) == 512
        out_fh.write(koly)

    return dmg_out_path


def create_udzo_dmg(
    staging_dir: Path,
    dmg_out_path: Path,
    *,
    volume_name: str,
    include_applications_symlink: bool = True,
) -> Path:
    """Create a compressed UDIF (UDZO) .dmg containing staging_dir contents."""
    import tempfile

    apps_link = staging_dir / "Applications"
    created_link = False
    if include_applications_symlink and not apps_link.exists() and not apps_link.is_symlink():
        os.symlink("/Applications", apps_link)
        created_link = True

    try:
        with tempfile.TemporaryDirectory(prefix="macos-dmg-raw-") as tmp:
            raw_hfs = Path(tmp) / "volume.hfs"
            raw_bytes = build_hfsplus_image(staging_dir, volume_name, raw_hfs)
            wrap_raw_image_to_udzo_dmg(raw_hfs, dmg_out_path, volume_name=volume_name)
            dmg_bytes = dmg_out_path.stat().st_size
            log(
                f"Created UDIF UDZO DMG {dmg_out_path.name}: "
                f"{dmg_bytes / 1048576:.2f} MiB (raw HFS+ {raw_bytes / 1048576:.2f} MiB)"
            )
            return dmg_out_path
    finally:
        if created_link and apps_link.is_symlink():
            apps_link.unlink()
