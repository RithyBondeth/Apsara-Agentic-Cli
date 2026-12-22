"""Apsara Agentic Desktop-aligned design tokens, syntax styles, and terminal primitives.

Colors mirror ``ApsaraTokens`` and ``CodeThemePalette`` from
``Apsara-Agentic-Desktop/lib/ui/core/theme/app_theme.dart`` and
``code_theme.dart`` so the CLI and Desktop share one unmistakable visual
identity across both Khmer Dusk (dark) and Angkor Sandstone (light) themes.
"""

from __future__ import annotations

import math
import re
import subprocess
import time
from dataclasses import dataclass
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from typing import Optional

from pygments.style import Style as PygmentsStyle
from pygments.token import (
    Comment,
    Error as PygmentsError,
    Generic,
    Keyword,
    Literal,
    Name,
    Number,
    Operator,
    Punctuation,
    String,
    Token,
)


# ── Palette tokens (1:1 parity with Desktop ApsaraTokens) ─────────────────────


@dataclass(frozen=True)
class ApsaraPalette:
    """Complete surface, border, typography, accent, diff, and syntax palette."""

    mode: str  # "dark" | "light"
    name: str

    # Surfaces
    bg000: str
    canvas: str
    sidebar: str
    card: str
    code_bg: str
    subtle: str
    subtle_strong: str
    user_bubble: str
    overlay: str

    # Borders
    border: str
    border_strong: str
    border_focus: str

    # Ink scale
    ink: str
    ink_secondary: str
    ink_muted: str
    ink_faint: str

    # Brand & semantic accents
    accent: str          # Luminous Crown Gold (dark) / Temple Gold (light)
    accent_hover: str
    accent_ink: str
    thinking: str        # Celestial Sash Azure
    success: str         # Emerald
    danger: str          # Coral
    warning: str         # Warm Amber

    # Diff tints (pre-blended solid terminal cell backgrounds)
    diff_add_bg: str
    diff_add_fg: str
    diff_del_bg: str
    diff_del_fg: str
    diff_hunk: str

    # Syntax highlighting (aligned with Desktop CodeThemePalette)
    syn_keyword: str
    syn_type: str
    syn_function: str
    syn_string: str
    syn_number: str
    syn_comment: str
    syn_operator: str
    syn_decorator: str


KHMER_DUSK = ApsaraPalette(
    mode="dark",
    name="Khmer Dusk",
    bg000="#1c2332",
    canvas="#12151e",
    sidebar="#0e1119",
    card="#1c2332",
    code_bg="#0f131c",
    subtle="#232b3d",
    subtle_strong="#2d364c",
    user_bubble="#1a202e",
    overlay="#0a0d14",
    border="#293246",
    border_strong="#3a4660",
    border_focus="#edc78b",
    ink="#f3efe7",
    ink_secondary="#d5dae5",
    ink_muted="#9ba5b9",
    ink_faint="#6b768c",
    accent="#edc78b",
    accent_hover="#f7d8a5",
    accent_ink="#18150e",
    thinking="#61a4ff",
    success="#54c488",
    danger="#ef6c62",
    warning="#f0b35f",
    diff_add_bg="#162925",
    diff_add_fg="#54c488",
    diff_del_bg="#2c191f",
    diff_del_fg="#ef6c62",
    diff_hunk="#61a4ff",
    syn_keyword="#e58665",
    syn_type="#78c2c4",
    syn_function="#edc78b",
    syn_string="#7fd09e",
    syn_number="#d394c5",
    syn_comment="#6b768c",
    syn_operator="#9ba5b9",
    syn_decorator="#61a4ff",
)

ANGKOR_SANDSTONE = ApsaraPalette(
    mode="light",
    name="Angkor Sandstone",
    bg000="#fcfaf2",
    canvas="#f4f2ea",
    sidebar="#ebe8de",
    card="#fcfaf2",
    code_bg="#f0ede3",
    subtle="#e1ddd0",
    subtle_strong="#d5d0c1",
    user_bubble="#ebe7da",
    overlay="#dfdbd0",
    border="#dad6c9",
    border_strong="#c2bdb0",
    border_focus="#a6701c",
    ink="#1a202c",
    ink_secondary="#333c4e",
    ink_muted="#535c6b",
    ink_faint="#7d8594",
    accent="#a66e1b",
    accent_hover="#8c5b12",
    accent_ink="#fcfaf2",
    thinking="#2e6fd8",
    success="#2a7e52",
    danger="#c9433b",
    warning="#b56b14",
    diff_add_bg="#dfece2",
    diff_add_fg="#1e6840",
    diff_del_bg="#f4dfdc",
    diff_del_fg="#b32d2d",
    diff_hunk="#2e6fd8",
    syn_keyword="#b3472a",
    syn_type="#1f6a73",
    syn_function="#8c5b12",
    syn_string="#2a7e52",
    syn_number="#944c7e",
    syn_comment="#7d8594",
    syn_operator="#535c6b",
    syn_decorator="#2e6fd8",
)

