"""Compile the approved RGBA sprite sheet into dependency-free terminal pixels.

Run from the repository root with Python 3.10+:
    python scripts/build_mascot_sprite.py

The PNG stores the seven poses vertically in the order specified by STATES.
"""

import hashlib
import json
import struct
import zlib
from pathlib import Path

ASSETS = Path(__file__).resolve().parents[1] / "src/apsara_cli/shared/assets"
STATES = ("idle", "thinking", "working", "verifying", "waiting", "success", "error")
PALETTE = {
    "O": "#181c25", "G": "#fad88f", "H": "#c98e24",
    "B": "#6096fa", "I": "#f5f1e9", "P": "#f3b692", "D": "#090d15",
    "R": "#ed6755", "S": "#e28ea8", "V": "#49b482",
}


def rgba_pixels(data: bytes) -> tuple[int, int, list[bytearray]]:
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError("Expected a PNG")
    position, compressed = 8, bytearray()
    width = height = 0
    while position < len(data):
        length = int.from_bytes(data[position:position + 4], "big")
        kind = data[position + 4:position + 8]
        chunk = data[position + 8:position + 8 + length]
        if kind == b"IHDR":
            width, height, depth, color, compression, filtering, interlace = struct.unpack(
                ">IIBBBBB", chunk
            )
            if (depth, color, compression, filtering, interlace) != (8, 6, 0, 0, 0):
                raise ValueError("The approved asset must be a non-interlaced 8-bit RGBA PNG")
        elif kind == b"IDAT":
            compressed.extend(chunk)
        position += length + 12
    raw = zlib.decompress(compressed)
    stride = width * 4
    if len(raw) != height * (stride + 1):
        raise ValueError("Incomplete PNG pixels")
    rows, previous = [], bytearray(stride)
    for y in range(height):
        start = y * (stride + 1)
        kind = raw[start]
        row = bytearray(raw[start + 1:start + stride + 1])
        for x in range(stride):
            a = row[x - 4] if x >= 4 else 0
            b = previous[x]
            c = previous[x - 4] if x >= 4 else 0
            if kind == 4:
                p = a + b - c
                distances = (abs(p - a), abs(p - b), abs(p - c))
                prediction = (a, b, c)[distances.index(min(distances))]
            elif 0 <= kind <= 3:
                prediction = (0, a, b, (a + b) // 2)[kind]
            else:
                raise ValueError("Unknown PNG filter")
            row[x] = (row[x] + prediction) & 255
        rows.append(row)
        previous = row
    return width, height, rows


def main() -> None:
    source = "apsara.png"
    data = (ASSETS / source).read_bytes()
    width, sheet_height, rows = rgba_pixels(data)
    height, remainder = divmod(sheet_height, len(STATES))
    if remainder or height == 0:
        raise ValueError("Expected one equally sized frame per mascot state")
    colors = {key: tuple(bytes.fromhex(value[1:])) for key, value in PALETTE.items()}
    frames = {}
    for index, state in enumerate(STATES):
        grid = []
        for row in rows[index * height:(index + 1) * height]:
            cells = []
            for x in range(0, len(row), 4):
                r, g, b, alpha = row[x:x + 4]
                if alpha < 160:
                    cells.append(" ")
                else:
                    cells.append(min(colors, key=lambda key: sum(
                        (value - target) ** 2 for value, target in zip((r, g, b), colors[key])
                    )))
            grid.append("".join(cells))
        frames[state] = grid
    payload = {
        "source": source, "source_sha256": hashlib.sha256(data).hexdigest(),
        "width": width, "height": height, "palette": PALETTE,
        "pixels": frames.pop("idle"), "states": frames,
    }
    destination = ASSETS / "apsara.json"
    destination.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    print(f"Built {destination.name}: {len(STATES)} poses at {width} × {height} pixels")


if __name__ == "__main__":
    main()
