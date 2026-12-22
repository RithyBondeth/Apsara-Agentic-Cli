"""Build crisp Desktop-parity CLI terminal assets (apsara.png, apsara.json, welcome.json).

Run from Apsara-Agentic-Cli root:
    uv run --with pillow scripts/build_cli_assets.py

Reads the official dark-outlined 7-state pixel sprites from the sibling
Apsara-Agentic-Desktop repository (never mutating sibling repos) and the CC0
Angkor Wat reflection photograph in design/brand/angkor-wat-reflection.jpg.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from PIL import Image, ImageEnhance, ImageFilter, ImageOps

CLI_ROOT = Path(__file__).resolve().parents[1]
ASSETS_DIR = CLI_ROOT / "src/apsara_cli/shared/assets"
DESKTOP_STATES = CLI_ROOT.parent / "Apsara-Agentic-Desktop/assets/brand/states"
ANGKOR_PHOTO = CLI_ROOT / "design/brand/angkor-wat-reflection.jpg"

# Order MUST match scripts/build_mascot_sprite.py STATES:
# ("idle", "thinking", "working", "verifying", "waiting", "success", "error")
STATE_SOURCES = (
    ("idle", "idle.png"),
    ("thinking", "thinking.png"),
    ("working", "tools.png"),
    ("verifying", "verifying.png"),
    ("waiting", "approval.png"),
    ("success", "success.png"),
    ("error", "error.png"),
)


def hex_rgb(value: str) -> tuple[int, int, int]:
    cleaned = value.lstrip("#")
    return (int(cleaned[0:2], 16), int(cleaned[2:4], 16), int(cleaned[4:6], 16))


def blend_rgb(
    first: tuple[int, int, int],
    second: tuple[int, int, int],
    amount: float,
) -> tuple[int, int, int]:
    t = max(0.0, min(1.0, amount))
    return (
        round(first[0] + (second[0] - first[0]) * t),
        round(first[1] + (second[1] - first[1]) * t),
        round(first[2] + (second[2] - first[2]) * t),
    )


def average_rgb(samples: list[tuple[int, int, int]]) -> tuple[int, int, int]:
    n = len(samples)
    return (
        round(sum(s[0] for s in samples) / n),
        round(sum(s[1] for s in samples) / n),
        round(sum(s[2] for s in samples) / n),
    )


def terminal_cell(pixels: list[tuple[int, int, int, int]]) -> str:
    """Fit a 2x2 RGBA sample into a 13-char quadrant cell using perceptual weighting."""
    visible = [(i, px[:3]) for i, px in enumerate(pixels) if px[3] >= 80]
    if not visible:
        return "0------------"
    if len(visible) < 4:
        mask = sum(1 << i for i, _ in visible)
        fg = average_rgb([rgb for _, rgb in visible])
        return f"{mask:x}{bytes(fg).hex()}------"

    samples = [rgb for _, rgb in visible]
    if all(rgb == samples[0] for rgb in samples):
        return "f" + bytes(samples[0]).hex() + "------"

    best_error = float("inf")
    best_cell = ""
    for mask in range(1, 8):
        front = [rgb for i, rgb in visible if mask & (1 << i)]
        back = [rgb for i, rgb in visible if not (mask & (1 << i))]
        fg, bg = average_rgb(front), average_rgb(back)
        err = 0.0
        for group, mean in ((front, fg), (back, bg)):
            for rgb in group:
                dr = rgb[0] - mean[0]
                dg = rgb[1] - mean[1]
                db = rgb[2] - mean[2]
                err += 0.30 * dr * dr + 0.59 * dg * dg + 0.11 * db * db
        if err < best_error:
            best_error = err
            best_cell = f"{mask:x}{bytes(fg).hex()}{bytes(bg).hex()}"
    return best_cell


def terminal_cells(image: Image.Image) -> list[str]:
    return [
        "".join(
            terminal_cell([
                image.getpixel((x, y)),
                image.getpixel((x + 1, y)),
                image.getpixel((x, y + 1)),
                image.getpixel((x + 1, y + 1)),
            ])
            for x in range(0, image.width, 2)
        )
        for y in range(0, image.height, 2)
    ]


def build_apsara_sheet() -> Image.Image:
    """Compile the 7 crisp dark-outlined Desktop sprites into 80x770 RGBA."""
    sheet = Image.new("RGBA", (80, 110 * len(STATE_SOURCES)), (0, 0, 0, 0))
    for index, (_cli_state, filename) in enumerate(STATE_SOURCES):
        src_path = DESKTOP_STATES / filename
        with Image.open(src_path) as raw:
            pose = raw.convert("RGBA").crop((4, 2, 156, 218))
            resized = pose.resize((80, 110), Image.Resampling.LANCZOS)
            rgb = resized.convert("RGB").filter(
                ImageFilter.UnsharpMask(radius=0.55, percent=70, threshold=2)
            )
            sharp = rgb.convert("RGBA")
            sharp.putalpha(pose.getchannel("A").resize((80, 110), Image.Resampling.LANCZOS))
            sheet.paste(sharp, (0, index * 110))
    return sheet


# Head-and-crown crops of the 160x220 Desktop idle sprite (source pixels).
# The full crop adds the smile and collar; below ~26 sub-pixels those blur
# into a dark smudge, so smaller portraits stop at the chin.
HEAD_CROP = (44, 6, 116, 108)
HEAD_CROP_SMALL = (46, 8, 114, 100)
SMALL_HEAD_SUB_ROWS = 26
# Terminal sub-pixels (half a cell each way) are about twice as tall as wide.
SUBPIXEL_ASPECT = 2.0


def apsara_head(sub_h: int, state_file: str = "idle.png") -> Image.Image:
    """Return the Apsara head portrait as RGBA, `sub_h` terminal sub-pixels tall."""
    with Image.open(DESKTOP_STATES / state_file) as raw:
        crop = HEAD_CROP if sub_h >= SMALL_HEAD_SUB_ROWS else HEAD_CROP_SMALL
        head = raw.convert("RGBA").crop(crop)
    sub_h -= sub_h % 2
    sub_w = round(sub_h * SUBPIXEL_ASPECT * head.width / head.height)
    sub_w += sub_w % 2

    # Premultiply so transparent edges don't drag dark fringes into the colors.
    premultiplied = Image.new("RGBA", head.size, (0, 0, 0, 0))
    premultiplied.alpha_composite(head)
    rgb = premultiplied.resize((sub_w, sub_h), Image.Resampling.BOX)
    alpha = rgb.getchannel("A").point(
        lambda a: 0 if a < 72 else min(255, int(255 * ((a / 255.0) ** 0.6)))
    )
    color = ImageEnhance.Color(rgb.convert("RGB")).enhance(1.08)
    color = ImageEnhance.Contrast(color).enhance(1.10)
    color = color.filter(ImageFilter.UnsharpMask(radius=0.6, percent=110, threshold=2))
    sprite = color.convert("RGBA")
    sprite.putalpha(alpha)
    return sprite


def _angkor_scene(mode: str, cols: int, rows: int) -> Image.Image:
    """Build a crisp, aspect-accurate Angkor Wat panorama with a petite, ultra-detailed Apsara."""
    sub_w, sub_h = cols * 2, rows * 2
    canvas_rgb = hex_rgb("#12151e") if mode == "dark" else hex_rgb("#f4f2ea")

    with Image.open(ANGKOR_PHOTO) as orig:
        # Preserve majestic tall Angkor spires + carved gallery + reflection pond towers.
        raw_crop = orig.convert("RGB").crop((0, 8, 2048, 1340))
        detailed = ImageEnhance.Contrast(raw_crop).enhance(1.12)
        detailed = detailed.filter(ImageFilter.UnsharpMask(radius=1.8, percent=80, threshold=3))
        photo = detailed.resize((sub_w, sub_h), Image.Resampling.LANCZOS)
        photo = photo.filter(ImageFilter.UnsharpMask(radius=0.65, percent=75, threshold=3))

    lum_img = ImageOps.autocontrast(photo.convert("L"), cutoff=1)
    scene = Image.new("RGB", (sub_w, sub_h), canvas_rgb)
    pond_start = int(sub_h * 0.60)

    for y in range(sub_h):
        for x in range(sub_w):
            r, g, b = photo.getpixel((x, y))
            lum = lum_img.getpixel((x, y)) / 255.0

            sky_mask = 0.0
            if y < pond_start:
                blue_excess = (b - r - 4) / 34.0
                brightness = (max(r, g, b) - 132) / 56.0
                sky_mask = max(0.0, min(1.0, blue_excess)) * max(0.0, min(1.0, brightness))

            green_excess = max(0.0, min(1.0, (g - max(r, b) * 0.92 - 2) / 28.0))

            if mode == "dark":
                t_sky = min(1.0, y / max(1.0, pond_start * 0.92))
                if t_sky < 0.48:
                    sky_col = blend_rgb((18, 22, 38), (82, 58, 86), t_sky / 0.48)
                else:
                    sky_col = blend_rgb((82, 58, 86), (222, 154, 98), (t_sky - 0.48) / 0.52)
                spire_glow = max(0.0, 1.0 - abs(x / sub_w - 0.50) * 1.8) * (t_sky ** 1.1)
                sky_col = blend_rgb(sky_col, (242, 202, 136), spire_glow * 0.40)

                if y < pond_start:
                    if lum < 0.48:
                        stone = blend_rgb((15, 19, 33), (52, 50, 74), lum / 0.48)
                    elif lum < 0.80:
                        stone = blend_rgb((52, 50, 74), (118, 96, 100), (lum - 0.48) / 0.32)
                    else:
                        stone = blend_rgb((118, 96, 100), (176, 138, 114), (lum - 0.80) / 0.20)
                    if green_excess > 0.15 and y >= int(pond_start * 0.74):
                        stone = blend_rgb(stone, (34, 54, 58), green_excess * 0.45)
                    col = blend_rgb(stone, sky_col, min(1.0, sky_mask * 1.15))
                else:
                    pond_t = (y - pond_start) / max(1.0, sub_h - pond_start)
                    if lum < 0.45:
                        water = blend_rgb((16, 20, 36), (48, 46, 70), lum / 0.45)
                    elif lum < 0.75:
                        water = blend_rgb((48, 46, 70), (124, 96, 94), (lum - 0.45) / 0.30)
                    else:
                        water = blend_rgb((124, 96, 94), (206, 154, 108), (lum - 0.75) / 0.25)
                    ripple = 0.14 if (y % 2 == 0 and lum > 0.50) else 0.0
                    col = blend_rgb(water, (236, 188, 128), ripple)
                    col = blend_rgb(col, canvas_rgb, pond_t * 0.34)
            else:
                t_sky = min(1.0, y / max(1.0, pond_start * 0.92))
                sky_col = blend_rgb((243, 240, 230), (249, 231, 192), t_sky)
                spire_glow = max(0.0, 1.0 - abs(x / sub_w - 0.50) * 1.8) * t_sky
                sky_col = blend_rgb(sky_col, (254, 244, 216), spire_glow * 0.35)

                if y < pond_start:
                    if lum < 0.42:
                        stone = blend_rgb((48, 38, 30), (108, 88, 68), lum / 0.42)
                    elif lum < 0.78:
                        stone = blend_rgb((108, 88, 68), (174, 148, 118), (lum - 0.42) / 0.36)
                    else:
                        stone = blend_rgb((174, 148, 118), (234, 220, 196), (lum - 0.78) / 0.22)
                    if green_excess > 0.15 and y >= int(pond_start * 0.74):
                        stone = blend_rgb(stone, (104, 118, 82), green_excess * 0.42)
                    col = blend_rgb(stone, sky_col, min(1.0, sky_mask * 1.15))
                else:
                    pond_t = (y - pond_start) / max(1.0, sub_h - pond_start)
                    if lum < 0.45:
                        water = blend_rgb((96, 84, 70), (156, 142, 122), lum / 0.45)
                    elif lum < 0.75:
                        water = blend_rgb((156, 142, 122), (212, 198, 174), (lum - 0.45) / 0.30)
                    else:
                        water = blend_rgb((212, 198, 174), (242, 235, 218), (lum - 0.75) / 0.25)
                    col = blend_rgb(water, canvas_rgb, pond_t * 0.28)

            scene.putpixel((x, y), col)

    if mode == "dark":
        for sx_f, sy_f, col in [
            (0.11, 0.12, (237, 199, 139)),
            (0.24, 0.16, (164, 198, 255)),
            (0.38, 0.10, (243, 239, 231)),
            (0.64, 0.12, (237, 199, 139)),
            (0.76, 0.18, (164, 198, 255)),
            (0.89, 0.11, (243, 239, 231)),
        ]:
            sx, sy = round(sub_w * sx_f), max(2, round(sub_h * sy_f))
            if 2 <= sx < sub_w - 2 and 2 <= sy < pond_start - 2:
                r0, g0, b0 = photo.getpixel((sx, sy))
                if b0 > r0 + 8 and max(r0, g0, b0) > 145:
                    scene.putpixel((sx, sy), col)

    scene_rgba = scene.convert("RGBA")

    # Tight, delicate edge feather so temple stonework stays razor-sharp right across
    for y in range(sub_h):
        for x in range(sub_w):
            fx = min(x / 3.0, (sub_w - 1 - x) / 3.0, 1.0)
            fy = min(y / 1.8, (sub_h - 1 - y) / 1.8, 1.0)
            fade = min(fx, fy)
            if fade < 1.0:
                px = scene_rgba.getpixel((x, y))
                scene_rgba.putpixel((x, y), (*blend_rgb(canvas_rgb, px[:3], fade * 0.85 + 0.15), 255))

    # At banner size a full-body sprite collapses into noise, so the scene shows
    # the Apsara's head and crown, rising from the lower-right edge of the frame.
    sprite = apsara_head(sub_h - 2)
    sp_w, sp_h = sprite.size
    dest_x = (sub_w - sp_w - (8 if cols >= 68 else 5)) & ~1
    dest_y = sub_h - sp_h - 1

    halo = sprite.getchannel("A").filter(ImageFilter.GaussianBlur(radius=2.4))
    glow_rgb = (242, 206, 144) if mode == "dark" else (252, 249, 240)
    glow = Image.new("RGBA", sprite.size, (*glow_rgb, 0))
    glow.putalpha(halo.point(lambda a: int(a * (0.40 if mode == "dark" else 0.70))))
    scene_rgba.alpha_composite(glow, dest=(dest_x, dest_y))
    scene_rgba.alpha_composite(sprite, dest=(dest_x, dest_y))
    return scene_rgba


def build_welcome_json() -> dict[str, list[str]]:
    """Build crisp welcome.json scenes across HD, Standard, and Compact tiers for Dark & Light."""
    return {
        "mascot": terminal_cells(apsara_head(28)),
        "angkor_hd": terminal_cells(_angkor_scene("dark", 76, 15)),
        "angkor": terminal_cells(_angkor_scene("dark", 68, 12)),
        "angkor_compact": terminal_cells(_angkor_scene("dark", 56, 11)),
        "angkor_hd_light": terminal_cells(_angkor_scene("light", 76, 15)),
        "angkor_light": terminal_cells(_angkor_scene("light", 68, 12)),
        "angkor_compact_light": terminal_cells(_angkor_scene("light", 56, 11)),
    }


def main() -> None:
    if not DESKTOP_STATES.is_dir():
        raise SystemExit(f"Desktop state sprites not found at {DESKTOP_STATES}")
    if not ANGKOR_PHOTO.is_file():
        raise SystemExit(f"Angkor Wat source photo not found at {ANGKOR_PHOTO}")

    sheet = build_apsara_sheet()
    sheet_path = ASSETS_DIR / "apsara.png"
    sheet.save(sheet_path, optimize=True)
    print(f"Built {sheet_path.name}: {sheet.size}")

    welcome = build_welcome_json()
    welcome_path = ASSETS_DIR / "welcome.json"
    welcome_path.write_text(json.dumps(welcome, indent=2) + "\n", encoding="utf-8")
    print(f"Built {welcome_path.name}: {', '.join(welcome.keys())}")

    subprocess.run([sys.executable, "scripts/build_mascot_sprite.py"], cwd=CLI_ROOT, check=True)


if __name__ == "__main__":
    main()