PALETTES: dict[str, ApsaraPalette] = {
    "dark": KHMER_DUSK,
    "light": ANGKOR_SANDSTONE,
}

_MODE_ALIASES: dict[str, str] = {
    "dark": "dark",
    "dusk": "dark",
    "khmer-dusk": "dark",
    "khmer_dusk": "dark",
    "obsidian": "dark",
    "light": "light",
    "sandstone": "light",
    "angkor": "light",
    "angkor-sandstone": "light",
    "angkor_sandstone": "light",
    "parchment": "light",
}


def normalize_theme_mode(raw: Optional[str]) -> str:
    """Resolve user-provided theme names into canonical ``'dark'`` or ``'light'``."""
    if not raw:
        return "dark"
    key = raw.strip().lower()
    if key in _MODE_ALIASES:
        return _MODE_ALIASES[key]
    raise ValueError(
        f"Unknown theme mode '{raw}'. Expected 'dark' (Khmer Dusk) or 'light' (Angkor Sandstone)."
    )


def palette_for_mode(mode: Optional[str] = "dark") -> ApsaraPalette:
    return PALETTES[normalize_theme_mode(mode)]


# ── Color conversion & blending utilities ─────────────────────────────────────


@lru_cache(maxsize=256)
def hex_to_rgb(hex_color: str) -> tuple[int, int, int]:
    cleaned = hex_color.lstrip("#")
    return (int(cleaned[0:2], 16), int(cleaned[2:4], 16), int(cleaned[4:6], 16))


@lru_cache(maxsize=256)
def fg_ansi(hex_color: str) -> str:
    r, g, b = hex_to_rgb(hex_color)
    return f"38;2;{r};{g};{b}"


@lru_cache(maxsize=256)
def bg_ansi(hex_color: str) -> str:
    r, g, b = hex_to_rgb(hex_color)
    return f"48;2;{r};{g};{b}"


@lru_cache(maxsize=512)
def blend_hex(fg_hex: str, bg_hex: str, alpha: float) -> str:
    """Composite ``fg_hex`` over ``bg_hex`` at opacity ``alpha`` in ``[0, 1]``."""
    a = max(0.0, min(1.0, float(alpha)))
    fr, fg, fb = hex_to_rgb(fg_hex)
    br, bg, bb = hex_to_rgb(bg_hex)
    r = round(br + (fr - br) * a)
    g = round(bg + (fg - bg) * a)
    b = round(bb + (fb - bb) * a)
    return f"#{r:02x}{g:02x}{b:02x}"


def sgr(text: str, *codes: str, use_color: bool = True) -> str:
    if not use_color or not codes:
        return text
    return f"\033[{';'.join(codes)}m{text}\033[0m"


# ── Custom Pygments & Rich themes (matching Desktop CodeThemePalette) ─────────


def _build_pygments_style(p: ApsaraPalette, cls_name: str) -> type[PygmentsStyle]:
    style_map = {
        Token: p.ink,
        Comment: f"italic {p.syn_comment}",
        Comment.Preproc: p.syn_decorator,
        Keyword: f"bold {p.syn_keyword}",
        Keyword.Type: p.syn_type,
        Keyword.Constant: p.syn_number,
        Operator: p.syn_operator,
        Operator.Word: f"bold {p.syn_keyword}",
        Punctuation: p.syn_operator,
        Name: p.ink,
        Name.Builtin: p.syn_type,
        Name.Class: f"bold {p.syn_type}",
        Name.Function: p.syn_function,
        Name.Function.Magic: p.syn_function,
        Name.Decorator: p.syn_decorator,
        Name.Namespace: p.syn_type,
        Name.Tag: p.syn_keyword,
        Name.Attribute: p.syn_function,
        Name.Constant: p.syn_number,
        Name.Exception: p.danger,
        Literal: p.syn_number,
        String: p.syn_string,
        String.Doc: f"italic {p.syn_comment}",
        String.Escape: p.syn_decorator,
        String.Interpol: p.accent,
        Number: p.syn_number,
        Generic.Heading: f"bold {p.accent}",
        Generic.Subheading: f"bold {p.thinking}",
        Generic.Deleted: p.diff_del_fg,
        Generic.Inserted: p.diff_add_fg,
        Generic.Error: p.danger,
        Generic.Emph: f"italic {p.ink}",
        Generic.Strong: f"bold {p.ink}",
        PygmentsError: f"bold {p.danger}",
    }
    return type(
        cls_name,
        (PygmentsStyle,),
        {
            "background_color": p.code_bg,
            "highlight_color": p.subtle,
            "default_style": p.ink,
            "styles": style_map,
        },
    )


