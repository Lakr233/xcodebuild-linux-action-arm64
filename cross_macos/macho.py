"""Pure-Python Mach-O and static archive inspector."""

from __future__ import annotations

import struct
from dataclasses import dataclass, field
from pathlib import Path

MH_MAGIC = 0xFEEDFACE
MH_CIGAM = 0xCEFAEDFE
MH_MAGIC_64 = 0xFEEDFACF
MH_CIGAM_64 = 0xCFFAEDFE
FAT_MAGIC = 0xCAFEBABE
FAT_CIGAM = 0xBEBAFECA
FAT_MAGIC_64 = 0xCAFEBABF
FAT_CIGAM_64 = 0xBFBAFECA

ALL_MACHO_MAGICS = {
    MH_MAGIC,
    MH_CIGAM,
    MH_MAGIC_64,
    MH_CIGAM_64,
    FAT_MAGIC,
    FAT_CIGAM,
    FAT_MAGIC_64,
    FAT_CIGAM_64,
}

CPU_TYPE_X86 = 0x00000007
CPU_TYPE_X86_64 = 0x01000007
CPU_TYPE_ARM = 0x0000000C
CPU_TYPE_ARM64 = 0x0100000C
CPU_TYPE_ARM64_32 = 0x0200000C

CPU_TYPE_NAMES = {
    CPU_TYPE_X86: "i386",
    CPU_TYPE_X86_64: "x86_64",
    CPU_TYPE_ARM: "arm",
    CPU_TYPE_ARM64: "arm64",
    CPU_TYPE_ARM64_32: "arm64_32",
}

MH_OBJECT = 1
MH_EXECUTE = 2
MH_DYLIB = 6
MH_BUNDLE = 8
MH_DSYM = 10

FILETYPE_NAMES = {
    MH_OBJECT: "MH_OBJECT",
    MH_EXECUTE: "MH_EXECUTE",
    MH_DYLIB: "MH_DYLIB",
    MH_BUNDLE: "MH_BUNDLE",
    MH_DSYM: "MH_DSYM",
}

LC_SEGMENT = 0x1
LC_LOAD_DYLIB = 0xC
LC_ID_DYLIB = 0xD
LC_SEGMENT_64 = 0x19
LC_UUID = 0x1B
LC_CODE_SIGNATURE = 0x1D
LC_VERSION_MIN_MACOSX = 0x24
LC_VERSION_MIN_IPHONEOS = 0x25
LC_BUILD_VERSION = 0x32
LC_RPATH = 0x8000001C

PLATFORM_NAMES = {
    1: "macos",
    2: "ios",
    3: "tvos",
    4: "watchos",
    5: "bridgeos",
    6: "maccatalyst",
    7: "ios-simulator",
    8: "tvos-simulator",
    9: "watchos-simulator",
    10: "driverkit",
    11: "xros",
    12: "xros-simulator",
}

AR_MAGIC = b"!<arch>\n"


@dataclass
class SegmentInfo:
    name: str
    fileoff: int
    filesize: int


@dataclass
class MachOSlice:
    offset: int
    size: int
    arch: str
    cputype: int
    cpusubtype: int
    filetype: int
    segments: list[SegmentInfo] = field(default_factory=list)
    has_code_signature: bool = False
    code_sig_off: int = 0
    code_sig_size: int = 0
    platform: str | None = None
    minos: str | None = None
    sdk: str | None = None
    install_name: str | None = None
    dylibs: list[str] = field(default_factory=list)
    rpaths: list[str] = field(default_factory=list)

    @property
    def filetype_name(self) -> str:
        return FILETYPE_NAMES.get(self.filetype, f"0x{self.filetype:x}")

    @property
    def linkedit_is_last(self) -> bool:
        nonzero = [s for s in self.segments if s.filesize > 0]
        if not nonzero:
            return False
        last = max(nonzero, key=lambda s: (s.fileoff + s.filesize, s.fileoff))
        return last.name == "__LINKEDIT"

    @property
    def code_sig_within_bounds(self) -> bool:
        if not self.has_code_signature or self.code_sig_size == 0:
            return False
        return self.code_sig_off >= 0 and (self.code_sig_off + self.code_sig_size) <= self.size


@dataclass
class MachOInfo:
    path: Path
    is_fat: bool
    slices: list[MachOSlice]

    @property
    def arches(self) -> list[str]:
        return [s.arch for s in self.slices]


def _decode_packed_version(word: int) -> str:
    major = (word >> 16) & 0xFFFF
    minor = (word >> 8) & 0xFF
    patch = word & 0xFF
    return f"{major}.{minor}.{patch}" if patch else f"{major}.{minor}"


