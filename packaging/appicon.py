"""Find the app icon for the desktop builds.

The packages reuse the web app's own icon instead of keeping a second copy
here. File names and folders in the static tree are free to change, so this
looks at the images themselves: the largest square PNG up to 512 px wins,
and "maskable" variants (padded for Android home screens) are used only if
there is nothing else.

    python packaging/appicon.py              # prints "<size> <path>"
    python packaging/appicon.py --icns OUT   # also writes a macOS .icns (needs Pillow)
"""
from __future__ import annotations

import argparse
import struct
import sys
from pathlib import Path

STATIC_DIR = Path(__file__).resolve().parent.parent / "src" / "nightcool" / "web" / "static"
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
# Larger than any desktop asks for; a bigger file is more likely a splash
# screen or a screenshot than an icon.
MAX_SIZE = 512


def png_size(path: Path) -> tuple[int, int] | None:
    """(width, height) from the PNG header, or None if it isn't a PNG."""
    with open(path, "rb") as f:
        head = f.read(24)
    if len(head) < 24 or head[:8] != PNG_SIGNATURE or head[12:16] != b"IHDR":
        return None
    width, height = struct.unpack(">II", head[16:24])
    return width, height


def find_icon(static_dir: Path = STATIC_DIR) -> tuple[Path, int] | None:
    """The best icon under `static_dir` as (path, size in px), or None."""
    best: tuple[tuple[bool, int], Path] | None = None
    for path in sorted(static_dir.rglob("*.png")):
        size = png_size(path)
        if size is None or size[0] != size[1] or size[0] > MAX_SIZE:
            continue
        rank = ("maskable" not in path.name.lower(), size[0])
        if best is None or rank > best[0]:
            best = (rank, path)
    if best is None:
        return None
    return best[1], best[0][1]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--icns", metavar="OUT", type=Path, help="also write a macOS .icns file")
    args = parser.parse_args()

    found = find_icon()
    if found is None:
        print(f"No square PNG icon found under {STATIC_DIR}", file=sys.stderr)
        return 1
    path, size = found
    if args.icns:
        from PIL import Image

        args.icns.parent.mkdir(parents=True, exist_ok=True)
        Image.open(path).convert("RGBA").save(args.icns, format="ICNS")
    print(f"{size} {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
