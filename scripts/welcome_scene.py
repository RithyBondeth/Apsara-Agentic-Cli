"""Render the welcome banner: Apsara before Angkor Wat at golden hour.

Everything is composed at 8x16 pixels per terminal cell, so proportions are
true, then each cell is matched to the block character that fits it best.
Used by ``build_cli_assets.py``; needs Pillow and numpy, never at runtime.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
from PIL import Image, ImageFilter

BRAND = Path(__file__).resolve().parents[1] / "design/brand"
PHOTO = BRAND / "angkor-wat-reflection.jpg"
CELL_W, CELL_H = 8, 16
LUMA = np.array([0.30, 0.59, 0.11])
# Cell shapes, indexed by one base-36 digit. MUST match banner._GLYPHS.
GLYPHS = " ▘▝▀▖▌▞▛▗▚▐▜▄▙▟█▁▂▃▅▆▇▏▎▍▋▊▉"
DIGITS = "0123456789abcdefghijklmnopqrstuvwxyz"

# name: columns, rows, photo left / span / top, sash loops, pixels per mascot
# pixel, right margin, first mascot row. 8 keeps her pixels on the cell grid.
TIERS = {
    "angkor_xl": (104, 14, 0, 2048, 74, True, 5.4, 12, 0),
    "angkor_l": (84, 14, 150, 1760, 74, True, 5.4, 8, 0),
    "angkor_m": (68, 12, 330, 1500, 74, False, 4.6, 16, 0),
    "angkor_s": (56, 11, 420, 1420, 74, False, 4.4, 12, 0),
}


def lerp(a, b, t):
    return a + (b - a) * t


def smoothstep(x, start, end):
    t = np.clip((x - start) / (end - start), 0, 1)
    return t * t * (3 - 2 * t)


def ramp(t, stops):
    """Map a 0..1 field through colour stops."""
    at = [stop for stop, _ in stops]
    return np.dstack([np.interp(t, at, [color[c] for _, color in stops]) for c in range(3)])


def blur(field, radius):
    """Gaussian blur of a 0..1 mask or a 0..255 RGB array."""
    scale = 255 if field.ndim == 2 else 1
    image = Image.fromarray(np.clip(field * scale, 0, 255).astype(np.uint8))
    return np.asarray(image.filter(ImageFilter.GaussianBlur(radius))).astype(float) / scale


# ── Fitting pixels to block characters ───────────────────────────────────────


def _glyph_masks() -> list[tuple[int, np.ndarray]]:
    masks = []
    for bits in range(1, 16):
        mask = np.zeros((CELL_H, CELL_W), bool)
        for i, (y, x) in enumerate(((0, 0), (0, 4), (8, 0), (8, 4))):
            if bits >> i & 1:
                mask[y:y + 8, x:x + 4] = True
        masks.append(mask)
    for eighths in (1, 2, 3, 5, 6, 7):
        mask = np.zeros((CELL_H, CELL_W), bool)
        mask[CELL_H - 2 * eighths:] = True
        masks.append(mask)
    for eighths in (1, 2, 3, 5, 6, 7):
        mask = np.zeros((CELL_H, CELL_W), bool)
        mask[:, :eighths] = True
        masks.append(mask)
    return list(enumerate(masks, start=1))


def encode(image: np.ndarray) -> list[str]:
    """Rows of 13-character cells: glyph digit, foreground, background."""
    rows, cols = image.shape[0] // CELL_H, image.shape[1] // CELL_W
    weight = np.sqrt(LUMA)
    cells = image.reshape(rows, CELL_H, cols, CELL_W, 3).transpose(0, 2, 1, 3, 4)
    cells = cells.reshape(rows, cols, CELL_H * CELL_W, 3) * weight
    total = cells.sum(2)
    best = np.full((rows, cols), -np.inf)
    index = np.zeros((rows, cols), int)
    fg, bg = np.zeros((rows, cols, 3)), np.zeros((rows, cols, 3))
    for glyph, mask in _glyph_masks():
        flat = mask.reshape(-1)
        on, off = flat.sum(), (~flat).sum()
        inside = cells[:, :, flat].sum(2)
        outside = total - inside
        # Least squared error means most energy explained by the two averages.
        score = (inside ** 2).sum(2) / on + ((outside ** 2).sum(2) / off if off else 0)
        better = score > best + 1e-6
        best = np.where(better, score, best)
        index[better] = glyph
        fg[better] = (inside / on)[better]
        bg[better] = (outside / off if off else inside / on)[better]
    fg, bg = (np.clip(np.rint(c / weight), 0, 255).astype(np.uint8) for c in (fg, bg))
    return [
        "".join(DIGITS[index[y, x]] + bytes(fg[y, x]).hex() + bytes(bg[y, x]).hex() for x in range(cols))
        for y in range(rows)
    ]


# ── The mascot ───────────────────────────────────────────────────────────────


def native_sprite() -> np.ndarray:
    """The mascot at one array element per drawn pixel (46 x 76 RGBA).

    The 1024px artwork is drawn on a 10.24px grid; sampling cell centres
    recovers it exactly instead of blurring it.
    """
    (path,) = BRAND.rglob("*(mascot-light.jpg).jpeg")
    art = np.asarray(Image.open(path).convert("RGB")).astype(float)
    pitch, origin = 10.24, 10.25
    count = int((1022 - origin) / pitch)
    grid = np.zeros((count, count, 3))
    for j in range(count):
        for i in range(count):
            x, y = origin + i * pitch, origin + j * pitch
            patch = art[int(y + 3.07):int(y + 7.17) + 1, int(x + 3.07):int(x + 7.17) + 1]
            grid[j, i] = np.median(patch.reshape(-1, 3), axis=0)
    paper = np.median(grid[:3].reshape(-1, 3), axis=0)
    solid = np.abs(grid - paper).max(2) >= 26
    ys, xs = np.where(solid)
    window = slice(ys.min(), ys.max() + 1), slice(xs.min(), xs.max() + 1)
    sprite = np.dstack([grid, solid * 255]).astype(np.uint8)[window]

    # The crown tip straddles the grid, and white jasmine reads as paper.
    sprite[0] = 0
    sprite[0, 22:24] = (20, 24, 38, 255)
    sprite[1:3, 22] = (250, 205, 110, 255)
    sprite[1:3, 23] = (214, 150, 70, 255)
    for y, x in ((22, 32), (26, 32), (27, 32), (28, 31), (28, 33), (29, 32)):
        if not sprite[y, x, 3]:
            sprite[y, x] = (238, 240, 250, 255)
    return sprite


def scale2x(a: np.ndarray) -> np.ndarray:
    """EPX: double the resolution, turning pixel stairs into smooth contours."""
    padded = np.pad(a, ((1, 1), (1, 1), (0, 0)), mode="edge")
    up, down = padded[:-2, 1:-1], padded[2:, 1:-1]
    left, right = padded[1:-1, :-2], padded[1:-1, 2:]

    def same(p, q):
        return (np.abs(p.astype(int) - q).max(2) < 14)[..., None]

    corner = ~same(up, down) & ~same(left, right)
    out = np.zeros((a.shape[0] * 2, a.shape[1] * 2, a.shape[2]), a.dtype)
    out[0::2, 0::2] = np.where(corner & same(left, up), left, a)
    out[0::2, 1::2] = np.where(corner & same(up, right), right, a)
    out[1::2, 0::2] = np.where(corner & same(left, down), left, a)
    out[1::2, 1::2] = np.where(corner & same(down, right), right, a)
    return out


def lit_sprite(mode: str, rows: int, scale: float, first_row: int, loops: bool) -> Image.Image:
    """The mascot's upper body, smoothed and lit by the sunset at upper left."""
    pixels = native_sprite()
    left, right = (0, 46) if loops else (11, 36)
    if not loops:
        pixels[18:36, :12] = 0
        pixels[18:27, 34:] = 0
        pixels[36:, :12] = 0
        sash = pixels[20:26, 12:13]
        sash[sash[..., 2] > sash[..., 0]] = 0
    pixels = pixels[first_row:first_row + rows, left:right]
    for _ in range(3):
        pixels = scale2x(pixels)

    rgb, alpha = pixels[..., :3].astype(float), (pixels[..., 3] > 0).astype(float)
    line = (rgb.max(2) < 62) & (alpha > 0)
    fill = ((alpha > 0) & ~line).astype(float)
    line3 = line[..., None]

    # Turn flat fills into painted gradients without bleeding across line art.
    reach = blur(fill, 3.2) + 1e-3
    soft = np.dstack([blur(fill * rgb[..., c] / 255, 3.2) * 255 / reach for c in range(3)])
    rgb = np.where(line3, rgb, lerp(rgb, np.clip(soft, 0, 255), 0.55))

    # Rounded form from a soft height field, then a sheen on the gold.
    height = blur(alpha, 14) * 0.6 + blur(fill, 5) * 0.4
    dy, dx = np.gradient(height)
    light = np.clip((dx * 0.75 + dy * 0.65) * 26, -1, 1)[..., None]
    rgb = np.where(line3, rgb, rgb * (1 + 0.24 * light) + np.clip(light, 0, 1) * np.array([26, 16, 4]))
    gold = (rgb[..., 0] > rgb[..., 2] + 70) & ~line
    rgb += (smoothstep(rgb @ LUMA, 190, 225) * gold * 26)[..., None]
    rgb = np.where(line3, np.array([34, 22, 30]) if mode == "dark" else np.array([52, 34, 30]), rgb)
    for eye_x in (18.5, 27.0):  # a catch-light in each eye
        y, x = (28 - first_row) * 8, int((eye_x - left) * 8)
        rgb[y:y + 8, x:x + 4] = (236, 232, 244)

    image = Image.fromarray(np.dstack([np.clip(rgb, 0, 255), alpha * 255]).astype(np.uint8), "RGBA")
    if scale != 8:
        size = round(image.width * scale / 8 / 4) * 4, round(image.height * scale / 8)
        image = image.convert("RGBa").resize(size, Image.Resampling.LANCZOS).convert("RGBA")
    return image


