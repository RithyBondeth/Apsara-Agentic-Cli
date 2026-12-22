import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from io import StringIO
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

try:
    import termios
    import tty
    import select as _select
except ImportError:
    termios = None
    tty = None
    _select = None

try:
    import msvcrt
except ImportError:
    msvcrt = None

import re as _re
from apsara_cli.shared.text import format_rich_text_lines, truncate_text
from apsara_cli.shared.mascot import ApsaraMascot, ascii_required
from apsara_cli.shared.theme import (
    ApsaraPalette,
    KHMER_DUSK,
    bg_ansi,
    blend_hex,
    fg_ansi,
    normalize_theme_mode,
    palette_for_mode,
    pixel_activity_wave,
    pixel_divider,
    pixel_led,
    pygments_style_for_mode,
    rich_theme_for_mode,
)


# ── Terminal helpers ──────────────────────────────────────────────────────────

def terminal_width(default: int = 96) -> int:
    return shutil.get_terminal_size((default, 24)).columns


def default_use_color() -> bool:
    return sys.stdout.isatty() and os.environ.get("NO_COLOR") is None


# ── Theme ─────────────────────────────────────────────────────────────────────

def _spinner_ramp(start_hex: str, mid_hex: str, end_hex: str) -> list[str]:
    steps = [
        blend_hex(start_hex, mid_hex, i / 4.0) for i in range(5)
    ] + [
        blend_hex(mid_hex, end_hex, i / 4.0) for i in range(1, 5)
    ] + [mid_hex]
    return [fg_ansi(c) for c in steps]


@dataclass
class Theme:
    """Named color roles for the entire CLI, grounded in Desktop ApsaraTokens."""

    palette: ApsaraPalette = KHMER_DUSK

    body: str = fg_ansi(KHMER_DUSK.ink)
    muted: str = f"2;{fg_ansi(KHMER_DUSK.ink_muted)}"
    dim: str = fg_ansi(KHMER_DUSK.ink_faint)
    heading: str = f"1;{fg_ansi(KHMER_DUSK.accent)}"
    accent: str = f"1;{fg_ansi(KHMER_DUSK.accent)}"

    success: str = fg_ansi(KHMER_DUSK.success)
    info_text: str = fg_ansi(KHMER_DUSK.ink_secondary)
    warning_text: str = fg_ansi(KHMER_DUSK.accent_hover)
    error_text: str = fg_ansi(KHMER_DUSK.danger)
    blocked_text: str = fg_ansi(KHMER_DUSK.warning)

    info_bg: str = bg_ansi(KHMER_DUSK.thinking)
    ok_bg: str = bg_ansi(KHMER_DUSK.success)
    warn_bg: str = bg_ansi(KHMER_DUSK.warning)
    error_bg: str = bg_ansi(KHMER_DUSK.danger)
    status_bg: str = bg_ansi(KHMER_DUSK.accent)
    blocked_bg: str = bg_ansi(KHMER_DUSK.warning)
    spinner_bg: str = bg_ansi(KHMER_DUSK.thinking)
    muted_bg: str = bg_ansi(KHMER_DUSK.border_strong)

    assistant_label: str = f"2;{fg_ansi(KHMER_DUSK.accent)}"
    user_label: str = f"2;{fg_ansi(KHMER_DUSK.thinking)}"

    turn_separator: str = f"2;{fg_ansi(KHMER_DUSK.border_strong)}"
    border: str = fg_ansi(KHMER_DUSK.border_strong)

    palette_thinking: list[str] = field(default_factory=lambda: _spinner_ramp(
        KHMER_DUSK.thinking, KHMER_DUSK.accent, KHMER_DUSK.thinking,
    ))
    palette_executing: list[str] = field(default_factory=lambda: _spinner_ramp(
        KHMER_DUSK.accent, KHMER_DUSK.accent_hover, KHMER_DUSK.warning,
    ))
    palette_writing: list[str] = field(default_factory=lambda: _spinner_ramp(
        KHMER_DUSK.success, KHMER_DUSK.accent, KHMER_DUSK.success,
    ))

    content_width: int = 84

    @classmethod
    def from_palette(cls, palette: ApsaraPalette, content_width: int = 84) -> "Theme":
        return cls(
            palette=palette,
            body=fg_ansi(palette.ink),
            muted=f"2;{fg_ansi(palette.ink_muted)}",
            dim=fg_ansi(palette.ink_faint),
            heading=f"1;{fg_ansi(palette.accent)}",
            accent=f"1;{fg_ansi(palette.accent)}",
            success=fg_ansi(palette.success),
            info_text=fg_ansi(palette.ink_secondary),
            warning_text=fg_ansi(palette.warning),
            error_text=fg_ansi(palette.danger),
            blocked_text=fg_ansi(palette.warning),
            info_bg=bg_ansi(palette.thinking),
            ok_bg=bg_ansi(palette.success),
            warn_bg=bg_ansi(palette.warning),
            error_bg=bg_ansi(palette.danger),
            status_bg=bg_ansi(palette.accent),
            blocked_bg=bg_ansi(palette.warning),
            spinner_bg=bg_ansi(palette.thinking),
            muted_bg=bg_ansi(palette.border_strong),
            assistant_label=f"2;{fg_ansi(palette.accent)}",
            user_label=f"2;{fg_ansi(palette.thinking)}",
            turn_separator=f"2;{fg_ansi(palette.border_strong)}",
            border=fg_ansi(palette.border_strong),
            palette_thinking=_spinner_ramp(palette.thinking, palette.accent, palette.thinking),
            palette_executing=_spinner_ramp(palette.accent, palette.accent_hover, palette.warning),
            palette_writing=_spinner_ramp(palette.success, palette.accent, palette.success),
            content_width=content_width,
        )

    def spinner_palette(self, message: str) -> list[str]:
        m = message.lower()
        if any(w in m for w in ("writ", "creat", "updat", "file", "saving")):
            return self.palette_writing
        if any(w in m for w in ("run", "execut", "command", "bash", "scan")):
            return self.palette_executing
        return self.palette_thinking


DEFAULT_THEME = Theme()

# Shared default dark surface used by transcript cards and the TUI's composer
# (Desktop ApsaraTokens.dark.bg000 / card).
PANEL_BACKGROUND_HEX = KHMER_DUSK.card
PANEL_BACKGROUND_ANSI = bg_ansi(KHMER_DUSK.card)


_PROMPT_TOKEN_RE = _re.compile(r"(^|[\s(])(@[\w./\-]+|/[a-z][a-z0-9\-_]*)")


def highlight_prompt_tokens(
    text: str,
    palette: ApsaraPalette,
    *,
    use_color: bool = True,
    base_fg: Optional[str] = None,
    bg_code: str = "",
) -> str:
    """Highlight ``@file`` mentions (Azure) and ``/commands`` (Gold) like Desktop."""
    if not use_color:
        return text
    base_code = base_fg or fg_ansi(palette.ink)
    bg_part = f";{bg_code}" if bg_code else ""
    parts: list[str] = []
    cursor = 0
    for match in _PROMPT_TOKEN_RE.finditer(text):
        prefix = match.group(1) or ""
        token = match.group(2) or ""
        start = match.start() + len(prefix)
        if start > cursor:
            parts.append(f"\033[{base_code}{bg_part}m{text[cursor:start]}\033[0m")
        is_slash = token.startswith("/")
        tok_fg = fg_ansi(palette.accent if is_slash else palette.thinking)
        tok_bg_hex = blend_hex(
            palette.accent if is_slash else palette.thinking,
            palette.user_bubble,
            0.16 if palette.mode == "dark" else 0.14,
        )
        parts.append(f"\033[1;{tok_fg};{bg_ansi(tok_bg_hex)}m{token}\033[0m")
        cursor = match.end()
    if cursor < len(text):
        parts.append(f"\033[{base_code}{bg_part}m{text[cursor:]}\033[0m")
    return "".join(parts) if parts else f"\033[{base_code}{bg_part}m{text}\033[0m"


# Blanket approval is intentionally allowlisted to reversible workspace
# changes. Unknown and newly added actions therefore require an explicit
# decision until they have been reviewed here.
_BLANKET_APPROVAL_ACTIONS = frozenset({
    "create_directory",
    "write_to_file",
    "edit_file",
    "replace_file_lines",
    "delete_file",
    "move_file",
    "replace_symbol",
    "remember_project_note",
    "undo_checkpoint",
    "undo_turn",
})


