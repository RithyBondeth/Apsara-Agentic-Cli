"""Export the Apsara artwork into the three standalone repositories.

From the CLI checkout or the shared workspace root, run:
    uv run --with pillow design/brand/build_assets.py

Keep the Web and Desktop repositories as sibling checkouts of the CLI.
"""

import json
import subprocess
import sys
from pathlib import Path

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageOps

BRAND = Path(__file__).resolve().parent
ROOT = BRAND.parents[1]
CLI = ROOT if (ROOT / "pyproject.toml").is_file() else ROOT / "Apsara-Agentic-Cli"
WORKSPACE = CLI.parent
RAW = BRAND / "apsara-v2-raw"
WEB = WORKSPACE / "Apsara-Agentic-Web"
DESKTOP = WORKSPACE / "Apsara-Agentic-Desktop"
STATES = ("idle", "thinking", "tools", "verifying", "approval", "success", "error")


def source(name):
    (path,) = RAW.rglob(f"*({name}.jpg).jpeg")
    return Image.open(path).convert("RGB")


def cutout(image, low, high):
    background = Image.new("RGB", image.size, image.getpixel((45, 512)))
    r, g, b = ImageChops.difference(image, background).split()
    distance = ImageChops.lighter(ImageChops.lighter(r, g), b)
    alpha = distance.point(lambda value: max(0, min(255, round(255 * (value - low) / (high - low)))))
    image.putalpha(alpha)
    return image


def resize(image, size):
    return image.resize(size, Image.Resampling.LANCZOS)


def write_icon(icon, path, sizes):
    size = max(sizes)
    resize(icon, (size, size)).save(path, sizes=[(n, n) for n in sizes])


def blend_rgb(first, second, amount):
    return tuple(round(a + (b - a) * amount) for a, b in zip(first, second))


def angkor_backdrop():
    """Grade the reflection-pond photograph for the CLI's dusk palette."""
    # Ambralina, CC0 1.0. See the CLI's docs/product-images/SOURCES.md.
    with Image.open(BRAND / "angkor-wat-reflection.jpg") as original:
        photo = resize(original.convert("RGB").crop((0, 10, 2048, 1300)), (84, 36))
    photo = photo.filter(ImageFilter.UnsharpMask(radius=0.8, percent=65, threshold=2))
    scene = ImageOps.colorize(
        photo.convert("L"), "#151c30", "#ddaf88", mid="#69627b", midpoint=135
    )

    for y in range(photo.height):
        sky = blend_rgb((35, 40, 76), (187, 122, 95), min(1, y / 15))
        for x in range(photo.width):
            r, g, b = photo.getpixel((x, y))
            base = scene.getpixel((x, y))
            if y < 19:
                blue = max(0, min(1, (b - r - 15) / 46))
                light = max(0, min(1, (max(r, g, b) - 155) / 53))
                scene.putpixel((x, y), blend_rgb(base, sky, blue * light))
            elif y >= 23:
                scene.putpixel((x, y), blend_rgb(base, (23, 30, 56), 0.19))
    return scene.convert("RGBA")


def average_rgb(samples):
    return tuple(round(sum(channel) / len(samples)) for channel in zip(*samples))


def terminal_cell(pixels):
    """Fit a 2-by-2 sample to a terminal cell's foreground and background."""
    visible = [(i, pixel[:3]) for i, pixel in enumerate(pixels) if pixel[3] >= 80]
    if not visible:
        return "0------------"
    if len(visible) < 4:
        mask = sum(1 << i for i, _ in visible)
        foreground = average_rgb([rgb for _, rgb in visible])
        return f"{mask:x}{bytes(foreground).hex()}------"

    samples = [rgb for _, rgb in visible]
    if all(rgb == samples[0] for rgb in samples):
        return "f" + bytes(samples[0]).hex() + "------"

    # Every two-color partition is represented once. Select the one that
    # preserves the most color detail across the four quadrants.
    best_error = float("inf")
    best_cell = ""
    for mask in range(1, 8):
        front = [rgb for i, rgb in visible if mask & (1 << i)]
        back = [rgb for i, rgb in visible if not mask & (1 << i)]
        foreground, background = average_rgb(front), average_rgb(back)
        error = sum(
            (channel - mean) ** 2
            for group, color in ((front, foreground), (back, background))
            for rgb in group
            for channel, mean in zip(rgb, color)
        )
        if error < best_error:
            best_error = error
            best_cell = f"{mask:x}{bytes(foreground).hex()}{bytes(background).hex()}"
    return best_cell