def _read_cstr(buf: bytes, start: int) -> str:
    if start < 0 or start >= len(buf):
        return ""
    end = buf.find(b"\x00", start)
    if end == -1:
        end = len(buf)
    return buf[start:end].decode("utf-8", errors="replace")


def is_macho_file(path: str | Path) -> bool:
    p = Path(path)
    if not p.is_file() or p.is_symlink():
        return False
    try:
        with p.open("rb") as fh:
            hdr = fh.read(4)
    except OSError:
        return False
    if len(hdr) < 4:
        return False
    magic_be = struct.unpack(">I", hdr)[0]
    magic_le = struct.unpack("<I", hdr)[0]
    return magic_be in ALL_MACHO_MAGICS or magic_le in ALL_MACHO_MAGICS


def is_ar_archive(path: str | Path) -> bool:
    p = Path(path)
    if not p.is_file():
        return False
    try:
        with p.open("rb") as fh:
            return fh.read(len(AR_MAGIC)) == AR_MAGIC
    except OSError:
        return False


def _parse_thin_slice(fh, slice_off: int, slice_size: int) -> MachOSlice:
    fh.seek(slice_off)
    raw_magic = fh.read(4)
    if len(raw_magic) < 4:
        raise ValueError("Truncated Mach-O header")
    magic_le = struct.unpack("<I", raw_magic)[0]
    if magic_le == MH_MAGIC_64:
        endian, is64 = "<", True
    elif magic_le == MH_CIGAM_64:
        endian, is64 = ">", True
    elif magic_le == MH_MAGIC:
        endian, is64 = "<", False
    elif magic_le == MH_CIGAM:
        endian, is64 = ">", False
    else:
        raise ValueError(f"Not a Mach-O slice at offset {slice_off}: 0x{magic_le:08x}")

    hdr_fmt = f"{endian}IIIIIII" if is64 else f"{endian}IIIIII"
    hdr_rest = fh.read(struct.calcsize(hdr_fmt))
    fields = struct.unpack(hdr_fmt, hdr_rest)
    cputype, cpusubtype, filetype, ncmds, sizeofcmds, _flags = fields[:6]

    arch = CPU_TYPE_NAMES.get(cputype, f"cpu_{cputype:#x}")
    sl = MachOSlice(
        offset=slice_off,
        size=slice_size,
        arch=arch,
        cputype=cputype,
        cpusubtype=cpusubtype,
        filetype=filetype,
    )

    cmds_blob = fh.read(sizeofcmds)
    pos = 0
    for _ in range(ncmds):
        if pos + 8 > len(cmds_blob):
            break
        cmd, cmdsize = struct.unpack_from(f"{endian}II", cmds_blob, pos)
        if cmdsize < 8 or pos + cmdsize > len(cmds_blob):
            break
        body = cmds_blob[pos : pos + cmdsize]
        if cmd == LC_SEGMENT_64 and len(body) >= 56:
            segname = body[8:24].split(b"\x00", 1)[0].decode("ascii", errors="replace")
            fileoff, filesize = struct.unpack_from(f"{endian}QQ", body, 40)
            sl.segments.append(SegmentInfo(segname, fileoff, filesize))
        elif cmd == LC_SEGMENT and len(body) >= 40:
            segname = body[8:24].split(b"\x00", 1)[0].decode("ascii", errors="replace")
            fileoff, filesize = struct.unpack_from(f"{endian}II", body, 32)
            sl.segments.append(SegmentInfo(segname, fileoff, filesize))
        elif cmd == LC_CODE_SIGNATURE and len(body) >= 16:
            dataoff, datasize = struct.unpack_from(f"{endian}II", body, 8)
            sl.has_code_signature = True
            sl.code_sig_off = dataoff
            sl.code_sig_size = datasize
        elif cmd == LC_BUILD_VERSION and len(body) >= 24:
            plat_id, minos, sdk, _ntools = struct.unpack_from(f"{endian}IIII", body, 8)
            sl.platform = PLATFORM_NAMES.get(plat_id, f"platform_{plat_id}")
            sl.minos = _decode_packed_version(minos)
            sl.sdk = _decode_packed_version(sdk)
        elif cmd == LC_VERSION_MIN_MACOSX and len(body) >= 16:
            ver, sdk = struct.unpack_from(f"{endian}II", body, 8)
            sl.platform = sl.platform or "macos"
            sl.minos = sl.minos or _decode_packed_version(ver)
            sl.sdk = sl.sdk or _decode_packed_version(sdk)
        elif cmd == LC_VERSION_MIN_IPHONEOS and len(body) >= 16:
            ver, sdk = struct.unpack_from(f"{endian}II", body, 8)
            sl.platform = sl.platform or "ios"
            sl.minos = sl.minos or _decode_packed_version(ver)
            sl.sdk = sl.sdk or _decode_packed_version(sdk)
        elif cmd in (LC_LOAD_DYLIB, LC_ID_DYLIB) and len(body) >= 24:
            str_off = struct.unpack_from(f"{endian}I", body, 8)[0]
            name = _read_cstr(body, str_off)
            if cmd == LC_ID_DYLIB:
                sl.install_name = name
            else:
                sl.dylibs.append(name)
        elif cmd == LC_RPATH and len(body) >= 12:
            str_off = struct.unpack_from(f"{endian}I", body, 8)[0]
            sl.rpaths.append(_read_cstr(body, str_off))
        pos += cmdsize
    return sl