ApsaraDarkCodeStyle = _build_pygments_style(KHMER_DUSK, "ApsaraDarkCodeStyle")
ApsaraLightCodeStyle = _build_pygments_style(ANGKOR_SANDSTONE, "ApsaraLightCodeStyle")


def pygments_style_for_mode(mode: Optional[str] = "dark") -> type[PygmentsStyle]:
    return ApsaraLightCodeStyle if normalize_theme_mode(mode) == "light" else ApsaraDarkCodeStyle


@lru_cache(maxsize=4)
def rich_theme_for_mode(mode: str = "dark"):
    """Build a ``rich.theme.Theme`` tuned for Desktop-faithful Markdown rendering."""
    from rich.theme import Theme as RichTheme

    p = palette_for_mode(mode)
    return RichTheme({
        "markdown.paragraph": p.ink,
        "markdown.text": p.ink,
        "markdown.h1": f"bold {p.accent}",
        "markdown.h1.border": p.border_strong,
        "markdown.h2": f"bold {p.accent}",
        "markdown.h3": f"bold {p.ink}",
        "markdown.h4": f"bold {p.ink_secondary}",
        "markdown.h5": f"bold {p.ink_muted}",
        "markdown.h6": f"italic {p.ink_muted}",
        "markdown.code": f"{p.accent} on {p.code_bg}",
        "markdown.code_block": f"{p.ink} on {p.code_bg}",
        "markdown.link": p.thinking,
        "markdown.link_url": f"underline {p.thinking}",
        "markdown.item.bullet": p.accent,
        "markdown.item.number": p.accent,
        "markdown.block_quote": f"italic {p.ink_muted}",
        "markdown.hr": p.border_strong,
        "markdown.strong": f"bold {p.ink}",
        "markdown.em": f"italic {p.ink_secondary}",
        "markdown.s": f"strike {p.ink_faint}",
    })


# ── Prompt-Toolkit dynamic styles (Khmer Dusk & Angkor Sandstone) ─────────────


def build_tui_style(p: ApsaraPalette):
    """Build the full-screen prompt_toolkit Style matching Desktop ApsaraTokens."""
    from prompt_toolkit.styles import Style

    return Style.from_dict({
        "surface": f"bg:{p.canvas} fg:{p.ink}",
        "composer": f"bg:{p.card} fg:{p.ink}",
        "placeholder": f"fg:{p.ink_faint} bg:{p.card}",
        "auto-suggestion": f"fg:{p.ink_faint}",
        # A panel's left bar carries state: ready, busy, needs you, or simply a container.
        "box": f"fg:{p.border_strong} bg:{p.canvas}",
        "bar": f"bg:{p.card}",
        "head": f"bg:{panel_head(p, p.border_strong)}",
        "box-ready": f"fg:{p.accent} bg:{p.canvas}",
        "bar-ready": f"bg:{p.accent}",
        "head-ready": f"bg:{panel_head(p, p.accent)}",
        "box-busy": f"fg:{p.thinking} bg:{p.canvas}",
        "bar-busy": f"bg:{p.thinking}",
        "head-busy": f"bg:{panel_head(p, p.thinking)}",
        "box-attention": f"fg:{p.warning} bg:{p.canvas}",
        "bar-attention": f"bg:{p.warning}",
        "head-attention": f"bg:{panel_head(p, p.warning)}",
        "sidebar": f"bg:{p.canvas} fg:{p.ink_secondary}",
        "statusbar": f"bg:{p.canvas} fg:{p.ink_muted}",
        "overlay": f"bg:{p.canvas}",
        "approval": f"bg:{p.card} fg:{p.ink}",
        "picker": f"bg:{p.card} fg:{p.ink}",
        "palette": f"bg:{p.card} fg:{p.ink}",
        "completion-menu": f"bg:{panel_head(p, p.border_strong)} fg:{p.ink_secondary}",
        "completion-menu.completion": f"bg:{panel_head(p, p.border_strong)} fg:{p.ink_secondary}",
        "completion-menu.completion.current": f"bg:{p.subtle} fg:{p.accent} bold",
        "completion-menu.meta.completion": f"bg:{panel_head(p, p.border_strong)} fg:{p.ink_muted}",
        "completion-menu.meta.completion.current": f"bg:{p.subtle} fg:{p.ink_muted}",
        "scrollbar.background": f"bg:{p.sidebar}",
        "scrollbar.button": f"bg:{p.border_strong}",
    })