def terminal_cells(image):
    return [
        "".join(terminal_cell([
            image.getpixel((x, y)), image.getpixel((x + 1, y)),
            image.getpixel((x, y + 1)), image.getpixel((x + 1, y + 1)),
        ]) for x in range(0, image.width, 2))
        for y in range(0, image.height, 2)
    ]


def main():
    web_assets = WEB / "public/assets/brand"
    web_assets.mkdir(parents=True, exist_ok=True)

    # Remove the backdrop and shadow outside the artwork's rounded tile.
    tile = source("app-icon").crop((169, 169, 855, 855))
    alpha = Image.new("L", tile.size)
    ImageDraw.Draw(alpha).rounded_rectangle((0, 0, 685, 685), radius=138, fill=255)
    tile.putalpha(alpha)
    icon = Image.new("RGBA", (760, 760))
    icon.paste(tile, (37, 37))
    resize(icon, (256, 256)).save(web_assets / "app-icon.png")
    resize(icon, (180, 180)).save(WEB / "app/apple-icon.png")
    write_icon(icon, WEB / "app/favicon.ico", (16, 32, 48))
    resize(icon, (256, 256)).save(DESKTOP / "assets/brand/app-icon.png")
    for path in (DESKTOP / "macos/Runner/Assets.xcassets/AppIcon.appiconset").glob("app_icon_*.png"):
        size = int(path.stem.rsplit("_", 1)[1])
        resize(icon, (size, size)).save(path)
    write_icon(icon, DESKTOP / "windows/runner/resources/app_icon.ico", (16, 24, 32, 48, 64, 128, 256))

    # Both crops are fixed to keep the character centered and aligned.
    mascot = cutout(source("mascot-light"), 18, 36).crop((204, 107, 820, 931))
    resize(mascot, (480, 642)).save(web_assets / "mascot.png", optimize=True)
    resize(mascot, (160, 214)).save(DESKTOP / "assets/brand/mascot.png", optimize=True)

    cli_assets = CLI / "src/apsara_cli/shared/assets"
    # Use the actual idle sprite for the welcome screen, without palette reduction.
    idle = cutout(source("cli-idle"), 11, 34).crop((274, 133, 750, 913))
    sharpen = ImageFilter.UnsharpMask(radius=0.65, percent=90, threshold=2)
    # The sprite still occupies 13 columns by 10 rows. Two samples across
    # each cell let the renderer resolve small features like the eyes and crown.
    welcome = resize(idle, (26, 20)).filter(sharpen)
    backdrop = angkor_backdrop()
    angkor = resize(backdrop.crop((0, 0, 84, 30)), (68, 24)).resize((136, 24), Image.Resampling.NEAREST)
    angkor.alpha_composite(welcome, dest=(106, 3))
    compact = resize(backdrop.crop((0, 0, 84, 33)), (56, 22)).resize((112, 22), Image.Resampling.NEAREST)
    compact.alpha_composite(welcome, dest=(84, 1))
    artwork = {
        "mascot": terminal_cells(welcome),
        "angkor": terminal_cells(angkor),
        "angkor_compact": terminal_cells(compact),
    }
    (cli_assets / "welcome.json").write_text(json.dumps(artwork, indent=2) + "\n", encoding="utf-8")

    sheet = Image.new("RGBA", (80, 110 * len(STATES)))
    for index, state in enumerate(STATES):
        pose = cutout(source(f"cli-{state}"), 11, 34).crop((210, 107, 814, 937))
        if state in {"thinking", "error"}:
            resize(pose, (160, 220)).save(web_assets / f"{state}.png", optimize=True)
        sheet.paste(resize(pose, (80, 110)), (0, index * 110))
    sheet.save(cli_assets / "apsara.png", optimize=True)
    resize(icon, (192, 192)).save(CLI / "docs/product-images/source/assets/apsara-agentic/logo.png")
    subprocess.run([sys.executable, "scripts/build_mascot_sprite.py"], cwd=CLI, check=True)


if __name__ == "__main__":
    main()
