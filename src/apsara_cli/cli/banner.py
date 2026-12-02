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


_WORDMARK = "APSARA AGENTIC"
_SUBTITLE_COLOR = "38;2;168;172;205"
_TRANSPARENT = "------"
_CELL_WIDTH = 13  # One hexadecimal quadrant mask followed by two RGB colors.
_QUADRANTS = " ▘▝▀▖▌▞▛▗▚▐▜▄▙▟█"


@lru_cache(maxsize=3)
def _welcome_art(scene: str) -> tuple[int, tuple[str, ...]]:
    asset = files("apsara_cli.shared").joinpath("assets/welcome.json").read_text("utf-8")
    frame = json.loads(asset)[scene]
    width = len(frame[0]) // _CELL_WIDTH
    lines = []
    for row in frame:
        cells = []
        for x in range(0, len(row), _CELL_WIDTH):
            mask = int(row[x], 16)
            if not mask:
                cells.append(" ")
                continue
            foreground, background = row[x + 1:x + 7], row[x + 7:x + 13]
            rgb = ";".join(map(str, bytes.fromhex(foreground)))
            codes = f"38;2;{rgb}"
            if background != _TRANSPARENT:
                rgb = ";".join(map(str, bytes.fromhex(background)))
                codes += f";48;2;{rgb}"
            cells.append(f"\x1b[{codes}m{_QUADRANTS[mask]}\x1b[0m")
        lines.append("".join(cells))
    return width, tuple(lines)


def welcome_art(
    ui: "ConsoleUI", width: int, rows: int, *, angkor: bool = False
) -> tuple[int, tuple[str, ...]]:
    """Return the supplied idle sprite with the optional Angkor Wat backdrop."""
    from apsara_cli.shared.mascot import ascii_required

    if rows < 29 or width < 22 or not ui.mascot.enabled or not ui.use_color or ascii_required():
        return 0, ()
    try:
        _QUADRANTS.encode(sys.stdout.encoding or "utf-8")
    except UnicodeEncodeError:
        return 0, ()
    if angkor and width >= 56:
        return _welcome_art("angkor" if width >= 68 else "angkor_compact")
    return _welcome_art("mascot")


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

    terminal = max(12, min(terminal_width(), 112))
    lines: list[str] = [""]

    lines.extend(welcome_logo_lines(ui, terminal, shutil.get_terminal_size().lines, center=True))

    wrap_w = max(1, min(68, terminal - 4))
    title = config.ui.welcome_title
    subtitle, powered = banner_taglines(config)

    lines.append("")
    if title:
        for text in wrap_banner_text(title, wrap_w):
            lines.append(_centered(ui, text, terminal, "1", "38;2;225;230;242"))
    for text in wrap_banner_text(subtitle, wrap_w):
        lines.append(_centered(ui, text, terminal, _SUBTITLE_COLOR))
    for text in wrap_banner_text(powered, wrap_w):
        lines.append(_centered(ui, text, terminal, "38;2;200;166;110"))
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