def build_inline_style(p: ApsaraPalette):
    """Build the classic inline PromptSession style matching Desktop ApsaraTokens."""
    from prompt_toolkit.styles import Style

    return Style.from_dict({
        "auto-suggestion": f"fg:{p.ink_faint}",
        "completion-menu": f"bg:{p.card} fg:{p.ink_secondary}",
        "completion-menu.completion": f"bg:{p.card} fg:{p.ink_secondary}",
        "completion-menu.completion.current": f"bg:{p.subtle} fg:{p.accent} bold",
        "completion-menu.meta.completion": f"bg:{p.card} fg:{p.ink_faint}",
        "completion-menu.meta.completion.current": f"bg:{p.subtle} fg:{p.ink_muted}",
    })


# ── Desktop micro-craft primitives ────────────────────────────────────────────


def pixel_led(color_hex: str, *, use_color: bool = True, ascii_only: bool = False) -> str:
    """Clean minimal status indicator dot."""
    glyph = "*" if ascii_only else "●"
    return sgr(glyph, fg_ansi(color_hex), use_color=use_color)


def pixel_divider(
    width: int,
    palette: ApsaraPalette,
    *,
    bg_hex: Optional[str] = None,
    use_color: bool = True,
    ascii_only: bool = False,
) -> str:
    """Clean continuous solid hairline divider matching Desktop's refined borders."""
    width = max(1, width)
    if ascii_only:
        return sgr("-" * width, fg_ansi(palette.border), use_color=use_color)
    if not use_color:
        return "─" * width
    return sgr("─" * width, fg_ansi(palette.border), use_color=True)


# ── Rounded boxes: the one container shape used across the TUI ────────────────

_SGR = re.compile(r"\x1b\[[0-9;]*m")


@dataclass(frozen=True)
class BoxGlyphs:
    top_left: str
    top_right: str
    bottom_left: str
    bottom_right: str
    horizontal: str
    vertical: str


_ROUNDED = BoxGlyphs("╭", "╮", "╰", "╯", "─", "│")
_ASCII_BOX = BoxGlyphs("+", "+", "+", "+", "-", "|")


def box_glyphs(ascii_only: bool = False) -> BoxGlyphs:
    return _ASCII_BOX if ascii_only else _ROUNDED


def cell_width(text: str) -> int:
    """Terminal cells ``text`` occupies, ignoring colour codes.

    Measured the way prompt_toolkit paints, so right borders line up even with
    Khmer, CJK or emoji content.
    """
    from prompt_toolkit.utils import get_cwidth

    return get_cwidth(_SGR.sub("", text))


def clip_cells(text: str, width: int, ellipsis: str = "…") -> str:
    """Cut styled text to ``width`` cells, keeping its colour codes intact."""
    from prompt_toolkit.utils import get_cwidth

    if cell_width(text) <= width:
        return text
    if width <= 0:
        return ""
    room = max(0, width - get_cwidth(ellipsis))
    out: list[str] = []
    used = pos = 0
    styled = False
    while pos < len(text):
        code = _SGR.match(text, pos)
        if code:
            out.append(code.group())
            styled = True
            pos = code.end()
            continue
        step = get_cwidth(text[pos])
        if used + step > room:
            break
        out.append(text[pos])
        used += step
        pos += 1
    return "".join(out) + ellipsis + ("\x1b[0m" if styled else "")