def _parse_fat_entries(fh) -> list[tuple[int, int, int]]:
    fh.seek(0)
    magic, nfat = struct.unpack(">II", fh.read(8))
    entries: list[tuple[int, int, int]] = []
    if magic == FAT_MAGIC:
        for _ in range(nfat):
            cputype, _cpusub, offset, size, _align = struct.unpack(">IIIII", fh.read(20))
            entries.append((cputype, offset, size))
    elif magic == FAT_MAGIC_64:
        for _ in range(nfat):
            cputype, _cpusub, offset, size, _align, _res = struct.unpack(">IIQQII", fh.read(32))
            entries.append((cputype, offset, size))
    return entries


def inspect_macho(path: str | Path) -> MachOInfo:
    p = Path(path)
    file_size = p.stat().st_size
    with p.open("rb") as fh:
        hdr = fh.read(4)
        if len(hdr) < 4:
            raise ValueError(f"{p}: file too small to be Mach-O")
        magic_be = struct.unpack(">I", hdr)[0]
        if magic_be in (FAT_MAGIC, FAT_MAGIC_64):
            entries = _parse_fat_entries(fh)
            slices = [_parse_thin_slice(fh, off, sz) for (_cpu, off, sz) in entries]
            return MachOInfo(path=p, is_fat=True, slices=slices)
        sl = _parse_thin_slice(fh, 0, file_size)
        return MachOInfo(path=p, is_fat=False, slices=[sl])


def _ar_member_arches(fh, start: int, end: int) -> set[str]:
    arches: set[str] = set()
    fh.seek(start)
    if fh.read(len(AR_MAGIC)) != AR_MAGIC:
        return arches
    pos = start + len(AR_MAGIC)
    while pos + 60 <= end:
        fh.seek(pos)
        hdr = fh.read(60)
        if len(hdr) < 60 or hdr[58:60] != b"`\n":
            break
        name_field = hdr[0:16].decode("ascii", errors="replace").strip()
        size = int(hdr[48:58].decode("ascii", errors="replace").strip() or "0")
        data_off = pos + 60
        member_off = data_off
        if name_field.startswith("#1/"):
            ext_len = int(name_field[3:])
            member_off = data_off + ext_len
        if member_off + 8 <= end:
            fh.seek(member_off)
            head = fh.read(8)
            if len(head) == 8:
                magic_le = struct.unpack("<I", head[:4])[0]
                if magic_le in (MH_MAGIC_64, MH_MAGIC):
                    cputype = struct.unpack("<I", head[4:8])[0]
                    arches.add(CPU_TYPE_NAMES.get(cputype, f"cpu_{cputype:#x}"))
                    break
        pos = data_off + size + (size & 1)
    return arches


def inspect_archive_arches(path: str | Path) -> set[str]:
    """Return set of Mach-O architectures inside a thin or universal static archive (.a)."""
    p = Path(path)
    size = p.stat().st_size
    with p.open("rb") as fh:
        head = fh.read(8)
        if len(head) < 4:
            return set()
        magic_be = struct.unpack(">I", head[:4])[0]
        if magic_be in (FAT_MAGIC, FAT_MAGIC_64):
            entries = _parse_fat_entries(fh)
            arches: set[str] = set()
            for cputype, off, sz in entries:
                if cputype in CPU_TYPE_NAMES:
                    arches.add(CPU_TYPE_NAMES[cputype])
                else:
                    arches.update(_ar_member_arches(fh, off, off + sz))
            return arches
        if head == AR_MAGIC:
            return _ar_member_arches(fh, 0, size)
    return set()
