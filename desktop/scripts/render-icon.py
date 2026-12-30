"""Render desktop/build/icon.png from src/myhand/web/favicon.svg using only stdlib.

The SVG is a rounded rectangle plus an "M" polygon; rasterising it directly keeps
the packaging toolchain free of image libraries and network downloads.
"""

from __future__ import annotations

import struct
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SIZE = 1024
SCALE = SIZE / 64.0
BG = (0x1E, 0x24, 0x30, 0xFF)
FG = (0x7D, 0xD3, 0xFC, 0xFF)
RADIUS = 14 * SCALE
POLY = [
    (14, 46), (14, 18), (21, 18), (32, 33), (43, 18), (50, 18),
    (50, 46), (43, 46), (43, 29), (32, 43), (21, 29), (21, 46),
]
POLY = [(x * SCALE, y * SCALE) for x, y in POLY]


def inside_rounded(x: float, y: float) -> bool:
    if not (0 <= x < SIZE and 0 <= y < SIZE):
        return False
    cx = min(max(x, RADIUS), SIZE - RADIUS)
    cy = min(max(y, RADIUS), SIZE - RADIUS)
    return (x - cx) ** 2 + (y - cy) ** 2 <= RADIUS ** 2 or (
        RADIUS <= x <= SIZE - RADIUS or RADIUS <= y <= SIZE - RADIUS
    )


def inside_poly(x: float, y: float, poly: list[tuple[float, float]]) -> bool:
    hit = False
    j = len(poly) - 1
    for i, (xi, yi) in enumerate(poly):
        xj, yj = poly[j]
        if (yi > y) != (yj > y) and x < (xj - xi) * (y - yi) / (yj - yi) + xi:
            hit = not hit
        j = i
    return hit


def chunk(tag: bytes, data: bytes) -> bytes:
    return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)


def main() -> None:
    rows = bytearray()
    for py in range(SIZE):
        rows.append(0)  # PNG filter type 0
        y = py + 0.5
        for px in range(SIZE):
            x = px + 0.5
            if inside_rounded(x, y):
                color = FG if inside_poly(x, y, POLY) else BG
            else:
                color = (0, 0, 0, 0)
            rows.extend(color)
    header = struct.pack(">IIBBBBB", SIZE, SIZE, 8, 6, 0, 0, 0)
    png = (b"\x89PNG\r\n\x1a\n"
           + chunk(b"IHDR", header)
           + chunk(b"IDAT", zlib.compress(bytes(rows), 9))
           + chunk(b"IEND", b""))
    target = ROOT / "desktop" / "build" / "icon.png"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(png)
    print("Rendered", target)


if __name__ == "__main__":
    main()