# ── The scene ────────────────────────────────────────────────────────────────

GRADES = {
    "dark": {
        "sky": [(0, (38, 34, 74)), (0.3, (92, 56, 104)), (0.58, (188, 92, 96)), (0.8, (240, 146, 88)), (1, (255, 196, 112))],
        "sun": (255, 214, 140), "sun_strength": 0.55,
        "stone": [(0, (12, 10, 24)), (0.28, (42, 29, 50)), (0.5, (94, 60, 70)), (0.72, (178, 112, 84)), (0.88, (236, 170, 108)), (1, (255, 220, 156))],
        "leaf": [(0, (12, 16, 26)), (0.4, (38, 54, 46)), (0.75, (112, 116, 62)), (1, (226, 196, 104))],
        "tone": (0.16, 0.60, 1.05),
        "haze": (250, 176, 112),
        "shade": (26, 20, 44), "shade_strength": 0.42,
        "rim": (255, 200, 124), "rim_strength": 0.42,
    },
    "light": {
        "sky": [(0, (142, 186, 222)), (0.45, (196, 214, 222)), (0.8, (250, 226, 182)), (1, (255, 234, 190))],
        "sun": (255, 244, 212), "sun_strength": 0.5,
        "stone": [(0, (44, 34, 38)), (0.35, (112, 88, 76)), (0.65, (184, 150, 116)), (1, (250, 228, 186))],
        "leaf": [(0, (26, 40, 34)), (0.4, (70, 100, 60)), (0.75, (146, 164, 86)), (1, (232, 224, 150))],
        "tone": (0.12, 0.62, 0.9),
        "haze": (255, 240, 210),
        "shade": (236, 220, 190), "shade_strength": 0.5,
        "rim": (255, 250, 232), "rim_strength": 0.6,
    },
}


