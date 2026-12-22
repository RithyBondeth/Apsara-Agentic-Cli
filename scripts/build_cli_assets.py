"""Build crisp Desktop-parity CLI terminal assets (apsara.png, apsara.json, welcome.json).

Run from Apsara-Agentic-Cli root:
    uv run --with pillow --with numpy scripts/build_cli_assets.py [--welcome-only]

Reads the official dark-outlined 7-state pixel sprites from the sibling
Apsara-Agentic-Desktop repository (never mutating sibling repos) and the CC0
Angkor Wat reflection photograph in design/brand/angkor-wat-reflection.jpg.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from PIL import Image, ImageEnhance, ImageFilter

from welcome_scene import PHOTO as ANGKOR_PHOTO, build_scenes

CLI_ROOT = Path(__file__).resolve().parents[1]
ASSETS_DIR = CLI_ROOT / "src/apsara_cli/shared/assets"
DESKTOP_STATES = CLI_ROOT.parent / "Apsara-Agentic-Desktop/assets/brand/states"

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


def build_welcome_json() -> dict[str, list[str]]:
    """The standalone head sprite plus every banner size in both themes."""
    return {"mascot": terminal_cells(apsara_head(28)), **build_scenes()}


def write_welcome() -> None:
    welcome = build_welcome_json()
    path = ASSETS_DIR / "welcome.json"
    path.write_text(json.dumps(welcome, indent=2) + "\n", encoding="utf-8")
    print(f"Built {path.name}: {', '.join(welcome)}")


def main() -> None:
    if not DESKTOP_STATES.is_dir():
        raise SystemExit(f"Desktop state sprites not found at {DESKTOP_STATES}")
    if not ANGKOR_PHOTO.is_file():
        raise SystemExit(f"Angkor Wat source photo not found at {ANGKOR_PHOTO}")

    if "--welcome-only" in sys.argv:
        write_welcome()
        return

    sheet = build_apsara_sheet()
    sheet_path = ASSETS_DIR / "apsara.png"
    sheet.save(sheet_path, optimize=True)
    print(f"Built {sheet_path.name}: {sheet.size}")

    write_welcome()

    subprocess.run([sys.executable, "scripts/build_mascot_sprite.py"], cwd=CLI_ROOT, check=True)


if __name__ == "__main__":
    main()
