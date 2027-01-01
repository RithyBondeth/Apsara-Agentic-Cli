"""Apsara wordmark and welcome banner for text terminals."""

import json
import os
import shutil
import sys
import textwrap
import time
from functools import lru_cache
from importlib.resources import files
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from apsara_cli.shared.ui import ConsoleUI
    from apsara_cli.config.cli_config import CliConfig


from apsara_cli.shared.theme import KHMER_DUSK, fg_ansi, pixel_divider, time_of_day_greeting

_WORDMARK = "APSARA AGENTIC"
_TRANSPARENT = "------"
_CELL_WIDTH = 13  # One base-36 glyph index followed by two RGB colors.
# MUST match GLYPHS in scripts/welcome_scene.py.
_GLYPHS = " ▘▝▀▖▌▞▛▗▚▐▜▄▙▟█▁▂▃▅▆▇▏▎▍▋▊▉"
# Banner scenes, largest first: name, columns, rows.
_SCENES = (("angkor_xl", 104, 14), ("angkor_l", 84, 14), ("angkor_m", 68, 12), ("angkor_s", 56, 11))
# Rows the welcome screen needs around the scene: title, four rows of details, a
# gap, the composer with its mode line, the status line, and some breathing room.
WELCOME_ROWS = 14


def brand_wordmark(ui: "ConsoleUI", *, upper: bool = False) -> str:
    """Two-tone Apsara Agentic wordmark matching Desktop WorkspaceSidebar."""
    p = getattr(ui, "palette", KHMER_DUSK)
    first = "APSARA" if upper else "Apsara"
    second = "AGENTIC" if upper else "Agentic"
    return (
        f"{ui.style(first, '1', fg_ansi(p.ink))} "
        f"{ui.style(second, '1', fg_ansi(p.accent))}"
    )


@lru_cache(maxsize=12)
def _welcome_art(scene: str, bg_hex: str = "") -> tuple[int, tuple[str, ...]]:
    asset = json.loads(files("apsara_cli.shared").joinpath("assets/welcome.json").read_text("utf-8"))
    frame = asset[scene]
    width = len(frame[0]) // _CELL_WIDTH
    surface_bg = (
        "48;2;" + ";".join(map(str, bytes.fromhex(bg_hex.lstrip("#"))))
        if bg_hex and len(bg_hex.lstrip("#")) == 6
        else ""
    )
    lines = []
    for row in frame:
        cells = []
        for x in range(0, len(row), _CELL_WIDTH):
            glyph = int(row[x], 36)
            if not glyph:
                cells.append(f"\x1b[{surface_bg}m \x1b[0m" if surface_bg else " ")
                continue
            foreground, background = row[x + 1:x + 7], row[x + 7:x + 13]
            rgb = ";".join(map(str, bytes.fromhex(foreground)))
            codes = f"38;2;{rgb}"
            if background != _TRANSPARENT:
                rgb = ";".join(map(str, bytes.fromhex(background)))
                codes += f";48;2;{rgb}"
            elif surface_bg:
                codes += f";{surface_bg}"
            cells.append(f"\x1b[{codes}m{_GLYPHS[glyph]}\x1b[0m")
        lines.append("".join(cells))
    return width, tuple(lines)


def welcome_art(
    ui: "ConsoleUI", width: int, rows: int, *, angkor: bool = False
) -> tuple[int, tuple[str, ...]]:
    """The largest Angkor Wat scene that fits, or the small head sprite."""
    from apsara_cli.shared.mascot import ascii_required

    if width < 22 or not ui.mascot.enabled or not ui.use_color or ascii_required():
        return 0, ()
    try:
        _GLYPHS.encode(sys.stdout.encoding or "utf-8")
    except UnicodeEncodeError:
        return 0, ()
    p = getattr(ui, "palette", KHMER_DUSK)
    if angkor and width >= 56:
        suffix = "_light" if p.mode == "light" else ""
        for name, scene_width, scene_rows in _SCENES:
            if width >= scene_width and rows >= scene_rows + WELCOME_ROWS:
                return _welcome_art(name + suffix, p.canvas)
        return 0, ()
    if rows < 29:
        return 0, ()
    return _welcome_art("mascot", p.canvas)