def action_allows_blanket_approval(action: str) -> bool:
    return action in _BLANKET_APPROVAL_ACTIONS


_BRAILLE = ["⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏"]

# Default Desktop-aligned accent shortcuts (Khmer Dusk dark defaults; ConsoleUI
# methods read live from ``self.palette`` so Light/Dark switches apply everywhere).
_THOUGHT = fg_ansi(KHMER_DUSK.thinking)
_BRIGHT = fg_ansi(KHMER_DUSK.ink)


def _fmt_elapsed(seconds: float) -> str:
    if seconds < 60:
        return f"{seconds:.1f}s"
    return f"{int(seconds // 60)}m{int(seconds % 60):02d}s"


def error_rows(tip: str = "", actions: Optional[list[tuple[str, str]]] = None) -> list[tuple[str, str]]:
    """Next-step rows for an error card; ``tip`` is used when there are no actions."""
    rows = [(cmd.strip(), text.strip()) for cmd, text in (actions or []) if cmd.strip() or text.strip()]
    if not rows and tip:
        rows = [("", tip)]
    return rows


# ── Action description helpers ────────────────────────────────────────────────

def describe_action(
    action: str, payload: dict[str, Any]
) -> tuple[str, Optional[str], Optional[str], Optional[str], Optional[str], Optional[str]]:
    if action == "write_to_file":
        path = payload.get("display_path") or payload.get("path", "<unknown>")
        preview = payload.get("content_preview")
        title = f"Create file {path}" if payload.get("is_new_file") else f"Update file {path}"
        return (
            title,
            preview if isinstance(preview, str) else None,
            payload.get("diff_preview") if isinstance(payload.get("diff_preview"), str) else None,
            payload.get("diff_full") if isinstance(payload.get("diff_full"), str) else None,
            payload.get("diff_editor") if isinstance(payload.get("diff_editor"), str) else None,
            path,
        )

    if action == "create_directory":
        path = payload.get("display_path") or payload.get("path", "<unknown>")
        return (f"Create directory {path}", None, None, None, None, path)

    if action == "edit_file":
        path = payload.get("display_path") or payload.get("path", "<unknown>")
        preview = payload.get("replacement_preview")
        if payload.get("replace_all"):
            count = payload.get("occurrences", "?")
            title = f"Edit {path} ({count} occurrences)"
        else:
            title = f"Edit {path}"
        return (
            title,
            preview if isinstance(preview, str) else None,
            payload.get("diff_preview") if isinstance(payload.get("diff_preview"), str) else None,
            payload.get("diff_full") if isinstance(payload.get("diff_full"), str) else None,
            payload.get("diff_editor") if isinstance(payload.get("diff_editor"), str) else None,
            path,
        )

    if action == "replace_file_lines":
        path = payload.get("display_path") or payload.get("path", "<unknown>")
        preview = payload.get("replacement_preview")
        return (
            f"Replace lines {payload.get('start_line', '?')}-{payload.get('end_line', '?')} in {path}",
            preview if isinstance(preview, str) else None,
            payload.get("diff_preview") if isinstance(payload.get("diff_preview"), str) else None,
            payload.get("diff_full") if isinstance(payload.get("diff_full"), str) else None,
            payload.get("diff_editor") if isinstance(payload.get("diff_editor"), str) else None,
            path,
        )

    if action == "delete_file":
        path = payload.get("display_path") or payload.get("path", "<unknown>")
        preview = payload.get("content_preview")
        return (
            f"Delete file {path}",
            preview if isinstance(preview, str) else None,
            None, None, None, path,
        )

    if action == "move_file":
        src = payload.get("display_path") or payload.get("path", "<unknown>")
        dest = payload.get("display_dest") or payload.get("dest_path", "<unknown>")
        overwrites = payload.get("overwrites", False)
        title = f"Move {src} → {dest}" + (" (overwrites existing)" if overwrites else "")
        return (title, None, None, None, None, src)

    if action == "run_bash_command":
        command = payload.get("command", "")
        cwd = payload.get("cwd", "")
        preview = f"$ {command}"
        if cwd:
            preview += f"\n  in {cwd}"
        return ("Run command", preview, None, None, None, None)

    if action == "start_process":
        command = payload.get("command", "")
        return ("Start background process", f"$ {command}", None, None, None, None)

    if action == "stop_process":
        return (f"Stop background process {payload.get('process_id', '')}?", None, None, None, None, None)

    if action == "undo_checkpoint":
        return (f"Restore checkpoint {payload.get('checkpoint_id', 'latest')}?", None, None, None, None, None)

    if action == "undo_turn":
        if payload.get("force"):
            return (f"Force rollback of agent turn {payload.get('turn_id', 'latest')}?",
                    "This overwrites conflicting edits made after the turn. Review /diff first.", None, None, None, None)
        return (f"Roll back agent turn {payload.get('turn_id', 'latest')}?", None, None, None, None, None)

    if action == "export_diagnostic_content":
        count = payload.get("message_count", 0)
        return (
            "Include conversation and tool content in diagnostics?",
            f"This bundle will include content from {count} message(s). "
            "Recognizable credentials are still redacted, but you must review every file before sharing.",
            None,
            None,
            None,
            None,
        )

    if action == "remember_project_note":
        return ("Save this note to project memory?", str(payload.get("note", "")), None, None, None, None)

    if action == "mcp_tool_call":
        import json
        arguments = json.dumps(payload.get("arguments", {}), ensure_ascii=False, indent=2)
        return (f"Allow external MCP action {payload.get('tool', '')}?", arguments, None, None, None, None)

    if action == "trust_workspace_code":
        path = payload.get("display_path") or payload.get("path", "<unknown>")
        if payload.get("kind") == "mcp":
            title = (
                f"Trust MCP server '{payload.get('server', path)}' from this project? "
                "It will be launched as a subprocess."
            )
        else:
            lines = payload.get("line_count")
            suffix = f" ({lines} lines)" if isinstance(lines, int) else ""
            title = (
                f"Trust and execute local plugin {path}{suffix}? "
                "This code comes from the project, not from you."
            )
        preview = payload.get("source_preview") or payload.get("command_preview")
        return (
            title,
            preview if isinstance(preview, str) else None,
            None, None, None, path,
        )

    return (f"Approve action: {action}", None, None, None, None, None)


# ── ConsoleUI ─────────────────────────────────────────────────────────────────