def wrap_cells(text: str, width: int) -> list[str]:
    """Word-wrap plain text to ``width`` cells without ever dropping characters."""
    from prompt_toolkit.utils import get_cwidth

    width = max(1, width)
    lines: list[str] = []
    for raw in text.expandtabs(4).split("\n"):
        line, used = "", 0
        for token in re.findall(r"\s+|\S+", raw):
            size = get_cwidth(token)
            if used + size <= width:
                line, used = line + token, used + size
                continue
            if token.isspace():
                lines.append(line)
                line, used = "", 0
                continue
            if line.strip():
                lines.append(line.rstrip())
                line, used = "", 0
            for char in token:
                step = get_cwidth(char)
                if used + step > width and line:
                    lines.append(line)
                    line, used = "", 0
                line, used = line + char, used + step
        lines.append(line.rstrip())
    return lines


@lru_cache(maxsize=2048)
def wrap_styled(text: str, width: int) -> tuple[str, ...]:
    """Word-wrap one styled line to ``width`` cells.

    Continuation rows line up under the text they continue: the last column of a
    table row, or what follows a bullet. Colour carries over each break.
    """
    from prompt_toolkit.utils import get_cwidth

    if cell_width(text) <= width:
        return (text,)
    plain = _SGR.sub("", text)
    indent = len(plain) - len(plain.lstrip())
    columns = [m.end() for m in re.finditer(r"(?<=\S) {2,}(?=\S)", plain)]
    hang = get_cwidth(plain[: columns[-1]]) if columns else 0
    # Too narrow for the last column: it drops to its own rows below.
    drop_at = columns[-1] if hang > width * 0.6 else 0
    if not hang or drop_at:
        hang = indent + (2 if re.match(r"\s*[^\w\s/] \S", plain) or " — " in plain or drop_at else 0)
    hang = min(hang, width // 2)

    rows: list[str] = []
    row, used, styles, seen = "", 0, "", 0
    for token in re.findall(r"\x1b\[[0-9;]*m| +|[^ \x1b]+", text):
        if token.startswith("\x1b"):
            row += token
            styles = "" if token in {"\x1b[0m", "\x1b[m"} else styles + token
            continue
        size = get_cwidth(token)
        seen += len(token)
        if drop_at and seen == drop_at:
            rows.append(row + ("\x1b[0m" if styles else ""))
            row, used = " " * hang + styles, hang
            continue
        if used + size > width and used > (hang if rows else 0):
            rows.append(row + ("\x1b[0m" if styles else ""))
            row, used = " " * hang + styles, hang
            if token.isspace():
                continue
        for char in token if used + size > width else [token]:  # longer than a whole row
            step = get_cwidth(char)
            if used + step > width and used > hang:
                rows.append(row + ("\x1b[0m" if styles else ""))
                row, used = " " * hang + styles, hang
            row += char
            used += step
    rows.append(row)
    return tuple(rows)


def panel_head(palette: ApsaraPalette, state_hex: str) -> str:
    """Title-bar colour of a solid panel, tinted by its state."""
    return blend_hex(state_hex, palette.card, 0.55 if state_hex == palette.border_strong else 0.22)


# Cells a solid panel spends beside its text: the bar, two spaces, then three.
PANEL_INSET = 6


def _solid_panel(
    body: list[str], width: int, palette: ApsaraPalette, state_hex: str, title: str, right: str, pad: bool
) -> list[str]:
    bar_hex = palette.card if state_hex == palette.border_strong else state_hex
    inner = max(1, width - PANEL_INSET)

    def row(left: str, tail: str, fill_hex: str, edge_hex: str) -> str:
        fill = f"\x1b[{bg_ansi(fill_hex)}m"
        left = clip_cells(left, inner - (cell_width(tail) + 2 if tail else 0))
        text = left + " " * (inner - cell_width(left) - cell_width(tail)) + tail
        # Styled pieces end in a full reset, which would also drop the fill.
        text = text.replace("\x1b[0m", f"\x1b[0m{fill}")
        return f"\x1b[{bg_ansi(edge_hex)}m {fill}  {text}   \x1b[0m"

    if right and cell_width(title) + cell_width(right) + 2 > inner:
        right = ""
    if title:
        head = panel_head(palette, state_hex)
        lines = [row(title, right, head, head if bar_hex == palette.card else bar_hex)]
        right = ""
    else:
        lines = []
    for text in body:
        # An untitled panel carries its note at the end of the first row.
        tail = right if right and cell_width(text) + cell_width(right) + 2 <= inner else ""
        lines.append(row(text, tail, palette.card, bar_hex))
        right = ""
    if pad and body:
        blank = row("", "", palette.card, bar_hex)
        lines.insert(1 if title else 0, blank)
        lines.append(blank)
    return lines


def box_lines(
    body: list[str],
    width: int,
    *,
    border_hex: str,
    title: str = "",
    right: str = "",
    use_color: bool = True,
    ascii_only: bool = False,
    palette: ApsaraPalette | None = None,
    pad: bool = False,
) -> list[str]:
    """``body`` in a panel exactly ``width`` cells wide.

    With a ``palette`` and colour the panel is a solid fill: no line characters,
    which many terminals draw with gaps between rows. Without colour it falls
    back to a line-drawn box. ``pad`` leaves a blank row above and below the
    text of a solid panel. ``title`` and ``right`` are already-styled labels.
    """
    if palette is not None and use_color:
        return _solid_panel(body, max(8, width), palette, border_hex, title, right, pad)
    g = box_glyphs(ascii_only)
    width = max(6, width)
    inner = width - 4
    ellipsis = "." if ascii_only else "…"

    def edge(text: str) -> str:
        return sgr(text, fg_ansi(border_hex), use_color=use_color)

    room = width - 6  # corners, one dash and one space on each side of the title
    if right and cell_width(title) + cell_width(right) + 4 > room:
        right = ""
    title = clip_cells(title, room, ellipsis)
    top = edge(g.top_left + g.horizontal)
    used = 2
    if title:
        top += f" {title} "
        used += cell_width(title) + 2
    tail = f" {right} " if right else ""
    fill = width - used - cell_width(tail) - 2
    top += edge(g.horizontal * fill) + tail + edge(g.horizontal + g.top_right)

    lines = [top]
    for row in body:
        row = clip_cells(row, inner, ellipsis)
        lines.append(f"{edge(g.vertical)} {row}{' ' * (inner - cell_width(row))} {edge(g.vertical)}")
    lines.append(edge(g.bottom_left + g.horizontal * (width - 2) + g.bottom_right))
    return lines


def pixel_activity_wave(
    tick: int,
    accent_hex: str,
    bg_hex: str,
    *,
    use_color: bool = True,
    ascii_only: bool = False,
    animate: bool = True,
) -> str:
    """Calm 3-pixel wave activity indicator mirroring Desktop ``PixelActivityWave``."""
    if ascii_only:
        frames = ("*..", ".*.", "..*")
        glyph = frames[tick % 3] if animate else "***"
        return sgr(glyph, fg_ansi(accent_hex), use_color=use_color)
    if not use_color:
        if not animate:
            return "▪▪▪"
        hi = tick % 3
        return "".join("▪" if i == hi else "▫" for i in range(3))

    pieces: list[str] = []
    for i in range(3):
        if animate:
            phase = (tick * 0.52) - i * 0.9
            pulse = (math.sin(phase) + 1.0) * 0.5
        else:
            pulse = 0.92 if i == 1 else 0.48
        alpha = 0.28 + pulse * 0.72
        blended = blend_hex(accent_hex, bg_hex, alpha)
        glyph = "▪" if pulse >= 0.42 else "▫"
        pieces.append(f"\033[{fg_ansi(blended)}m{glyph}\033[0m")
    return "".join(pieces)


def keycap(label: str, palette: ApsaraPalette, *, use_color: bool = True) -> str:
    """Compact keycap chip mirroring Desktop ``_KeyCap``."""
    if not use_color:
        return f"[{label}]"
    return sgr(
        f" {label} ",
        "1",
        fg_ansi(palette.ink_secondary),
        bg_ansi(palette.subtle_strong),
        use_color=True,
    )


def time_of_day_greeting(hour: Optional[int] = None, name: str = "") -> str:
    """Warm greeting matching Desktop ``AppStrings.greetingForHour``."""
    h = datetime.now().hour if hour is None else hour
    if h < 12:
        prefix = "Good morning"
    elif h < 18:
        prefix = "Good afternoon"
    else:
        prefix = "Good evening"
    clean = name.strip()
    return f"{prefix}, {clean}" if clean else prefix


# ── Ambient Bayer-dithered ASCII Topography (Desktop InteractivePixelAsciiCanvas) ──

_SPARSE_CODE = (".", ":", ";", ",", "`", "~", "-", "_", "/", "\\", "|", "^")
_MID_CODE = (
    "=", "+", "<", ">", "(", ")", "[", "]", "{", "}", "?", "!", "*", "0", "1",
    "a", "b", "c", "d", "e", "f", "x", "/", "\\", ":", ";",
)
_DENSE_CODE = (
    "@", "%", "#", "&", "$", "!", "?", "{", "}", "[", "]", "<", ">", "=",
    "0", "1", "7", "9", "A", "F", "X", "~", "^", "*", "/", "\\",
)
_BAYER_4X4 = (
    (0, 8, 2, 10),
    (12, 4, 14, 6),
    (3, 11, 1, 9),
    (15, 7, 13, 5),
)


def _cell_hash(col: int, row: int) -> int:
    n = ((col * 374761393) ^ (row * 668265263)) & 0xFFFFFFFF
    n = ((n ^ (n >> 13)) * 1274126177) & 0xFFFFFFFF
    return (n ^ (n >> 16)) & 0x7FFFFFFF


def topography_region_fragments(
    *,
    region_x: int,
    region_y: int,
    region_w: int,
    region_h: int,
    total_cols: int,
    total_rows: int,
    palette: ApsaraPalette,
    phase: float = 0.0,
    use_color: bool = True,
    enabled: bool = True,
    sanctuary_rx: Optional[float] = None,
    sanctuary_ry: Optional[float] = None,
) -> list[tuple[str, str]]:
    """Render a rectangular slice of Desktop's Bayer-dithered ASCII topography.

    Uses the exact organic 3-wave field, 4x4 Bayer ordered dithering, elliptical
    sanctuary mask around the center welcome card, and blended Gold / Azure /
    InkMuted glyphs from ``InteractivePixelAsciiCanvas`` in ``apsara_widgets.dart``.
    Returns Prompt Toolkit ``StyleAndTextTuples`` where every cell explicitly
    carries ``palette.canvas`` as its background so non-black terminal profiles
    never bleed through.
    """
    if region_w <= 0 or region_h <= 0:
        return []

    bg_style = f"bg:{palette.canvas}" if use_color else ""
    if not enabled or not use_color or total_cols < 86 or total_rows < 24:
        blank_row = " " * region_w
        out: list[tuple[str, str]] = []
        for r in range(region_h):
            out.append((bg_style, blank_row))
            if r + 1 < region_h:
                out.append(("", "\n"))
        return out

    is_dark = palette.mode == "dark"
    base_ink = palette.ink_muted if is_dark else palette.ink_faint
    inv_w = 1.0 / max(1, total_cols)
    inv_h = 1.0 / max(1, total_rows)
    cx_global = total_cols * 0.5
    cy_global = total_rows * 0.48
    rx = sanctuary_rx if sanctuary_rx is not None else min(total_cols * 0.36, 40.0)
    ry = sanctuary_ry if sanctuary_ry is not None else min(total_rows * 0.30, 13.0)
    inv_rx = 1.0 / max(1.0, rx)
    inv_ry = 1.0 / max(1.0, ry)
    slow_phase = phase * 0.26

    # Keep corners cleanly painted with canvas background (tests & visual polish).
    fragments: list[tuple[str, str]] = []
    for local_r in range(region_h):
        r = region_y + local_r
        ny = (r + 0.5) * inv_h
        sy = (r + 0.5 - cy_global) * inv_ry
        sy_sq = sy * sy
        horizon_bias = ny * ny * 0.34 + (1.0 - ny) * 0.08
        ny_w1 = ny * 2.5 + slow_phase
        ny_w2 = -ny * 4.6 - slow_phase * 0.72
        ny_w3 = ny * 7.0 + math.cos(ny * 3.3 + slow_phase * 0.5)
        bayer_row = _BAYER_4X4[r & 3]

        run_style = ""
        run_chars: list[str] = []

        def flush_run() -> None:
            if run_chars:
                fragments.append((run_style, "".join(run_chars)))
                run_chars.clear()

        for local_c in range(region_w):
            c = region_x + local_c
            # Keep every second column open for breathing room matching Desktop's 13x16 cell grid.
            if (c & 1) == 1 or (r == 0 and c == 0) or (r >= total_rows - 2 and c >= total_cols - 1):
                cell_style = bg_style
                ch = " "
            else:
                nx = (c + 0.5) * inv_w
                w1 = math.sin(nx * 5.0 + ny_w1)
                w2 = math.cos(nx * 3.0 + ny_w2)
                w3 = math.sin(nx * 4.6 + ny_w3)
                corner_bias = abs(nx - 0.5) * 0.42
                raw_field = (w1 * 0.32 + w2 * 0.28 + w3 * 0.20) * 0.5 + 0.40 + horizon_bias + corner_bias

                sx = (c + 0.5 - cx_global) * inv_rx
                s_dist_sq = sx * sx + sy_sq
                if s_dist_sq <= 0.78:
                    sanctuary = 0.0
                elif s_dist_sq >= 2.10:
                    sanctuary = 1.0
                else:
                    u = max(0.0, min(1.0, (math.sqrt(s_dist_sq) - 0.883) / 0.566))
                    sanctuary = u * u * (3.0 - 2.0 * u)

                bayer = (bayer_row[(c >> 1) & 3] / 16.0 - 0.5) * 0.14
                density = max(0.0, min(1.0, (raw_field + bayer) * sanctuary))
                if density < 0.30:
                    cell_style = bg_style
                    ch = " "
                else:
                    norm = max(0.0, min(1.0, (density - 0.30) / 0.70))
                    h = _cell_hash(c >> 1, r)
                    if norm < 0.38:
                        ch = _SPARSE_CODE[h % len(_SPARSE_CODE)]
                    elif norm < 0.72:
                        ch = _MID_CODE[h % len(_MID_CODE)]
                    else:
                        ch = _DENSE_CODE[h % len(_DENSE_CODE)]

                    is_gold = (h % 3 == 0) or raw_field > 0.82
                    is_azure = (h % 6 == 1)
                    color_base = palette.thinking if is_azure else palette.accent if is_gold else base_ink
                    band = max(1, min(6, round(norm * 6))) / 6.0
                    if is_dark:
                        alpha = (0.09 + band * 0.19) if (is_gold or is_azure) else (0.05 + band * 0.14)
                    else:
                        alpha = (0.11 + band * 0.21) if (is_gold or is_azure) else (0.07 + band * 0.16)
                    blended_fg = blend_hex(color_base, palette.canvas, alpha)
                    cell_style = f"fg:{blended_fg} bg:{palette.canvas}"

            if cell_style != run_style:
                flush_run()
                run_style = cell_style
            run_chars.append(ch)

        flush_run()
        if local_r + 1 < region_h:
            fragments.append(("", "\n"))

    return fragments


# ── Cached Git status helper for Top Bar & Status Strip ──────────────────────


class GitStatusCache:
    """Lightweight TTL-cached Git branch + modified file count reader."""

    def __init__(self, workspace_root: Path, ttl_seconds: float = 2.5) -> None:
        self.workspace_root = workspace_root
        self.ttl_seconds = ttl_seconds
        self._last_checked: float = 0.0
        self._branch: Optional[str] = None
        self._dirty_count: int = 0

    def snapshot(self, *, force: bool = False) -> tuple[Optional[str], int]:
        now = time.monotonic()
        if not force and self._last_checked and (now - self._last_checked) < self.ttl_seconds:
            return self._branch, self._dirty_count
        self._last_checked = now
        self._branch, self._dirty_count = read_git_status_summary(self.workspace_root)
        return self._branch, self._dirty_count

    def invalidate(self) -> None:
        self._last_checked = 0.0


def read_git_status_summary(workspace_root: Path) -> tuple[Optional[str], int]:
    """Return ``(branch_name, dirty_file_count)`` or ``(None, 0)`` outside Git."""
    try:
        proc = subprocess.run(
            ["git", "--no-optional-locks", "-C", str(workspace_root), "status", "--porcelain=v1", "-b"],
            capture_output=True,
            text=True,
            timeout=0.4,
            check=False,
        )
    except Exception:
        return None, 0
    if proc.returncode != 0 or not proc.stdout:
        return None, 0

    lines = proc.stdout.splitlines()
    branch: Optional[str] = None
    dirty = 0
    for idx, line in enumerate(lines):
        if idx == 0 and line.startswith("## "):
            header = line[3:].strip()
            if header.startswith("No commits yet on "):
                branch = header[len("No commits yet on "):].strip()
            elif header.startswith("HEAD "):
                branch = "HEAD"
            else:
                branch = header.split("...", 1)[0].split(" ", 1)[0].strip() or None
        elif line.strip():
            dirty += 1
    return branch, dirty