def welcome_logo_lines(ui: "ConsoleUI", width: int, rows: int, *, center: bool = False) -> list[str]:
    wordmark = _WORDMARK if width >= len(_WORDMARK) else "APSARA"
    pad = " " * max(0, (width - len(wordmark)) // 2) if center else ""
    title = pad + ui.style(wordmark, "1")
    art_width, art = welcome_art(ui, width, rows)
    art_pad = " " * ((width - art_width) // 2) if center else ""
    return [*(art_pad + line for line in art), title]


# ── Helpers ──────────────────────────────────────────────────────────────────

def center_text(text: str, width: int) -> str:
    if len(text) >= width:
        return text
    return text.center(width)


def should_animate_welcome(config: "CliConfig") -> bool:
    if config.ui.welcome_animation is False:
        return False
    if os.environ.get("CI"):
        return False
    return sys.stdout.isatty()


def welcome_frame_delay_seconds(config: "CliConfig") -> float:
    ms = config.ui.welcome_frame_delay_ms
    if ms is None:
        ms = 18
    return max(0, min(ms, 250)) / 1000.0


def wrap_banner_text(text: str, width: int) -> list[str]:
    wrapped: list[str] = []
    for raw_line in text.splitlines() or [""]:
        line = raw_line.strip()
        if not line:
            wrapped.append("")
            continue
        wrapped.extend(textwrap.wrap(line, width=width, break_long_words=False, break_on_hyphens=False) or [""])
    return wrapped


def _centered(ui: "ConsoleUI", text: str, terminal: int, *codes: str) -> str:
    pad = " " * max((terminal - len(text)) // 2, 2)
    return pad + ui.style(text, *codes)


def banner_taglines(config: "CliConfig") -> tuple[str, str]:
    """(subtitle, powered-by credit) with the Bondeth-branded defaults."""
    from apsara_cli import __version__

    subtitle = config.ui.welcome_subtitle or "Your local coding agent"
    powered = config.ui.powered_by or f"Powered by Bondeth · v{__version__}"
    return subtitle, powered


# ── Banner ───────────────────────────────────────────────────────────────────

def render_welcome_banner(ui: "ConsoleUI", config: "CliConfig") -> list[str]:
    from apsara_cli.shared.ui import terminal_width
    from apsara_cli.shared.mascot import ascii_required

    p = getattr(ui, "palette", KHMER_DUSK)
    terminal = max(12, min(terminal_width(), 112))
    lines: list[str] = [""]

    art_width, art = welcome_art(ui, terminal - 4, shutil.get_terminal_size().lines, angkor=True)
    title = config.ui.welcome_title
    if art:
        art_pad = " " * max((terminal - art_width) // 2, 2)
        lines.extend(art_pad + line for line in art)
        lines.append("")
        wm = brand_wordmark(ui) if not title else ui.style(title, "1", fg_ansi(p.accent))
        wm_plain = title or "Apsara Agentic"
        lines.append(" " * max((terminal - len(wm_plain)) // 2, 2) + wm)
    else:
        wm = brand_wordmark(ui, upper=True) if not title else ui.style(title, "1", fg_ansi(p.accent))
        wm_plain = title or _WORDMARK
        lines.append(" " * max((terminal - len(wm_plain)) // 2, 2) + wm)

    wrap_w = max(1, min(68, terminal - 4))
    greeting = time_of_day_greeting()
    subtitle, powered = banner_taglines(config)

    rule_w = min(44, max(12, terminal - 8))
    rule = pixel_divider(rule_w, p, bg_hex=p.canvas, use_color=ui.use_color, ascii_only=ascii_required())
    lines.append(" " * max((terminal - rule_w) // 2, 2) + rule)
    lines.append(_centered(ui, greeting, terminal, "1", fg_ansi(p.ink)))
    for text in wrap_banner_text(subtitle, wrap_w):
        lines.append(_centered(ui, text, terminal, fg_ansi(p.ink_muted)))
    for text in wrap_banner_text(powered, wrap_w):
        lines.append(_centered(ui, text, terminal, fg_ansi(p.accent)))
    return lines


def print_welcome_banner(ui: "ConsoleUI", config: "CliConfig") -> None:
    lines = render_welcome_banner(ui, config)
    if not lines:
        return

    if should_animate_welcome(config):
        delay = welcome_frame_delay_seconds(config)
        for line in lines:
            print(line)
            time.sleep(delay)
        time.sleep(delay * 2)
    else:
        for line in lines:
            print(line)

    print()
