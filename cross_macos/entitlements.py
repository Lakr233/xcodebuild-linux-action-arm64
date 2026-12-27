"""Assert a plist subset against the XML entitlement slot of each Mach-O slice."""

import plistlib
import struct
from xml.parsers.expat import ExpatError

from .common import CrossMacOSError, log
from .macho import inspect_macho


def _read_slot(data):
    magic, length, count = struct.unpack_from(">III", data)
    if magic != 0xFADE0CC0 or length > len(data) or 12 + count * 8 > length:
        raise ValueError("invalid signature header")
    for i in range(count):
        slot, offset = struct.unpack_from(">II", data, 12 + i * 8)
        if slot != 5:
            continue
        if not 12 + count * 8 <= offset <= length - 8:
            raise ValueError("invalid entitlement offset")
        kind, size = struct.unpack_from(">II", data, offset)
        if kind != 0xFADE7171 or size < 8 or offset + size > length:
            raise ValueError("invalid entitlement blob")
        return plistlib.loads(data[offset + 8:offset + size])
    raise ValueError("no XML entitlement slot")


def check_entitlements(binary, expected_path):
    try:
        with open(expected_path, "rb") as src:
            expected = plistlib.load(src)
        if not isinstance(expected, dict) or not expected:
            raise ValueError("expected a nonempty plist dictionary")
        with binary.open("rb") as fh:
            for sl in inspect_macho(binary).slices:
                if not sl.code_sig_within_bounds:
                    raise ValueError(f"{sl.arch}: missing or invalid signature")
                fh.seek(sl.offset + sl.code_sig_off)
                actual = _read_slot(fh.read(sl.code_sig_size))
                if not isinstance(actual, dict):
                    raise ValueError("invalid entitlement dictionary")
                for key, value in expected.items():
                    if key not in actual or plistlib.dumps(actual[key]) != plistlib.dumps(value):
                        raise ValueError(f"{sl.arch}: missing or mismatched entitlement {key}")
    except (OSError, ValueError, struct.error, plistlib.InvalidFileException, ExpatError) as exc:
        raise CrossMacOSError(f"Entitlement check failed: {exc}") from exc
    log(f"Checked embedded entitlements in {binary.name}")