class ConsoleUI:
    def __init__(
        self,
        use_color: bool,
        auto_approve: bool = False,
        typing_delay: float = 0.008,
        theme: Optional[Theme] = None,
    ):
        self.use_color = use_color
        self.auto_approve = auto_approve
        self.approve_all = auto_approve
        self.typing_delay = typing_delay if sys.stdout.isatty() and not os.environ.get("CI") else 0.0
        self.theme = theme or DEFAULT_THEME
        self.mascot = ApsaraMascot()

        self.hidden_events: list[Any] = []
        self.latest_hidden_events: list[Any] = []
        self.current_turn_hidden_events: list[Any] = []
        self.work_notice_shown = False

        self._turn_outcome: str = ""
        self._thought_pending: bool = False
        self._turn_started_at: float = time.monotonic()

        self.log_file: Optional[Path] = None
        self._logging_attempted: bool = False

        self._session_prompt_tokens: int = 0
        self._session_completion_tokens: int = 0
        self._session_total_tokens: int = 0
        self._session_cached_tokens: int = 0
        self._session_cache_creation_tokens: int = 0
        self._session_reasoning_tokens: int = 0
        self._session_estimated_tokens: int = 0
        self._session_provider_reported_calls: int = 0
        self._session_unreported_calls: int = 0
        self._session_interrupted_calls: int = 0
        self._session_auxiliary_calls: int = 0
        self._session_model_usage: dict[str, dict[str, Any]] = {}
        self._latest_rate_limits: dict[str, Any] = {}
        self._session_cost_usd: float = 0.0
        self._session_has_unpriced_usage: bool = False
        self._session_uses_list_pricing: bool = False
        self._session_uses_promotional_pricing: bool = False
        self._context_tokens: int = 0
        self._context_budget: int = 0
        self._run_budget: dict[str, Any] = {}
        self._budget_warning_shown = False

        self.spinner_message = "Apsara is working"
        self.spinner_stop_event = threading.Event()
        self.spinner_thread: Optional[threading.Thread] = None
        self.spinner_lock = threading.Lock()
        self._spinner_start_time: float = 0.0
        self._spinner_frame_index: int = 0
        self._spinner_color_index: int = 0
        self._spinner_rows: int = 0
        self._stream_buffer: list[str] = []

    def _mascot_changed(self) -> None:
        """TUI subclasses repaint without writing into the transcript."""

    def _theme_changed(self) -> None:
        """TUI subclasses refresh styles and cached cards when theme flips."""

    @property
    def palette(self) -> ApsaraPalette:
        return getattr(self.theme, "palette", KHMER_DUSK)

    def set_theme_mode(self, mode: str, *, config_theme: Any = None) -> ApsaraPalette:
        """Switch live between Khmer Dusk (dark) and Angkor Sandstone (light)."""
        canonical = normalize_theme_mode(mode)
        new_palette = palette_for_mode(canonical)
        new_theme = Theme.from_palette(new_palette, content_width=self.theme.content_width)
        if config_theme is not None:
            config_theme.apply_to(new_theme)
        self.theme = new_theme
        self._theme_changed()
        return new_palette

    def toggle_theme_mode(self, *, config_theme: Any = None) -> ApsaraPalette:
        target = "light" if self.palette.mode == "dark" else "dark"
        return self.set_theme_mode(target, config_theme=config_theme)

    def fg(self, hex_color: str) -> str:
        return fg_ansi(hex_color)

    def bg(self, hex_color: str) -> str:
        return bg_ansi(hex_color)

    def set_mascot_state(self, state: str) -> None:
        if self.mascot.set_state(state):
            self._mascot_changed()

    def on_agent_event(self, event: dict[str, Any]) -> None:
        if self.mascot.observe(event):
            self._mascot_changed()

    def _ensure_log_file(self) -> None:
        if self._logging_attempted:
            return
        self._logging_attempted = True
        try:
            log_dir = Path.cwd() / ".apsara" / "logs"
            log_dir.mkdir(parents=True, exist_ok=True)
            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            self.log_file = log_dir / f"session_{timestamp}.log"
            with self.log_file.open("a", encoding="utf-8") as f:
                f.write(f"--- Session started at {datetime.now()} ---\n")
        except Exception:
            self.log_file = None

    def log_event(self, category: str, title: str, detail: str = "") -> None:
        self._ensure_log_file()
        if not self.log_file:
            return
        try:
            with self.log_file.open("a", encoding="utf-8") as f:
                timestamp = datetime.now().strftime("%H:%M:%S")
                f.write(f"[{timestamp}] [{category.upper()}] {title}\n")
                if detail:
                    indented = "\n".join(f"  | {line}" for line in detail.splitlines())
                    f.write(f"{indented}\n")
        except Exception:
            pass

    # ── Low-level styling ─────────────────────────────────────────────────────

    def style(self, text: str, *codes: str) -> str:
        if not self.use_color or not codes:
            return text
        return f"\033[{';'.join(codes)}m{text}\033[0m"

    def badge(self, text: str, fg_code: str = "30", bg_code: str = "47") -> str:
        if not self.use_color:
            return f"[{text.upper()}]"
        return self.style(f" {text.upper()} ", "1", fg_code, bg_code)

    def muted(self, text: str) -> str:
        return self.style(text, self.theme.muted)

    def dim(self, text: str) -> str:
        return self.style(text, self.theme.dim)

    # ── Output primitives ─────────────────────────────────────────────────────

    def print_line(self, text: str = "") -> None:
        self.stop_spinner()
        print(text)

    def print_block(self, text: str, color_code: Optional[str] = None) -> None:
        for raw_line in text.splitlines() or [""]:
            line = f"  {raw_line}"
            self.print_line(self.style(line, color_code) if color_code else line)

    def content_width(self, fallback: Optional[int] = None) -> int:
        w = fallback or self.theme.content_width
        return max(44, min(w, terminal_width() - 8))

    def _print_typed(self, prefix: str, content: str, color_code: str, delay: float) -> None:
        self.stop_spinner()
        if not delay or not sys.stdout.isatty() or os.environ.get("CI"):
            print(f"{prefix}{self.style(content, color_code)}")
            return
        ansi_open = f"\033[{color_code}m" if color_code and self.use_color else ""
        ansi_close = "\033[0m" if color_code and self.use_color else ""
        sys.stdout.write(prefix + ansi_open)
        sys.stdout.flush()
        for char in content:
            sys.stdout.write(char)
            sys.stdout.flush()
            time.sleep(delay)
        sys.stdout.write(ansi_close + "\n")
        sys.stdout.flush()

    def redraw_block(self, prev_line_count: int, new_lines: list[str]) -> None:
        """
        Redraw a fixed block of ``prev_line_count`` previously-printed lines
        in place, replacing them with ``new_lines``. Used by interactive
        inline pickers (e.g. /models) so navigation stays inline in the
        current terminal UI instead of opening a separate full-screen view —
        the same idea as the spinner's \\r redraw, just multi-line.
        """
        self.stop_spinner()
        if prev_line_count and self.use_color and sys.stdout.isatty():
            sys.stdout.write(f"\033[{prev_line_count}A")
        for line in new_lines:
            sys.stdout.write(f"\r\033[2K{line}\n")
        sys.stdout.flush()

    def _print_box_line(self, left: str, content: str, right: str, color_code: str = "") -> None:
        self.stop_spinner()
        if color_code:
            print(f"  {self.style(left, color_code)}{content}{self.style(right, color_code)}")
        else:
            print(f"  {left}{content}{right}")

    # ── Rich text renderer ────────────────────────────────────────────────────

    def _markdown_card_lines(
        self,
        text: str,
        *,
        width: Optional[int] = None,
        timestamp: Optional[str] = None,
    ) -> list[str]:
        """Format a Markdown response in a Desktop-aligned editorial card."""
        from rich.text import Text

        p = self.palette
        card_bg_ansi = bg_ansi(p.card)
        panel_width = max(4, width or self.content_width())
        card_width = max(2, panel_width - 2)
        body_width = max(1, card_width - 1)
        horizontal_padding = min(3, max(0, (body_width - 1) // 2))
        render_width = max(1, body_width - (horizontal_padding * 2))
        markdown_lines = self.markdown_lines(text, render_width)

        rail = self.style("▌", fg_ansi(p.accent), bg_ansi(p.accent))
        foreground = fg_ansi(p.ink)
        # Terminal cells cannot use a smaller font, so keep card metadata
        # compact and faint instead of letting it compete with the message.
        timestamp = timestamp or datetime.now().strftime("%I:%M").lstrip("0")

        def card_line(content: str = "") -> str:
            visual_width = Text.from_ansi(content).cell_len
            content += " " * max(render_width - visual_width, 0)
            if self.use_color:
                content = content.replace(
                    "\033[0m", f"\033[0m\033[{foreground};{card_bg_ansi}m"
                )
            gutter = " " * horizontal_padding
            return (
                f"  {rail}"
                f"{self.style(gutter + content + gutter, foreground, card_bg_ansi)}"
            )

        lines = [card_line(" " * render_width)]
        for line in markdown_lines:
            lines.append(card_line(line))
        lines.append(card_line(" " * render_width))
        footer = f"apsara  {timestamp}"[:render_width].ljust(render_width)
        if self.use_color:
            footer = self.style(footer, "2", fg_ansi(p.ink_faint)).replace(
                "\033[0m", f"\033[0m\033[{card_bg_ansi}m"
            )
        lines.extend([card_line(footer), card_line(" " * render_width)])
        return lines

    def markdown_lines(self, text: str, width: int) -> list[str]:
        """Render Markdown to ANSI lines exactly ``width`` cells wide or less."""
        from rich.console import Console
        from rich.markdown import Markdown

        p = self.palette
        rendered = StringIO()
        console = Console(
            file=rendered,
            force_terminal=self.use_color,
            color_system="truecolor" if self.use_color else None,
            theme=rich_theme_for_mode(p.mode),
            width=max(1, width),
            # Rich 15 ignores an explicit width on a dumb terminal unless a
            # height is also supplied. Pin both so text never spills into the
            # sidebar in captured terminals or CI.
            height=25,
            legacy_windows=False,
        )
        body = text.strip() or "_No response content._"
        console.print(Markdown(body, code_theme=pygments_style_for_mode(p.mode)))
        return rendered.getvalue().rstrip("\n").splitlines() or [""]

    def render_markdown_panel(self, text: str) -> None:
        """Render an assistant response in the shared filled panel."""
        for line in self._markdown_card_lines(text):
            self.print_line(line)

    def render_rich_text(self, text: str, typing_delay: float = 0.0) -> None:
        def _highlight_code(src: str, lang: str) -> list[str]:
            if not lang or not self.use_color:
                return src.splitlines()
            try:
                from pygments import highlight
                from pygments.lexers import get_lexer_by_name
                from pygments.formatters import TerminalTrueColorFormatter
                lexer = get_lexer_by_name(lang, stripall=False)
                formatted = highlight(
                    src,
                    lexer,
                    TerminalTrueColorFormatter(style=pygments_style_for_mode(self.palette.mode)),
                )
                return formatted.rstrip("\n").splitlines()
            except Exception:
                return src.splitlines()

        p = self.palette
        width = self.content_width()
        lines = format_rich_text_lines(text, width)
        in_code_block = False
        code_lines: list[str] = []
        current_lang = ""

        def flush_code(lines_buf: list[str], lang: str) -> None:
            if not lines_buf:
                return
            highlighted = _highlight_code("\n".join(lines_buf), lang)
            bar = self.style("▌", fg_ansi(p.border_strong), bg_ansi(p.border_strong))
            self.print_line(f"  {bar} {self.style(lang, fg_ansi(p.accent))}" if lang else f"  {bar}")
            for cl in highlighted:
                fallback = self.style(cl, fg_ansi(p.ink_secondary)) if not lang else cl
                print(f"  {bar} {fallback}")

        for item in lines:
            line_type = item[0]
            line = item[1] if len(item) > 1 else ""

            if line_type == "code_start":
                current_lang = line
                in_code_block = True
                continue
            if line_type == "code":
                code_lines.append(line)
                continue
            if in_code_block:
                flush_code(code_lines, current_lang)
                code_lines = []
                current_lang = ""
                in_code_block = False

            if line_type == "blank":
                self.print_line()
            elif line_type == "heading":
                self.print_line()
                self.print_line(f"  {self.style(line, self.theme.heading)}")
            elif line_type == "list":
                self._print_typed("  ", line, fg_ansi(p.ink_secondary), typing_delay * 0.5)
            else:
                self._print_typed("  ", line, self.theme.body, typing_delay)

        if code_lines:
            flush_code(code_lines, current_lang)

    def render_diff_text(self, diff_text: str) -> None:
        p = self.palette
        for raw_line in diff_text.splitlines() or [""]:
            if raw_line.startswith(("---", "+++")):
                self.print_line(f"  {self.style(raw_line, '1', fg_ansi(p.accent))}")
            elif raw_line.startswith("@@"):
                self.print_line(f"  {self.style(raw_line, fg_ansi(p.diff_hunk))}")
            elif raw_line.startswith("+") and not raw_line.startswith("+++"):
                self.print_line(
                    f"  {self.style(raw_line, fg_ansi(p.diff_add_fg), bg_ansi(p.diff_add_bg))}"
                )
            elif raw_line.startswith("-") and not raw_line.startswith("---"):
                self.print_line(
                    f"  {self.style(raw_line, fg_ansi(p.diff_del_fg), bg_ansi(p.diff_del_bg))}"
                )
            elif raw_line.startswith("... ["):
                self.print_line(f"  {self.muted(raw_line)}")
            else:
                self.print_line(f"  {self.style(raw_line, fg_ansi(p.ink_secondary))}")

    def render_side_by_side_diff(self, old_text: str, new_text: str) -> None:
        import difflib
        p = self.palette
        width = self.content_width()
        half_w = max(12, (width // 2) - 4)

        old_lines = old_text.splitlines()
        new_lines = new_text.splitlines()

        sm = difflib.SequenceMatcher(None, old_lines, new_lines)

        bc = fg_ansi(p.border_strong)
        header_old = self.badge("original", fg_ansi(p.diff_del_fg), bg_ansi(p.diff_del_bg))
        header_new = self.badge("proposed", fg_ansi(p.diff_add_fg), bg_ansi(p.diff_add_bg))

        sep = self.style(" │ ", bc)
        self.print_line(f"  {header_old}{' ' * max(1, half_w - 10)}{sep}{header_new}")
        self.print_line(f"  {self.style('─' * half_w + '─┼─' + '─' * half_w, bc)}")

        for tag, i1, i2, j1, j2 in sm.get_opcodes():
            if tag == 'equal':
                for i, j in zip(range(i1, i2), range(j1, j2)):
                    left = old_lines[i][:half_w].ljust(half_w)
                    right = new_lines[j][:half_w].ljust(half_w)
                    print(f"  {self.dim(left)}{sep}{self.dim(right)}")
            elif tag == 'replace':
                max_len = max(i2 - i1, j2 - j1)
                for k in range(max_len):
                    left_idx = i1 + k
                    right_idx = j1 + k
                    left_val = old_lines[left_idx] if left_idx < i2 else ""
                    right_val = new_lines[right_idx] if right_idx < j2 else ""

                    left_styled = (
                        self.style(left_val[:half_w].ljust(half_w), fg_ansi(p.diff_del_fg), bg_ansi(p.diff_del_bg))
                        if left_val else " " * half_w
                    )
                    right_styled = (
                        self.style(right_val[:half_w].ljust(half_w), fg_ansi(p.diff_add_fg), bg_ansi(p.diff_add_bg))
                        if right_val else " " * half_w
                    )
                    print(f"  {left_styled}{sep}{right_styled}")
            elif tag == 'delete':
                for i in range(i1, i2):
                    left = self.style(old_lines[i][:half_w].ljust(half_w), fg_ansi(p.diff_del_fg), bg_ansi(p.diff_del_bg))
                    print(f"  {left}{sep}{' ' * half_w}")
            elif tag == 'insert':
                for j in range(j1, j2):
                    right = self.style(new_lines[j][:half_w].ljust(half_w), fg_ansi(p.diff_add_fg), bg_ansi(p.diff_add_bg))
                    print(f"  {' ' * half_w}{sep}{right}")

        self.print_line(f"  {self.style('─' * half_w + '─┴─' + '─' * half_w, bc)}")

    # ── Spinner ───────────────────────────────────────────────────────────────

    def spinner_enabled(self) -> bool:
        return sys.stdout.isatty() and os.environ.get("CI") is None

    def _shimmer(self, text: str, frame_idx: int, bright: str) -> str:
        """A highlight window sweeping across ``text`` in the palette's hue."""
        if not self.use_color:
            return text
        base = fg_ansi(self.palette.ink_muted)
        window = 5
        span = len(text) + window * 2
        pos = frame_idx % span
        out: list[str] = []
        for i, ch in enumerate(text):
            if pos - window <= i <= pos:
                out.append(self.style(ch, "1", bright))
            else:
                out.append(self.style(ch, base))
        return "".join(out)

    def compose_spinner_line(self, frame_idx: int) -> str:
        """One frame of the thinking animation: colored spinner + shimmering
        message + pulsing dots + elapsed. Shared by the classic REPL (which
        \\r-redraws it) and the TUI (which paints it into the chat pane)."""
        p = self.palette
        palette = self.theme.spinner_palette(self.spinner_message)
        frame = _BRAILLE[frame_idx % len(_BRAILLE)]
        color = palette[frame_idx % len(palette)]
        spin = self.style(frame, "1", color) if self.use_color else frame

        msg = self._shimmer(self.spinner_message, frame_idx, bright=color)
        dots = "·" * (1 + (frame_idx // 4) % 3)
        dots_styled = self.style(dots.ljust(3), fg_ansi(p.ink_faint))

        elapsed_str = ""
        if self._spinner_start_time:
            elapsed = time.monotonic() - self._spinner_start_time
            if elapsed >= 2:
                elapsed_str = self.style(f" {elapsed:.0f}s", fg_ansi(p.ink_faint))

        return f"{spin} {msg} {dots_styled}{elapsed_str}"

    def _spinner_worker(self) -> None:
        frame_idx = 0
        while not self.spinner_stop_event.is_set():
            with self.spinner_lock:
                lines = self.compose_activity_lines(frame_idx)
                sys.stdout.write("\r" + (f"\033[{self._spinner_rows - 1}A" if self._spinner_rows > 1 else ""))
                sys.stdout.write("\n".join("\033[2K" + line for line in lines))
                self._spinner_rows = len(lines)
                sys.stdout.flush()
            frame_idx += 1
            if self.spinner_stop_event.wait(0.08):
                break

    def compose_activity_lines(self, frame_idx: int = 0) -> list[str]:
        """Show a Desktop-aligned single status line with a 3-pixel activity wave."""
        if not self.mascot.enabled:
            return [f"  {self.compose_spinner_line(frame_idx)}"]
        from rich.text import Text

        p = self.palette
        message = self.spinner_message
        if self.mascot.state in {"waiting", "retrying", "verifying", "speaking"}:
            message = self.mascot.label()
        elapsed = time.monotonic() - self._spinner_start_time if self._spinner_start_time else 0
        plain_terminal = ascii_required()
        max_msg_w = max(1, self.content_width() - 9)
        text = Text(message)
        if elapsed >= 2 and self.mascot.state not in {"waiting", "retrying"}:
            text.append(f" {elapsed:.0f}s")
        text.truncate(max_msg_w, overflow="ellipsis")
        msg_str = text.plain.replace("…", ".") if plain_terminal else text.plain

        active = self.mascot.state not in {"waiting", "retrying"}
        state_hex = {
            "thinking": p.thinking,
            "verifying": p.thinking,
            "speaking": p.thinking,
            "working": p.accent,
            "waiting": p.warning,
            "retrying": p.warning,
            "success": p.success,
            "error": p.danger,
        }.get(self.mascot.state, p.accent)
        wave = pixel_activity_wave(
            frame_idx,
            state_hex,
            p.canvas,
            use_color=self.use_color,
            ascii_only=plain_terminal,
            animate=active and self.mascot.animation,
        )
        return [f"  {wave} {self.style(msg_str, fg_ansi(p.ink_secondary))}"]

    def start_spinner(self, message: str) -> None:
        self.spinner_message = message
        if not self.spinner_enabled():
            p = self.palette
            self.print_notice(
                "work",
                f"{message}...",
                fg_ansi(p.accent_ink),
                bg_ansi(p.accent),
                fg_ansi(p.ink_secondary),
            )
            return
        if self.spinner_thread and self.spinner_thread.is_alive():
            return
        self._spinner_start_time = time.monotonic()
        self._spinner_rows = 0
        self.spinner_stop_event.clear()
        self.spinner_thread = threading.Thread(target=self._spinner_worker, daemon=True)
        self.spinner_thread.start()

    def stop_spinner(self) -> None:
        if not self.spinner_thread:
            return
        self.spinner_stop_event.set()
        self.spinner_thread.join(timeout=0.3)
        with self.spinner_lock:
            sys.stdout.write("\r" + (f"\033[{self._spinner_rows - 1}A" if self._spinner_rows > 1 else ""))
            sys.stdout.write("\n".join("\033[2K" for _ in range(max(1, self._spinner_rows))))
            if self._spinner_rows > 1:
                sys.stdout.write(f"\033[{self._spinner_rows - 1}A")
            sys.stdout.write("\r")
            sys.stdout.flush()
        self._spinner_rows = 0
        self.spinner_thread = None

    def update_spinner_action(self, action: str) -> None:
        with self.spinner_lock:
            self.spinner_message = action

    def note_working(self, message: str = "Apsara is working") -> None:
        if self.work_notice_shown:
            return
        self.start_spinner(message)
        self.work_notice_shown = True

    # ── Turn structure ────────────────────────────────────────────────────────

    def print_turn_separator(self, turn: int = 0) -> None:
        # OpenCode stacks turns with whitespace only — no ruled separators.
        self.stop_spinner()
        print()

    def print_rule(self, text: str = "") -> None:
        w = min(terminal_width(), 88)
        p = self.palette
        if text:
            side = max((w - len(text) - 6) // 2, 2)
            left = pixel_divider(side, p, bg_hex=p.canvas, use_color=self.use_color, ascii_only=ascii_required())
            right = pixel_divider(side, p, bg_hex=p.canvas, use_color=self.use_color, ascii_only=ascii_required())
            print(f"  {left}  {self.style(text, fg_ansi(p.ink_muted))}  {right}")
        else:
            rule = pixel_divider(max(4, w - 4), p, bg_hex=p.canvas, use_color=self.use_color, ascii_only=ascii_required())
            print(f"  {rule}")

    # ── Notification methods ──────────────────────────────────────────────────

    _NOTICE_ICONS = {
        "info": "•", "status": "•", "work": "•", "tip": "•",
        "ok": "✓", "warn": "!", "error": "■", "blocked": "■",
        "diff": "•", "editor": "•", "get started": "•",
    }
    # Routine notices show just the icon; only attention-worthy ones keep a label.
    _NOTICE_LABELS = {"tip": "Tip", "warn": "Warning", "error": "Error", "blocked": "Blocked"}

    def print_notice(self, label: str, text: str, fg_code: str, bg_code: str, body_color: str) -> None:
        key = label.lower()
        icon_color = bg_code.replace("48;", "38;", 1) if bg_code.startswith("48;") else bg_code
        icon_glyph = self._NOTICE_ICONS.get(key, "•")
        if ascii_required():
            icon_glyph = {"✓": "+", "!": "!", "■": "#"}.get(icon_glyph, "*")
        icon = self.style(icon_glyph, "1", icon_color)
        label_word = self._NOTICE_LABELS.get(key)
        label_part = f"{self.style(label_word, '1', icon_color)} " if label_word else ""
        # Wrap with a hanging indent so long notices never fall back to column 0.
        import textwrap

        first_w = max(12, self.content_width() - 6 - (len(label_word) + 1 if label_word else 0))
        rest_w = max(12, self.content_width() - 6)
        wrapped = textwrap.wrap(text, width=first_w) or [""]
        if len(wrapped) > 1:
            tail = textwrap.wrap(" ".join(wrapped[1:]), width=rest_w)
            wrapped = wrapped[:1] + tail
        self.print_line(f"  {icon} {label_part}{self.style(wrapped[0], body_color)}")
        for line in wrapped[1:]:
            self.print_line(f"    {self.style(line, body_color)}")

    def report_turn_changes(self, checkpoint_id: str, changes: list[dict[str, Any]]) -> None:
        """Files a turn changed, with the checkpoint that can roll them back."""
        self.info(f"Turn checkpoint {checkpoint_id} · rollback with /undo-turn {checkpoint_id}")
        self.print_block("\n".join(
            f"{change.get('action', 'changed'):>8}  {change.get('path', '')}"
            for change in changes
        ))

    def status(self, text: str) -> None:
        p = self.palette
        self.print_notice("status", text, fg_ansi(p.accent_ink), self.theme.status_bg, fg_ansi(p.ink_secondary))

    def info(self, text: str) -> None:
        p = self.palette
        self.print_notice("info", text, fg_ansi(p.ink), self.theme.info_bg, self.theme.info_text)

    def success(self, text: str) -> None:
        p = self.palette
        self.print_notice("ok", text, fg_ansi(p.accent_ink), self.theme.ok_bg, fg_ansi(p.success))

    def warning(self, text: str) -> None:
        p = self.palette
        self.print_notice("warn", text, fg_ansi(p.accent_ink), self.theme.warn_bg, self.theme.warning_text)

    def error(self, text: str) -> None:
        p = self.palette
        self.print_notice("error", text, fg_ansi(p.ink), self.theme.error_bg, self.theme.error_text)

    def error_panel(
        self,
        title: str,
        detail: str = "",
        tip: str = "",
        actions: Optional[list[tuple[str, str]]] = None,
    ) -> None:
        """A solid error card: the problem, then what to do next.

        ``actions`` are ``(command, what it does)`` pairs shown as rows the user
        can copy; an empty command means plain advice. ``tip`` is a fallback
        sentence for callers that have no structured actions.
        """
        self.stop_spinner()
        self.print_line()
        for line in self.error_card_lines(title, detail, error_rows(tip, actions), self.content_width() - 3):
            self.print_line(line)

    def error_body_lines(
        self,
        title: str,
        detail: str,
        rows: list[tuple[str, str]],
        inner_w: int,
        tint: str = "",
    ) -> list[str]:
        """An error's text and next steps, wrapped to ``inner_w`` with no frame."""
        import textwrap as _tw

        p = self.palette

        def text(value: str, *codes: str) -> str:
            return self.style(value, *codes, *([tint] if tint else []))

        lines = [text(chunk, "1", fg_ansi(p.danger)) for chunk in _tw.wrap(title, width=inner_w) or [""]]
        detail_lines: list[str] = []
        for raw in (detail or "").splitlines():
            detail_lines.extend(_tw.wrap(raw, width=inner_w) or [""])
        lines.extend(text(chunk, fg_ansi(p.ink_secondary)) for chunk in detail_lines[:6])
        if rows:
            lines.append("")
            cmd_w = min(28, max((len(cmd) for cmd, _ in rows), default=0))
            arrow = "->" if ascii_required() else "→"
            for cmd, advice in rows:
                if cmd:
                    room = max(8, inner_w - cmd_w - len(arrow) - 3)
                    wrapped = _tw.wrap(advice, width=room) or [""]
                    lead = text(arrow + " ", fg_ansi(p.ink_faint)) + text(cmd.ljust(cmd_w), "1", fg_ansi(p.accent)) + text("  ")
                    lines.append(lead + text(wrapped[0], fg_ansi(p.ink_muted)))
                    for more in wrapped[1:]:
                        lines.append(text(" " * (len(arrow) + 1 + cmd_w + 2) + more, fg_ansi(p.ink_muted)))
                else:
                    lines.extend(text(chunk, fg_ansi(p.ink_muted)) for chunk in _tw.wrap(advice, width=inner_w) or [""])
        return lines

    def error_card_lines(self, title: str, detail: str, rows: list[tuple[str, str]], width: int) -> list[str]:
        """The classic-mode error card: a solid coral bar and a tinted panel."""
        from rich.text import Text

        p = self.palette
        card_w = max(20, width - 2)
        inner_w = max(12, card_w - 1 - 6)  # bar, then three columns of padding each side
        tint = bg_ansi(blend_hex(p.danger, p.canvas, 0.09))
        bar = self.style("▌", fg_ansi(p.danger), bg_ansi(p.danger)) if self.use_color else " "

        def row(styled: str = "") -> str:
            pad = " " * max(0, inner_w - Text.from_ansi(styled).cell_len)
            if not self.use_color:
                return f"  {bar}   {Text.from_ansi(styled).plain}"
            return f"  {bar}\033[{tint}m   \033[0m{styled}\033[{tint}m{pad}   \033[0m"

        body = self.error_body_lines(title, detail, rows, inner_w, tint)
        return [row(), *(row(line) for line in body), row()]

    def blocked(self, text: str) -> None:
        self.print_line()
        self.print_notice("blocked", text, "17", self.theme.blocked_bg, self.theme.blocked_text)

    # ── Input bar ────────────────────────────────────────────────────────────

    def prompt(self, label: str = "you", hint: str = "") -> str:
        # Bare accent bar, matching OpenCode's input box left border.
        p = self.palette
        bar = self.style("▌", fg_ansi(p.accent), bg_ansi(p.accent))
        return f"\n{bar} "

    def session_saved(self, session_path: Path) -> None:
        # Saving is routine and visible through /sessions; keep normal turns
        # focused on the conversation.
        return

    def calculate_session_cost(self) -> Optional[float]:
        """Known session cost, or None if any provider pricing is unknown."""
        if self._session_has_unpriced_usage:
            return None
        return self._session_cost_usd

    def session_cost_label(self) -> str:
        cost = self.calculate_session_cost()
        if cost is None:
            return "provider billed"
        if self._session_uses_promotional_pricing and self._session_uses_list_pricing:
            suffix = " mixed"
        elif self._session_uses_promotional_pricing:
            suffix = " promo"
        else:
            suffix = " list" if self._session_uses_list_pricing else ""
        return f"${cost:.4f}{suffix}"

    def set_context_usage(self, tokens: int, budget: int) -> None:
        self._context_tokens = max(0, int(tokens))
        self._context_budget = max(0, int(budget))

    def usage_snapshot(self) -> dict[str, Any]:
        return {
            "prompt_tokens": self._session_prompt_tokens,
            "completion_tokens": self._session_completion_tokens,
            "total_tokens": self._session_total_tokens,
            "cached_tokens": self._session_cached_tokens,
            "cache_creation_tokens": self._session_cache_creation_tokens,
            "reasoning_tokens": self._session_reasoning_tokens,
            "estimated_input_tokens": self._session_estimated_tokens,
            "provider_reported_calls": self._session_provider_reported_calls,
            "unreported_calls": self._session_unreported_calls,
            "interrupted_calls": self._session_interrupted_calls,
            "auxiliary_calls": self._session_auxiliary_calls,
            "model_usage": self._session_model_usage,
            "rate_limits": self._latest_rate_limits,
        }

    def restore_usage(self, usage_data: dict[str, Any]) -> None:
        """Restore persisted counters without printing another turn summary."""
        from apsara_cli.engine.usage import normalize_usage

        data = normalize_usage(usage_data)
        self._session_prompt_tokens = data["prompt_tokens"]
        self._session_completion_tokens = data["completion_tokens"]
        self._session_total_tokens = data["total_tokens"]
        self._session_cached_tokens = data["cached_tokens"]
        self._session_cache_creation_tokens = data["cache_creation_tokens"]
        self._session_reasoning_tokens = data["reasoning_tokens"]
        self._session_estimated_tokens = data["estimated_input_tokens"]
        self._session_provider_reported_calls = data["provider_reported_calls"]
        self._session_unreported_calls = data["unreported_calls"]
        self._session_interrupted_calls = data["interrupted_calls"]
        self._session_auxiliary_calls = data["auxiliary_calls"]
        raw_models = usage_data.get("model_usage")
        self._session_model_usage = {
            str(model): normalize_usage(tokens)
            for model, tokens in raw_models.items()
            if isinstance(tokens, dict)
        } if isinstance(raw_models, dict) else {}
        self._latest_rate_limits = (
            dict(usage_data["rate_limits"])
            if isinstance(usage_data.get("rate_limits"), dict) else {}
        )
        self._recalculate_session_cost()

    def _recalculate_session_cost(self) -> None:
        from apsara_cli.engine.pricing import pricing_for_model, usage_cost

        self._session_cost_usd = 0.0
        self._session_has_unpriced_usage = False
        self._session_uses_list_pricing = False
        self._session_uses_promotional_pricing = False
        for model, tokens in self._session_model_usage.items():
            if not tokens.get("total_tokens"):
                continue
            known_cost = usage_cost(model, tokens)
            _prices, source = pricing_for_model(model)
            if source.startswith("temporary provider promotion"):
                self._session_uses_promotional_pricing = True
            elif source not in {"local model", "Apsara model registry"}:
                self._session_uses_list_pricing = True
            if known_cost is None:
                self._session_has_unpriced_usage = True
            else:
                self._session_cost_usd += known_cost

    def rate_limit_label(self) -> str:
        limits = self._latest_rate_limits
        parts = []
        if limits.get("remaining_requests") is not None:
            parts.append(f"{limits['remaining_requests']} requests left")
        if limits.get("remaining_tokens") is not None:
            parts.append(f"{limits['remaining_tokens']} tokens left")
        reset = limits.get("reset") or limits.get("retry_after")
        if reset:
            parts.append(f"reset {reset}")
        return " · ".join(parts)

    def usage(self, usage_data: dict[str, Any]) -> None:
        from apsara_cli.engine.usage import add_usage, normalize_usage

        normalized = normalize_usage(usage_data)
        p = normalized["prompt_tokens"]
        c = normalized["completion_tokens"]
        t = normalized["total_tokens"]
        self._session_prompt_tokens     += p
        self._session_completion_tokens += c
        self._session_total_tokens      += t
        self._session_cached_tokens += normalized["cached_tokens"]
        self._session_cache_creation_tokens += normalized["cache_creation_tokens"]
        self._session_reasoning_tokens += normalized["reasoning_tokens"]
        self._session_estimated_tokens += normalized["estimated_input_tokens"]
        self._session_provider_reported_calls += normalized["provider_reported_calls"]
        self._session_unreported_calls += normalized["unreported_calls"]
        self._session_interrupted_calls += normalized["interrupted_calls"]
        self._session_auxiliary_calls += normalized["auxiliary_calls"]
        if normalized.get("rate_limits"):
            self._latest_rate_limits = normalized["rate_limits"]

        model_usage = usage_data.get("model_usage")
        if not isinstance(model_usage, dict):
            model = usage_data.get("apsara_model")
            model_usage = {model: usage_data} if model else {}
        for model, tokens in model_usage.items():
            if not isinstance(tokens, dict):
                continue
            model_total = int(tokens.get("total_tokens") or 0)
            model_estimated = int(
                tokens.get("estimated_input_tokens") or tokens.get("estimated_tokens") or 0
            )
            if model_total <= 0 and model_estimated <= 0:
                continue
            target = self._session_model_usage.setdefault(str(model), {})
            add_usage(target, tokens)
        self._recalculate_session_cost()

        # Usage remains available in the sidebar and through /usage or /status.
        # Printing it after every response makes the operational metadata more
        # prominent than the answer itself.

    def record_interrupted_usage(self, estimated_tokens: int, model: str) -> None:
        """Persist an honest local estimate for a call cancelled mid-stream."""
        from apsara_cli.engine.usage import add_usage

        data = {
            "estimated_input_tokens": max(0, int(estimated_tokens)),
            "unreported_calls": 1,
            "interrupted_calls": 1,
        }
        self._session_estimated_tokens += data["estimated_input_tokens"]
        self._session_unreported_calls += 1
        self._session_interrupted_calls += 1
        add_usage(self._session_model_usage.setdefault(str(model), {}), data)

    # ── Assistant message ─────────────────────────────────────────────────────

    def _print_thought_marker(self) -> None:
        """Desktop-aligned collapsed thinking disclosure shown before the reply."""
        if not self._thought_pending:
            return
        self._thought_pending = False
        elapsed = time.monotonic() - self._turn_started_at
        p = self.palette
        glyph = "-" if ascii_required() else "·"
        self.print_line()
        self.print_line(
            f"  {self.style(glyph + ' Thought for ' + _fmt_elapsed(elapsed), fg_ansi(p.thinking))}"
        )

    def assistant(self, text: str) -> None:
        self._print_thought_marker()
        self.print_line()
        self.render_markdown_panel(text)

    def stream_text_start(self) -> None:
        self._stream_buffer = []

    def stream_text_chunk(self, chunk: str) -> None:
        self._stream_buffer.append(chunk)

    def stream_text_end(self) -> None:
        text = "".join(self._stream_buffer)
        self._stream_buffer = []
        self.stop_spinner()
        self.assistant(text)

    # ── Tool activity (inline compact) ───────────────────────────────────────

    def tool_activity(self, tool_name: str, summary: str) -> None:
        p = self.palette
        icon = pixel_led(p.thinking, use_color=self.use_color, ascii_only=ascii_required())
        name = self.style(tool_name, fg_ansi(p.thinking))
        args = self.dim(f"  {summary}") if summary else ""
        self.print_line(f"    {icon} {name}{args}")

    def tool_result_activity(self, tool_name: str, success: bool, summary: str) -> None:
        p = self.palette
        if success:
            icon = self.style("✓", "1", fg_ansi(p.success))
        else:
            icon = self.style("!" if ascii_required() else "■", "1", fg_ansi(p.danger))
        name = self.style(tool_name, fg_ansi(p.thinking))
        detail = f"  {self.style('· ' + summary, fg_ansi(p.ink_muted))}" if summary else ""
        self.print_line(f"  {icon} {name}{detail}")

    # ── Hidden events log ─────────────────────────────────────────────────────

    def set_turn_outcome(self, outcome: str) -> None:
        self._turn_outcome = outcome

    def begin_turn(self) -> None:
        self.stop_spinner()
        self.spinner_message = "Apsara is thinking"
        self._spinner_start_time = time.monotonic()
        self.last_run_state = "running"
        self.mascot.begin_turn()
        self._mascot_changed()
        self.current_turn_hidden_events = []
        self.work_notice_shown = False
        self._turn_outcome = ""
        self._thought_pending = True
        self._turn_started_at = time.monotonic()
        self._run_budget = {}
        self._budget_warning_shown = False

    def finish_turn(self, model_label: Optional[str] = None, mode: str = "Build") -> None:
        """Record turn details and surface only outcomes that need attention."""
        self.stop_spinner()
        self.mascot.finish_turn(self._turn_outcome, getattr(self, "last_run_state", "completed"))
        self._mascot_changed()
        self.latest_hidden_events = list(self.current_turn_hidden_events)
        count = len(self.latest_hidden_events)

        elapsed_text = _fmt_elapsed(time.monotonic() - self._turn_started_at)

        outcome = self._turn_outcome or "ok"
        if outcome == "ok":
            return

        p = self.palette
        dot_glyph = "*" if ascii_required() else "●"
        if outcome == "error":
            square = self.style(dot_glyph, "1", fg_ansi(p.danger))
        elif outcome == "blocked":
            square = self.style(dot_glyph, "1", fg_ansi(p.warning))
        else:
            square = self.style(dot_glyph, "1", fg_ansi(p.accent))

        tail = [elapsed_text]
        if model_label:
            tail.insert(0, model_label)
        if count:
            plural = "s" if count != 1 else ""
            tail.append(f"{count} step{plural} · /details")
        tail.append(outcome)

        self.print_line()
        self.print_line(
            f"  {square} {self.style(mode, '1', fg_ansi(p.ink))}"
            f" {self.dim('· ' + ' · '.join(tail))}"
        )

    def hide_event(self, kind: str, title: str, detail: str = "") -> None:
        from apsara_cli.shared.types import HiddenCliEvent
        event = HiddenCliEvent(kind=kind, title=title, detail=detail)
        self.current_turn_hidden_events.append(event)
        self.hidden_events.append(event)
        self.hidden_events = self.hidden_events[-80:]

    def show_hidden_events(self) -> None:
        events = self.latest_hidden_events or self.hidden_events[-12:]
        if not events:
            self.info("No hidden internal activity yet.")
            return

        p = self.palette
        self.print_line()
        count = len(events)
        plural = "s" if count != 1 else ""
        self.print_line(
            f"  {self.style('Details', '1', fg_ansi(p.accent))}  "
            f"{self.dim(f'{count} internal step{plural}')}"
        )
        self.print_line()

        bar = self.style("▌", fg_ansi(p.border_strong), bg_ansi(p.border_strong))
        max_detail_w = min(self.content_width() - 4, 72)
        for index, event in enumerate(events, start=1):
            kind_text = self.style(event.kind.upper(), "1", fg_ansi(p.thinking))
            title_text = self.style(event.title, fg_ansi(p.ink))
            self.print_line(f"  {bar} {kind_text}  {title_text}")

            if event.detail:
                for dl in truncate_text(event.detail, max_lines=12, max_chars=900).splitlines():
                    self.print_line(f"  {bar}   {self.style(dl[:max_detail_w], fg_ansi(p.ink_muted))}")

            if index < count:
                self.print_line(f"  {bar}")

    # ── Input confirmation ────────────────────────────────────────────────────

    @contextmanager
    def raw_terminal(self):
        """
        Hold the terminal in raw mode for the duration of the ``with`` block,
        instead of read_single_key()'s default of entering/restoring raw mode
        on every single call. Needed by callers that read several keystrokes
        in a tight loop with rendering in between (e.g. the /models
        arrow-key picker): toggling termios modes between each read opens a
        brief cooked-mode window where the kernel's line discipline can
        buffer an incoming multi-byte escape sequence until it sees a
        newline, instead of delivering it byte-by-byte — no read timeout can
        recover from that, since the bytes just aren't released yet.
        """
        if termios is None or tty is None or not sys.stdin.isatty():
            yield
            return
        file_descriptor = sys.stdin.fileno()
        original_settings = termios.tcgetattr(file_descriptor)
        tty.setraw(file_descriptor)
        try:
            yield
        finally:
            termios.tcsetattr(file_descriptor, termios.TCSADRAIN, original_settings)

    def read_raw_key(self) -> str:
        """
        Read one key (or one escape sequence, e.g. an arrow key) assuming a
        POSIX terminal is already in raw mode — call this only from inside a
        ``with self.raw_terminal():`` block. ``read_single_key()`` is the
        one-shot convenience wrapper around this for callers that just need
        a single keystroke.
        """
        if msvcrt is not None:
            key = msvcrt.getwch()
            if key in {"\x00", "\xe0"}:
                key += msvcrt.getwch()
            return key

        if termios is not None and tty is not None and sys.stdin.isatty():
            file_descriptor = sys.stdin.fileno()
            # Read via the raw fd (os.read), not sys.stdin.read(): Python's
            # buffered TextIOWrapper can slurp an entire multi-byte escape
            # sequence into its own userspace buffer on the very first read,
            # after which select() on the fd correctly reports "no more bytes
            # at the OS level" even though '[' and the final letter are
            # already sitting in Python's buffer — no timeout can fix that
            # mismatch, since the bytes are already gone from the level
            # select() is watching. Reading and select()-ing the same fd
            # keeps both operating in one buffering domain, so a full
            # arrow-key escape sequence (ESC [ A/B/C/D) actually assembles
            # instead of misfiring as a bare-ESC cancel.
            key = os.read(file_descriptor, 1).decode(errors="replace")
            if key == "\x1b" and _select.select([file_descriptor], [], [], 0.08)[0]:
                key += os.read(file_descriptor, 1).decode(errors="replace")
                if _select.select([file_descriptor], [], [], 0.08)[0]:
                    key += os.read(file_descriptor, 1).decode(errors="replace")
            return key

        return input().strip()[:1]

    def read_single_key(self) -> str:
        """One-shot keystroke read: enters raw mode, reads one key (or
        escape sequence), restores the terminal. For a tight loop of several
        reads (e.g. an arrow-key picker), hold `raw_terminal()` across the
        whole loop and call `read_raw_key()` directly instead — see
        model_picker.py."""
        with self.raw_terminal():
            return self.read_raw_key()

    def prompt_confirmation_choice(
        self,
        *,
        allow_view: bool = False,
        allow_editor: bool = False,
        allow_always: bool = True,
    ) -> str:
        p = self.palette
        options = [
            f"{self.badge('↵  allow once', fg_ansi(p.accent_ink), bg_ansi(p.accent))}",
            f"{self.badge('n  deny', fg_ansi(p.ink), bg_ansi(p.danger))}",
        ]
        if allow_always:
            options.append(f"{self.badge('a  allow session', fg_ansi(p.accent_ink), bg_ansi(p.thinking))}")
        if allow_view:
            options.append(f"{self.badge('v  full diff', fg_ansi(p.ink_secondary), bg_ansi(p.subtle_strong))}")
        if allow_editor:
            options.append(f"{self.badge('e  editor', fg_ansi(p.ink_secondary), bg_ansi(p.subtle_strong))}")
        self.print_line(f"  {'  '.join(options)}")

        while True:
            key = self.read_single_key()
            if key in {"", "\r", "\n", "y", "Y"}:
                self.print_line(f"  {self.style('  ↳ approved', fg_ansi(p.success))}")
                return "approve"
            if allow_always and key in {"a", "A"}:
                self.print_line(f"  {self.style('  ↳ always approve enabled', fg_ansi(p.thinking))}")
                return "always"
            if allow_view and key in {"v", "V"}:
                return "view"
            if allow_editor and key in {"e", "E"}:
                return "editor"
            if key in {"n", "N", "\x1b", "q", "Q", "\x03"}:
                self.print_line(f"  {self.style('  ↳ rejected', fg_ansi(p.danger))}")
                return "reject"

    def confirm_action(self, action: str, payload: dict[str, Any]) -> bool:
        allows_blanket = action_allows_blanket_approval(action) and not (
            action == "undo_turn" and payload.get("force")
        )

        if self.approve_all and allows_blanket:
            return True

        if not sys.stdin.isatty():
            if action == "trust_workspace_code":
                self.error(
                    f"{payload.get('display_path', 'This workspace code')} needs approval "
                    "before it can run, but stdin is not interactive. Run `apsara` "
                    "in this project once to review and approve it."
                )
            elif allows_blanket:
                self.error(
                    f"Approval required for {action}, but stdin is not interactive. "
                    "Re-run with --auto-approve if you trust this action."
                )
            else:
                self.error(
                    f"Explicit approval required for {action}, but stdin is not interactive. "
                    "This action is not covered by --auto-approve."
                )
            return False

        p = self.palette
        title, preview, diff_preview, diff_full, diff_editor, path_hint = describe_action(action, payload)
        self.print_line()
        bar = self.style("▌", fg_ansi(p.accent), bg_ansi(p.accent))
        label = self.style("Permission required", "1", fg_ansi(p.accent))
        title_styled = self.style(title, "1", fg_ansi(p.ink))
        self.print_line(f"  {bar} {label}  {title_styled}")

        if diff_preview:
            self.print_line()
            if action in {"edit_file", "replace_file_lines"} and "original_preview" in payload and "replacement_preview" in payload:
                self.render_side_by_side_diff(payload["original_preview"], payload["replacement_preview"])
            else:
                self.render_diff_text(diff_preview)
        elif preview:
            self.print_line()
            self.print_block(truncate_text(preview, max_lines=12, max_chars=900), fg_ansi(p.ink_secondary))

        self.print_line()
        while True:
            choice = self.prompt_confirmation_choice(
                allow_view=bool(diff_full and diff_full != diff_preview),
                allow_editor=bool(diff_editor),
                allow_always=allows_blanket,
            )
            if choice == "view":
                self.print_line()
                self.print_notice("diff", "Full change preview", fg_ansi(p.ink), bg_ansi(p.subtle_strong), fg_ansi(p.ink_secondary))
                self.render_diff_text(diff_full)
                continue
            if choice == "editor":
                self._open_editor_preview(title, diff_editor or diff_full or diff_preview or "", path_hint)
                continue
            if choice == "always":
                if allows_blanket:
                    self.approve_all = True
                # Defensive fallback for custom prompt implementations: an
                # unsupported "always" response becomes approval for this
                # action only, never a blanket grant.
                return True
            return choice == "approve"

    # ── Editor preview ────────────────────────────────────────────────────────

    def resolve_editor_command(self) -> list[str]:
        editor = os.environ.get("VISUAL") or os.environ.get("EDITOR") or "vi"
        try:
            return shlex.split(editor)
        except ValueError:
            return [editor]

    def _open_editor_preview(self, title: str, diff_text: str, path_hint: Optional[str] = None) -> bool:
        if not diff_text.strip():
            self.warning("No diff available to open in an editor.")
            return False

        editor_command = self.resolve_editor_command()
        if not editor_command:
            self.error("No editor command is configured. Set $EDITOR or $VISUAL first.")
            return False

        header_lines = ["Apsara by Bondeth", f"Review: {title}", "Close the editor to return."]
        if path_hint:
            header_lines.append(f"Target: {path_hint}")
        review_text = "\n".join(header_lines) + "\n\n" + diff_text + "\n"

        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", suffix=".diff", prefix="apsara-review-", delete=False,
        ) as temp_file:
            temp_file.write(review_text)
            temp_path = Path(temp_file.name)

        try:
            p = self.palette
            self.print_notice(
                "editor",
                f"Opening in {editor_command[0]}",
                fg_ansi(p.ink),
                bg_ansi(p.subtle_strong),
                fg_ansi(p.ink_secondary),
            )
            subprocess.run(editor_command + [str(temp_path)], check=False)
            return True
        except FileNotFoundError:
            self.error(f"Editor '{editor_command[0]}' not found. Set $EDITOR or $VISUAL.")
            return False
        except Exception as exc:
            self.error(f"Could not open editor preview: {exc}")
            return False
        finally:
            temp_path.unlink(missing_ok=True)

    # ── Misc display helpers ──────────────────────────────────────────────────

    def tool_call(self, name: str, arguments: dict[str, Any]) -> None:
        p = self.palette
        arguments_text = json.dumps(arguments, ensure_ascii=True)
        self.log_event("tool_call", name, arguments_text)
        self.print_line(
            f"  {self.badge('tool', fg_ansi(p.accent_ink), bg_ansi(p.thinking))} "
            f"{self.style(name, fg_ansi(p.thinking))}"
        )
        self.print_block(arguments_text, fg_ansi(p.ink_muted))

    def tool_result(self, result: str) -> None:
        p = self.palette
        self.log_event("tool_result", "Output received", result)
        self.print_line(
            f"  {self.badge('result', fg_ansi(p.accent_ink), bg_ansi(p.success))} "
            f"{self.style('Tool output', fg_ansi(p.ink_secondary))}"
        )
        self.print_block(result, fg_ansi(p.ink_secondary))
