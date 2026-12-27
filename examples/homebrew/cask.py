"""Render a simple DMG cask to stdout. Never access a tap or credentials."""

import argparse
import hashlib
from pathlib import Path
import re
from urllib.parse import urlsplit


def render(token, app, version, homepage, packages):
    if not re.fullmatch(r"[a-z0-9][a-z0-9+-]*", token) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 ._+-]*", app):
        raise ValueError("Invalid token or app name")
    if not re.fullmatch(r"[a-zA-Z0-9.+_-]+", version):
        raise ValueError("Invalid version")
    for url in [homepage, *(item[1] for item in packages.values())]:
        parsed = urlsplit(url)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username is not None or re.search(r'["\\#\s\x00-\x1f]', url):
            raise ValueError("Use plain HTTPS URLs without credentials")
    if set(packages) not in ({"universal"}, {"arm", "intel"}):
        raise ValueError("Supply --universal or both --arm and --intel")
    lines = [f'cask "{token}" do', f'  version "{version}"']
    for arch, (name, url) in packages.items():
        path = Path(name)
        if path.suffix.lower() != ".dmg" or not path.stat().st_size:
            raise ValueError("Expected a nonempty DMG")
        with path.open("rb") as fh:
            digest = hashlib.file_digest(fh, "sha256").hexdigest()
        indent = "  "
        if arch != "universal":
            lines.append(f"  on_{arch} do")
            indent = "    "
        lines.extend([f'{indent}sha256 "{digest}"', f'{indent}url "{url}"'])
        if arch != "universal":
            lines.append("  end")
    return "\n".join(lines + [f'  name "{app}"', f'  homepage "{homepage}"', f'  app "{app}.app"', "end"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("token", "app", "version", "homepage"):
        parser.add_argument(key)
    for key in ("universal", "arm", "intel"):
        parser.add_argument("--" + key, nargs=2, metavar=("DMG", "URL"))
    args = parser.parse_args()
    try:
        print(render(args.token, args.app, args.version, args.homepage,
                     {k: v for k, v in vars(args).items() if isinstance(v, list)}))
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