def temple(mode: str, cols: int, rows: int, left: int, span: int, top: int) -> np.ndarray:
    """The Angkor Wat photograph, true to proportion, regraded to golden hour."""
    grade = GRADES[mode]
    width, height = cols * CELL_W, rows * CELL_H
    with Image.open(PHOTO) as photo:
        crop = photo.convert("RGB").crop((left, top, left + span, round(top + span * height / width)))
    rgb = np.asarray(crop.resize((width, height), Image.Resampling.LANCZOS)).astype(float)
    red, green, blue = rgb[..., 0], rgb[..., 1], rgb[..., 2]
    luma = rgb @ LUMA / 255

    # Local contrast carries the carving; global contrast alone turns to mud.
    broad, fine = blur(luma, 22), blur(luma, 2.2)
    detail = (fine - broad) * 1.9 + (luma - fine) * 0.9 + broad

    row, col = np.mgrid[0:height, 0:width]
    photo_y, photo_x = top + row * span / width, left + col * span / width
    sky = smoothstep(blue - red, 8, 34) * smoothstep(luma, 0.52, 0.68) * (photo_y < 560)
    leaf = smoothstep(green - np.maximum(red, blue), 4, 26)
    distance = np.hypot((photo_x - 1093) / 760, (photo_y - 470) / 430)  # behind the central tower
    sun = np.exp(-distance * distance * 1.5)

    floor, spread, gamma = grade["tone"]
    tone = np.clip((detail - floor) / spread, 0, 1) ** gamma
    sky_color = ramp(np.clip(photo_y / 560, 0, 1), grade["sky"])
    sky_color = lerp(sky_color, np.array(grade["sun"], float), (sun * grade["sun_strength"])[..., None])
    out = lerp(ramp(tone, grade["stone"]), ramp(tone, grade["leaf"]), leaf[..., None])
    out = lerp(out, sky_color, sky[..., None])
    haze = (smoothstep(photo_y, 560, 250) * 0.08 + sun * 0.05) * (1 - sky)
    out = lerp(out, np.array(grade["haze"], float), haze[..., None])

    if mode == "dark":
        rng = np.random.default_rng(7)  # fixed, so rebuilds are identical
        for _ in range(cols // 8):
            x = int(rng.integers(1, cols * 2 - 1)) * 4
            y = int(rng.integers(0, max(1, int(rows * 0.30)) * 2)) * 8
            if sky[y:y + 8, x:x + 4].min() > 0.9:
                star = out[y + 2:y + 6, x:x + 4]
                out[y + 2:y + 6, x:x + 4] = lerp(star, np.array([255.0, 240, 214]), 0.75)
    return np.clip(out, 0, 255)


def scene(name: str, mode: str) -> np.ndarray:
    cols, rows, left, span, top, loops, scale, margin, first_row = TIERS[name]
    grade = GRADES[mode]
    out = temple(mode, cols, rows, left, span, top)
    height, width = out.shape[:2]
    headroom = 8 if first_row == 0 else 0
    sprite = lit_sprite(mode, int(np.ceil((height - headroom) / scale)), scale, first_row, loops)
    x, y = width - sprite.width - margin, max(0, height - sprite.height)

    # Depth of field: quieten the temple right behind her, then a warm rim.
    cutout = Image.new("L", (width, height), 0)
    cutout.paste(sprite.getchannel("A"), (x, y))
    shape = np.asarray(cutout) / 255
    near = np.clip(blur(shape, 26) * 1.5, 0, 1)[..., None]
    out = lerp(out, lerp(blur(out, 5), np.array(grade["shade"], float), grade["shade_strength"]), near)
    rim = np.clip(blur(shape, 5) * 1.3, 0, 1)[..., None] * grade["rim_strength"]
    out = lerp(out, np.array(grade["rim"], float), rim)

    composed = Image.fromarray(out.astype(np.uint8)).convert("RGBA")
    composed.alpha_composite(sprite, (x, y))
    return np.asarray(composed.convert("RGB")).astype(float)


def build_scenes() -> dict[str, list[str]]:
    return {
        name + suffix: encode(scene(name, mode))
        for mode, suffix in (("dark", ""), ("light", "_light"))
        for name in TIERS
    }
