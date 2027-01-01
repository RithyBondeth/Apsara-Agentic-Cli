"""
Full-screen split-pane TUI aligned with Apsara Agentic Desktop's design system:
Khmer Dusk Obsidian (dark) & Angkor Sandstone Parchment (light) themes, Temple
Gold & Celestial Azure accents, Bayer-dithered ambient ASCII topography welcome
sanctuary, live 7-state pixel Apsara mascot in the sidebar and approval card,
framed composer with @file & /command autocomplete, unified Ctrl+K Command
Palette, and Zed/Desktop-inspired header & status strip.

Design note: `TuiConsoleUI` still inherits ConsoleUI's formatting logic and
redirects output into an in-memory responsive transcript buffer that reflows
cleanly on terminal resize and live dark/light theme switches.
"""

from __future__ import annotations

import asyncio
import os
import re
import threading
import time
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable, Optional

from prompt_toolkit.application import Application
from prompt_toolkit.auto_suggest import AutoSuggestFromHistory
from prompt_toolkit.buffer import Buffer
from prompt_toolkit.data_structures import Point
from prompt_toolkit.filters import Condition
from prompt_toolkit.formatted_text import ANSI, fragment_list_width, to_formatted_text
from prompt_toolkit.history import FileHistory
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.keys import Keys
from prompt_toolkit.layout import Layout
from prompt_toolkit.layout.containers import (
    ConditionalContainer,
    DynamicContainer,
    Float,
    FloatContainer,
    HSplit,
    ScrollOffsets,
    VSplit,
    Window,
    WindowAlign,
)
from prompt_toolkit.layout.controls import BufferControl, FormattedTextControl
from prompt_toolkit.layout.dimension import Dimension
from prompt_toolkit.layout.margins import ConditionalMargin, ScrollbarMargin
from prompt_toolkit.layout.menus import CompletionsMenu
from prompt_toolkit.layout.processors import (
    ConditionalProcessor,
    PasswordProcessor,
    Processor,
    Transformation,
)
from prompt_toolkit.styles import DynamicStyle

from apsara_cli.engine.local_models import discover_ollama_models
from apsara_cli.cli.banner import banner_taglines, brand_wordmark, welcome_art
from apsara_cli.cli.chat import (
    build_mode_line,
    build_ui_theme,
    execute_instruction,
    handle_chat_command,
    save_if_needed,
    turn_mode_word,
)
from apsara_cli.cli.input import SlashCompleter, color_depth_for_ui
from apsara_cli.cli.options import resolve_runtime_options
from apsara_cli.cli.session import (
    load_session_messages,
    load_session_usage,
    sanitize_session_name,
)
from apsara_cli.engine.models import (
    MODEL_LEVELS,
    MODEL_LEVEL_LABELS,
    format_context_window,
    is_key_available,
    lookup_model,
    model_availability,
    model_lifecycle,
    model_price_label,
    selectable_models,
)
from apsara_cli.shared import activity
from apsara_cli.shared.mascot import ascii_required
from apsara_cli.shared.theme import (
    GitStatusCache,
    bg_ansi,
    blend_hex,
    PANEL_INSET,
    box_glyphs,
    box_lines,
    build_tui_style,
    cell_width,
    clip_cells,
    fg_ansi,
    panel_head,
    pixel_led,
    time_of_day_greeting,
    topography_region_fragments,
    wrap_cells,
    wrap_styled,
)
from apsara_cli.shared.ui import (
    ConsoleUI,
    _fmt_elapsed,
    action_allows_blanket_approval,
    describe_action,
    error_rows,
    highlight_prompt_tokens,
    terminal_width,
)


_PANEL_GUTTER = 3
_SIDEBAR_CONTENT_WIDTH = 34
_SIDEBAR_TOTAL_WIDTH = _SIDEBAR_CONTENT_WIDTH + (_PANEL_GUTTER * 2)
_MIN_CONVERSATION_WIDTH = 48
_MIN_CARD_PANEL_WIDTH = 8

_QUICK_STARTERS: tuple[tuple[str, str, str], ...] = (
    ("1", "Explain codebase", "Walk me through the architecture and key files of this project."),
    ("2", "Find bugs", "Review this project for subtle bugs or edge cases."),
    ("3", "Write tests", "Suggest and add unit tests for uncovered modules."),
    ("4", "Review diff", "/diff"),
)


_WELCOME_DETAILS = 4  # rows of workspace details beside the quick starters
def _welcome_panel_width(columns: int) -> int:
    """Keep the centered composer inside even very narrow terminals."""
    columns = max(1, columns)
    margin = min(16, max(4, columns // 5), max(columns - 1, 0))
    return max(1, min(104, columns - margin))


def _model_needs_key(model: str) -> bool:
    entry = lookup_model(model)
    return bool(entry and entry.tier != "local" and not is_key_available(entry))


def _shorten_path(path: str, width: int = 29) -> str:
    if len(path) <= width:
        return path
    return "…" if width <= 1 else "…" + path[-(width - 1):]


def _display_workspace_path(workspace_root: Path) -> str:
    home = Path.home()
    try:
        if workspace_root.is_relative_to(home):
            return str(Path("~") / workspace_root.relative_to(home))
    except Exception:
        pass
    return str(workspace_root)


class TurnController:
    """Own the worker event loop so the UI can cancel an active agent task."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._task: Optional[asyncio.Task] = None

    def run(self, coroutine):
        loop = asyncio.new_event_loop()
        task = loop.create_task(coroutine)
        with self._lock:
            self._loop = loop
            self._task = task
        try:
            return loop.run_until_complete(task)
        finally:
            with self._lock:
                self._loop = None
                self._task = None
            loop.run_until_complete(loop.shutdown_asyncgens())
            loop.close()

    def cancel(self) -> bool:
        with self._lock:
            loop, task = self._loop, self._task
        if loop is None or task is None or task.done():
            return False
        loop.call_soon_threadsafe(task.cancel)
        return True


class _ErrorCard:
    """An error shown in a red box, re-laid out on resize or theme change."""

    __slots__ = ("title", "detail", "rows", "rendered_key", "rendered_lines")

    def __init__(self, title: str, detail: str, rows: list[tuple[str, str]]) -> None:
        self.title = title
        self.detail = detail
        self.rows = rows
        self.rendered_key: Optional[tuple[int, str]] = None
        self.rendered_lines: list[str] = []


class _ResponsiveCard:
    """Semantic transcript entry rendered at the pane's current width and theme."""

    __slots__ = (
        "role",
        "text",
        "timestamp",
        "rendered_width",
        "rendered_mode",
        "rendered_lines",
    )

    def __init__(self, role: str, text: str, timestamp: Optional[str] = None) -> None:
        self.role = role
        self.text = text
        self.timestamp = timestamp or datetime.now().strftime("%I:%M").lstrip("0")
        self.rendered_width: Optional[int] = None
        self.rendered_mode: Optional[str] = None
        self.rendered_lines: list[str] = []


_TOOL_TARGET_KEYS = (
    "path", "file_path", "command", "query", "pattern", "search_term",
    "url", "src", "directory", "phase", "name",
)


def _tool_target(arguments: dict[str, Any]) -> str:
    """The one argument that says what a tool call is about (a path, a command...)."""
    for key in _TOOL_TARGET_KEYS:
        value = arguments.get(key)
        if isinstance(value, str) and value.strip():
            return " ".join(value.split())
    return ""


def _clip(text: str, width: int) -> str:
    if width <= 0:
        return ""
    if len(text) <= width:
        return text
    return text[: max(0, width - 1)] + ("." if ascii_required() else "…")


class _ToolEntry:
    __slots__ = ("name", "target", "status", "summary")

    def __init__(self, name: str, target: str) -> None:
        self.name = name
        self.target = target
        self.status = "running"  # running | ok | failed
        self.summary = ""


class _ToolGroup:
    """Consecutive tool calls in one turn, shown in one "Used N tools" box."""

    def __init__(self) -> None:
        self.entries: list[_ToolEntry] = []

    def running(self, name: str) -> Optional[_ToolEntry]:
        return next((e for e in self.entries if e.status == "running" and e.name == name), None)


_BADGE_ROW = re.compile(r"^\s*([A-Z][A-Z &]*[A-Z])\s{2,}(\S.*)$")


class _CommandPanel:
    """A slash command and everything it printed, in one panel."""

    __slots__ = ("command", "note", "lines", "timestamp")

    def __init__(self, command: str, lines: list[str]) -> None:
        self.command = command
        self.timestamp = datetime.now().strftime("%I:%M").lstrip("0")
        self.note = ""
        rows = [row for line in lines for row in line.split("\n")]

        def plain(row: str) -> str:
            return _SGR_CODE.sub("", row)

        while rows and not plain(rows[0]).strip():
            rows.pop(0)
        while rows and not plain(rows[-1]).strip():
            rows.pop()
        # Many commands open with a "HELP  40 commands" badge: the title says that.
        badge = _BADGE_ROW.match(plain(rows[0])) if rows else None
        if badge and len(rows) > 1 and _SGR_CODE.search(rows[0]):
            self.note = badge.group(2).strip()
            rows.pop(0)
            while rows and not plain(rows[0]).strip():
                rows.pop(0)
        indent = min((len(plain(r)) - len(plain(r).lstrip()) for r in rows if plain(r).strip()), default=0)
        self.lines: list[str] = []
        for row in rows:
            if not plain(row).strip():
                if self.lines and self.lines[-1]:
                    self.lines.append("")
                continue
            # Drop the shared indent, which may sit after a colour code.
            skip = indent
            out = ""
            for part in re.split(r"(\x1b\[[0-9;]*m)", row):
                if skip and not part.startswith("\x1b"):
                    cut = min(skip, len(part) - len(part.lstrip(" ")))
                    skip -= cut
                    part = part[cut:]
                out += part
            self.lines.append(out)


_SGR_CODE = re.compile(r"\x1b\[[0-9;]*m")


class _TurnHeader:
    __slots__ = ("timestamp",)

    def __init__(self) -> None:
        self.timestamp = datetime.now().strftime("%I:%M").lstrip("0")


class _TurnFooter:
    """Desktop's turn action bar: outcome, elapsed time, tool count."""

    __slots__ = ("outcome", "elapsed", "tools", "steps", "model_label", "reason", "checkpoint", "changes")

    def __init__(
        self,
        outcome: str,
        elapsed: str,
        tools: int = 0,
        steps: int = 0,
        model_label: Optional[str] = None,
        reason: str = "",
        checkpoint: str = "",
        changes: Optional[list[dict[str, Any]]] = None,
    ) -> None:
        self.checkpoint = checkpoint
        self.changes = changes or []
        self.outcome = outcome
        self.elapsed = elapsed
        self.tools = tools
        self.steps = steps
        self.model_label = model_label
        self.reason = reason


_INLINE_CODE = re.compile(r"`([^`\n]+)`")


class TuiConsoleUI(ConsoleUI):
    """ConsoleUI backend for the full-screen Desktop-aligned TUI."""

    # Verification lands in the turn footer, not as a separate notice.
    turn_footer_reports_verification = True

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.lines: list[str | _ResponsiveCard] = []
        self.app: Optional[Application] = None
        self._passthrough = False
        self._spinner_frame = ""
        self._spinner_tick = 0
        self._spinner_task: Optional[asyncio.Task] = None
        self.sidebar_visible = True
        self.native_confirmation_handler = None
        self._theme_change_callbacks: list[Callable[[], None]] = []
        self._ambient_phase: float = 0.0
        self._header_pending = False
        self._open_tools: Optional[_ToolGroup] = None
        self._last_answer: Optional[_ResponsiveCard] = None
        self._turn_tool_count = 0
        # Files Apsara touched this session, path -> created|modified|deleted.
        self.session_changes: dict[str, str] = {}
        # Set while the composer is asking for a key or a yes/no.
        self.asking = ""

    def content_width(self, fallback: Optional[int] = None) -> int:
        """Use the full conversation pane, stopping at the sidebar."""
        columns = self.terminal_columns()
        sidebar_width = (_SIDEBAR_TOTAL_WIDTH + 1) if self.sidebar_is_rendered() else 0
        available = max(8, columns - sidebar_width)
        if fallback is not None:
            return max(8, min(fallback, available))
        return available

    def terminal_columns(self) -> int:
        columns = terminal_width()
        if self.app is not None:
            try:
                columns = self.app.output.get_size().columns
            except Exception:
                pass
        return max(1, columns)

    def terminal_rows(self) -> int:
        if self.app is not None:
            try:
                return max(1, self.app.output.get_size().rows)
            except Exception:
                pass
        return 24

    def sidebar_is_rendered(self) -> bool:
        required = _SIDEBAR_TOTAL_WIDTH + 1 + _MIN_CONVERSATION_WIDTH
        return self.sidebar_visible and self.terminal_columns() >= required

    def attach(self, app: Application) -> None:
        self.app = app

    def on_theme_change(self, callback: Callable[[], None]) -> None:
        self._theme_change_callbacks.append(callback)

    def _invalidate(self) -> None:
        if self.app is not None:
            try:
                self.app.invalidate()
            except Exception:
                pass

    def _mascot_changed(self) -> None:
        self._invalidate()

    def _theme_changed(self) -> None:
        for item in self.lines:
            if isinstance(item, _ResponsiveCard):
                item.rendered_width = None
                item.rendered_mode = None
        for cb in self._theme_change_callbacks:
            cb()
        self._invalidate()

    async def _mascot_loop(self) -> None:
        """Paint living mascot motion and calm welcome topography drift."""
        while True:
            busy = self.mascot.state in activity.ACTIVE_STATES or self.mascot.state == "success"
            await asyncio.sleep(0.1 if busy else 0.25)
            if self.mascot.animation:
                self._ambient_phase += 0.25
                if self.mascot.enabled:
                    self._invalidate()

    # ── Output primitives ─────────────────────────────────────────────────

    def print_line(self, text: str = "") -> None:
        if self._passthrough or self.app is None:
            super().print_line(text)
            return
        self._stop_spinner_tick()
        # A notice ends the current tool group; later calls start a new one.
        self._open_tools = None
        self.lines.extend(text.split("\n") if text else [""])
        self._invalidate()

    def error_panel(self, title, detail="", tip="", actions=None) -> None:
        if self._passthrough or self.app is None:
            super().error_panel(title, detail, tip, actions)
            return
        self.stop_spinner()
        self._stop_spinner_tick()
        self._open_tools = None
        self.lines.append("")
        self.lines.append(_ErrorCard(title, detail, error_rows(tip, actions)))
        self._invalidate()

    def _box(self, body: list[str], width: int, *, border: str, title: str = "", right: str = "") -> list[str]:
        """A transcript box, indented to line up with the composer."""
        return [
            f"  {line}"
            for line in box_lines(
                body, width - 2, border_hex=border, title=title, right=right,
                use_color=self.use_color, ascii_only=ascii_required(), palette=self.palette, pad=True,
            )
        ]

    def _user_card_lines(self, card: "_ResponsiveCard", width: int) -> list[str]:
        """The user's prompt in a quiet box, with @file and /command highlights."""
        p = self.palette
        inner = max(1, max(8, width - 2) - PANEL_INSET - 2)  # box edges, then the prompt mark
        mark = self.style(">" if ascii_required() else "❯", "1", fg_ansi(p.accent))
        body = []
        for i, line in enumerate(wrap_cells(card.text, inner)):
            styled = highlight_prompt_tokens(
                line, p, use_color=self.use_color, base_fg=fg_ansi(p.ink), bg_code=bg_ansi(p.card),
            )
            body.append(f"{mark if i == 0 else ' '} {styled}")
        return self._box(
            body, width, border=p.border_strong, right=self.style(card.timestamp, fg_ansi(p.ink_faint)),
        )

    def _command_panel_lines(self, panel: "_CommandPanel", width: int) -> list[str]:
        p = self.palette
        inner = max(1, max(8, width - 2) - PANEL_INSET)
        body: list[str] = []
        for line in panel.lines:
            if panel.command.split()[0] == "/diff":
                line = self._diff_line(line)
            body.extend(wrap_styled(line, inner))
        return self._box(
            body, width, border=p.border_strong,
            title=self.style(panel.command, "1", fg_ansi(p.accent)),
            right=self.style(panel.note or panel.timestamp, fg_ansi(p.ink_muted)),
        )

    def _diff_line(self, line: str) -> str:
        p = self.palette
        if line.startswith(("+++", "---", "diff ", "index ")):
            return self.style(line, fg_ansi(p.ink_muted))
        for mark, color in (("+", p.success), ("-", p.danger), ("@@", p.thinking)):
            if line.startswith(mark):
                return self.style(line, fg_ansi(color))
        return line

    def collapse_command(self, command: str, start: int) -> Optional["_CommandPanel"]:
        """Gather what ``command`` printed since ``start`` into one panel."""
        printed = self.lines[start:]
        if not printed or any(not isinstance(item, str) for item in printed):
            return None
        panel = _CommandPanel(command, printed)
        if not panel.lines:
            return None
        self.lines[start:] = [panel]
        self._invalidate()
        return panel

    def print_notice(self, label: str, text: str, fg_code: str, bg_code: str, body_color: str) -> None:
        """One unwrapped line: the transcript wraps it to fit, also after a resize."""
        if self._passthrough or self.app is None:
            super().print_notice(label, text, fg_code, bg_code, body_color)
            return
        color = bg_code.replace("48;", "38;", 1) if bg_code.startswith("48;") else bg_code
        icon = self._NOTICE_ICONS.get(label.lower(), "•")
        if ascii_required():
            icon = {"✓": "+", "!": "!", "■": "#"}.get(icon, "*")
        word = self._NOTICE_LABELS.get(label.lower())
        lead = f"{self.style(word, '1', color)} " if word else ""
        self.print_line(f"  {self.style(icon, '1', color)} {lead}{self.style(' '.join(text.split()), body_color)}")

    def _error_box_lines(self, card: "_ErrorCard", width: int) -> list[str]:
        p = self.palette
        body = self.error_body_lines(card.title, card.detail, card.rows, max(12, width - 2 - PANEL_INSET))
        return self._box(body, width, border=p.danger, title=self.style("Error", "1", fg_ansi(p.danger)))

    # ── Desktop-aligned assistant turn pieces ────────────────────────────

    def _answer_lines(self, text: str, width: int) -> list[str]:
        """An assistant answer sits on the canvas like Desktop's, no card."""
        body_width = max(1, width - 5)
        return [f"     {line}" for line in self.markdown_lines(text, body_width)]

    def _narration_lines(self, text: str, width: int) -> list[str]:
        """Text sent alongside tool calls reads as quiet thinking, not an answer."""
        p = self.palette
        out: list[str] = []
        for seg in wrap_cells(text.strip(), max(1, width - 5)):
            styled = ""
            last = 0
            for match in _INLINE_CODE.finditer(seg):
                styled += self.style(seg[last:match.start()], fg_ansi(p.ink_muted))
                styled += self.style(match.group(1), fg_ansi(p.ink_secondary))
                last = match.end()
            styled += self.style(seg[last:], fg_ansi(p.ink_muted))
            out.append(f"     {styled}")
        return out

    def _turn_header_lines(self, header: _TurnHeader) -> list[str]:
        p = self.palette
        glyph = "*" if ascii_required() else "◆"
        return [
            f"  {self.style(glyph, fg_ansi(p.accent))}  "
            f"{self.style('Apsara', '1', fg_ansi(p.ink))}  "
            f"{self.style(header.timestamp, fg_ansi(p.ink_faint))}"
        ]

    def _tool_group_lines(self, group: _ToolGroup, width: int) -> list[str]:
        p = self.palette
        plain = ascii_required()
        entries = group.entries
        failed = sum(1 for e in entries if e.status == "failed")
        running = [e for e in entries if e.status == "running"]
        waiting = self.mascot.state == "waiting"

        if running:
            frame = self._spinner_frame or ("*" if plain else "●")
            head_glyph = self.style(frame, fg_ansi(p.warning if waiting else p.thinking))
            verb = "Waiting on" if waiting else "Running"
            head = self.style(f"{verb} {running[-1].name}", fg_ansi(p.ink_secondary))
        else:
            head_glyph = ""
            noun = "tool" if len(entries) == 1 else "tools"
            head = self.style(f"Used {len(entries)} {noun}", fg_ansi(p.ink_muted))
        if failed:
            head += self.style(" · ", fg_ansi(p.ink_faint)) + self.style(f"{failed} failed", fg_ansi(p.danger))
        title = f"{head_glyph} {head}" if head_glyph else head
        border = p.warning if waiting and running else p.border_strong
        rows: list[str] = []
        inner = max(8, width - 2) - PANEL_INSET

        name_w = min(18, max(len(e.name) for e in entries))
        avail = max(0, inner - 2 - name_w - 2)
        target_w = min(30, max((len(e.target) for e in entries), default=0))
        target_w = min(target_w, max(0, avail // 2))
        for entry in entries:
            if entry.status == "ok":
                mark = self.style("+" if plain else "✓", fg_ansi(p.success))
            elif entry.status == "failed":
                mark = self.style("!" if plain else "■", fg_ansi(p.danger))
            else:
                mark = self.style(self._spinner_frame or ("o" if plain else "○"), fg_ansi(p.warning if waiting else p.thinking))
            name = self.style(_clip(entry.name, name_w).ljust(name_w), fg_ansi(p.ink))
            row = f"{mark} {name}  "
            used = 0
            if target_w:
                row += self.style(_clip(entry.target, target_w).ljust(target_w), fg_ansi(p.ink_secondary)) + "  "
                used = target_w + 2
            note_w = max(0, avail - used)
            if entry.status == "running":
                note = "awaiting your approval" if waiting and entry is running[-1] else ""
                row += self.style(_clip(note, note_w), fg_ansi(p.warning))
            else:
                color = p.danger if entry.status == "failed" else p.ink_faint
                row += self.style(_clip(entry.summary, note_w), fg_ansi(color))
            rows.append(row)
        return self._box(rows, width, border=border, title=title)

    def _turn_footer_lines(self, footer: _TurnFooter, width: int) -> list[str]:
        p = self.palette
        plain = ascii_required()
        glyph, note, color = {
            "completed_verified": ("+" if plain else "✓", "Verified", p.success),
            "completed_unverified": ("*" if plain else "●", "Changes applied · not verified", p.warning),
            "blocked": ("#" if plain else "■", "Action declined", p.warning),
            "failed": ("!" if plain else "■", "Turn failed", p.danger),
            "cancelled": ("#" if plain else "■", "Stopped", p.ink_muted),
        }.get(footer.outcome, ("*" if plain else "◆", "Done", p.accent))
        meta = [footer.elapsed]
        if footer.tools:
            meta.append(f"{footer.tools} tool" + ("" if footer.tools == 1 else "s"))
        if footer.model_label:
            meta.append(footer.model_label)
        if footer.steps:
            meta.append("/details")
        title = f"{self.style(glyph, '1', fg_ansi(color))} {self.style(note, '1', fg_ansi(color))}"
        details = self.style(" · ".join(meta), fg_ansi(p.ink_muted))
        lines: list[str] = []
        if footer.reason and footer.outcome in {"completed_verified", "completed_unverified"}:
            lines.append(self.style(_clip(footer.reason, max(8, width - 8)), fg_ansi(p.ink_muted)))
        if footer.changes:
            marks = {"created": ("+", p.success), "deleted": ("-", p.danger)}
            shown = footer.changes[:6]
            for change in shown:
                action = str(change.get("action") or "modified")
                mark, mark_color = marks.get(action, ("~", p.warning))
                path = _clip(str(change.get("path") or ""), max(8, width - 14))
                lines.append(f"{self.style(mark, '1', fg_ansi(mark_color))} {self.style(path, fg_ansi(p.ink))}")
            if len(footer.changes) > len(shown):
                lines.append(f"  {self.style(f'+{len(footer.changes) - len(shown)} more · /diff', fg_ansi(p.ink_faint))}")
            if footer.checkpoint:
                lines.append(
                    f"{self.style('/undo-turn ' + footer.checkpoint, fg_ansi(p.accent))}"
                    f"{self.style('  to roll these back', fg_ansi(p.ink_faint))}"
                )
        if not lines:
            return [f"     {title}  {details}"]
        # The details sit in the border when they fit, else as the first row.
        if cell_width(title) + cell_width(details) + 4 > width - 10:
            lines.insert(0, details)
            details = ""
        return self._box(lines, width, border=color, title=title, right=details)

    def rendered_lines(self) -> list[str]:
        """Expand responsive cards using the terminal's current width and theme."""
        rendered: list[str] = []
        card_width = max(_MIN_CARD_PANEL_WIDTH, self.content_width() - 3)
        mode = self.palette.mode
        for item in list(self.lines):
            if isinstance(item, _ResponsiveCard):
                if item.rendered_width != card_width or item.rendered_mode != mode:
                    if item.role == "user":
                        item.rendered_lines = self._user_card_lines(item, card_width)
                    elif item.role == "narration":
                        item.rendered_lines = self._narration_lines(item.text, card_width)
                    else:
                        item.rendered_lines = self._answer_lines(item.text, card_width)
                    item.rendered_width = card_width
                    item.rendered_mode = mode
                rendered.extend(item.rendered_lines)
            elif isinstance(item, _ErrorCard):
                key = (card_width, mode)
                if item.rendered_key != key:
                    item.rendered_lines = self._error_box_lines(item, card_width)
                    item.rendered_key = key
                rendered.extend(item.rendered_lines)
            elif isinstance(item, _ToolGroup):
                rendered.extend(self._tool_group_lines(item, card_width))
            elif isinstance(item, _TurnHeader):
                rendered.extend(self._turn_header_lines(item))
            elif isinstance(item, _TurnFooter):
                rendered.extend(self._turn_footer_lines(item, card_width))
            elif isinstance(item, _CommandPanel):
                rendered.extend(self._command_panel_lines(item, card_width))
            else:
                for line in str(item).split("\n"):
                    rendered.extend(wrap_styled(line, card_width))
        return rendered

    def render_markdown_panel(self, text: str) -> None:
        if self._passthrough or self.app is None:
            super().render_markdown_panel(text)
            return
        self.lines.append(_ResponsiveCard("assistant", text))
        self._invalidate()

    # ── Turn structure: header, narration, tool groups, footer ──────────

    def _live(self) -> bool:
        return not self._passthrough and self.app is not None

    def _ensure_turn_header(self) -> None:
        if self._header_pending:
            self._header_pending = False
            self.lines.extend(["", _TurnHeader()])

    def begin_turn(self) -> None:
        super().begin_turn()
        self._header_pending = True
        self._open_tools = None
        self._last_answer = None
        self._turn_tool_count = 0
        self._turn_changes: tuple[str, list[dict[str, Any]]] = ("", [])
        self.verification_reason = ""

    def assistant(self, text: str) -> None:
        if not self._live():
            super().assistant(text)
            return
        self._thought_pending = False
        self._ensure_turn_header()
        self._open_tools = None
        card = _ResponsiveCard("assistant", text)
        self.lines.extend(["", card])
        self._last_answer = card
        self._invalidate()

    def on_agent_event(self, event: dict[str, Any]) -> None:
        super().on_agent_event(event)
        if self._live() and event.get("type") == "tool_call":
            args = event.get("arguments")
            self._tool_started(
                str(event.get("name") or "tool"),
                args if isinstance(args, dict) else {},
            )

    def _tool_started(self, name: str, arguments: dict[str, Any]) -> _ToolEntry:
        self._ensure_turn_header()
        # Text that arrived with tool calls was narration, not the answer.
        answer = self._last_answer
        if answer is not None and answer.role == "assistant":
            answer.role = "narration"
            answer.rendered_width = None
        self._last_answer = None
        group = self._open_tools
        if group is None:
            group = _ToolGroup()
            self.lines.extend(["", group])
            self._open_tools = group
        entry = _ToolEntry(name, _tool_target(arguments))
        group.entries.append(entry)
        self._turn_tool_count += 1
        self._invalidate()
        return entry

    def tool_result_activity(self, tool_name: str, success: bool, summary: str) -> None:
        if not self._live():
            super().tool_result_activity(tool_name, success, summary)
            return
        group = self._open_tools
        entry = group.running(tool_name) if group is not None else None
        if entry is None:
            entry = self._tool_started(tool_name, {})
        entry.status = "ok" if success else "failed"
        entry.summary = summary
        if success and entry.target and _is_edit_tool(tool_name):
            # Live hint; the checkpoint manifest corrects the action at turn end.
            self.session_changes.setdefault(entry.target, "modified")
        self._invalidate()

    def report_turn_changes(self, checkpoint_id: str, changes: list[dict[str, Any]]) -> None:
        if not self._live():
            super().report_turn_changes(checkpoint_id, changes)
            return
        self._turn_changes = (checkpoint_id, list(changes))
        self.note_session_changes(changes)

    def note_session_changes(self, changes: list[dict[str, Any]]) -> None:
        for change in changes:
            path = str(change.get("path") or "")
            if not path:
                continue
            action = str(change.get("action") or "modified")
            if action == "deleted" and self.session_changes.get(path) == "created":
                self.session_changes.pop(path)  # made and removed again: no net change
            elif self.session_changes.get(path) == "created" and action == "modified":
                continue
            else:
                self.session_changes[path] = action

    def append_turn_footer(self, outcome: str, model_label: Optional[str] = None) -> None:
        started = getattr(self, "_turn_started_at", None) or time.monotonic()
        checkpoint, changes = getattr(self, "_turn_changes", ("", []))
        self._turn_changes = ("", [])
        self._open_tools = None
        self.lines.extend([
            "",
            _TurnFooter(
                outcome,
                _fmt_elapsed(time.monotonic() - started),
                tools=self._turn_tool_count,
                steps=len(self.current_turn_hidden_events),
                model_label=model_label,
                reason=getattr(self, "verification_reason", ""),
                checkpoint=checkpoint,
                changes=changes,
            ),
        ])
        self._invalidate()

    def finish_turn(self, model_label: Optional[str] = None, mode: str = "Build") -> None:
        if not self._live():
            super().finish_turn(model_label=model_label, mode=mode)
            return
        self.stop_spinner()
        self.mascot.finish_turn(self._turn_outcome, getattr(self, "last_run_state", "completed"))
        self._mascot_changed()
        self.latest_hidden_events = list(self.current_turn_hidden_events)
        if self._turn_outcome == "error":
            outcome = "failed"
        elif self._turn_outcome == "blocked":
            outcome = "blocked"
        else:
            outcome = str(getattr(self, "last_run_state", "") or "completed")
        self.append_turn_footer(outcome, model_label)

    def _print_typed(self, prefix: str, content: str, color_code: str, delay: float) -> None:
        if self._passthrough or self.app is None:
            super()._print_typed(prefix, content, color_code, delay)
            return
        self._stop_spinner_tick()
        self.lines.append(f"{prefix}{self.style(content, color_code)}")
        self._invalidate()

    def redraw_block(self, prev_line_count: int, new_lines: list[str]) -> None:
        if self._passthrough or self.app is None:
            super().redraw_block(prev_line_count, new_lines)
            return
        if prev_line_count:
            del self.lines[-prev_line_count:]
        self.lines.extend(new_lines)
        self._invalidate()

    # ── Spinner: asyncio ticker instead of raw-stdout thread ─────────────

    def start_spinner(self, message: str) -> None:
        if self._passthrough or self.app is None:
            super().start_spinner(message)
            return
        self.spinner_message = message
        self._spinner_start_time = time.monotonic()
        self.spinner_stop_event.clear()

        def start_tick() -> None:
            if (
                not self.spinner_stop_event.is_set()
                and (self._spinner_task is None or self._spinner_task.done())
            ):
                self._spinner_task = self.app.create_background_task(self._spinner_loop())

        if self.app.loop is not None:
            self.app.loop.call_soon_threadsafe(start_tick)

    async def _spinner_loop(self) -> None:
        frames = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
        i = 0
        while not self.spinner_stop_event.is_set():
            self._spinner_frame = frames[i % len(frames)]
            self._spinner_tick = i
            i += 1
            self._invalidate()
            await asyncio.sleep(0.08)
        self._spinner_frame = ""
        self._invalidate()

    def _stop_spinner_tick(self) -> None:
        self.spinner_stop_event.set()
        self._spinner_frame = ""

    def stop_spinner(self) -> None:
        if self._passthrough or self.app is None:
            super().stop_spinner()
            return
        self._stop_spinner_tick()
        self._invalidate()

    def update_spinner_action(self, action: str) -> None:
        if self._passthrough or self.app is None:
            super().update_spinner_action(action)
            return
        self.spinner_message = action

    # ── Transcript panels ────────────────────────────────────────────────

    def append_user_message(self, text: str) -> None:
        """Store a user request so it reflows on resize or theme switch."""
        self.lines.append("")
        self.lines.append(_ResponsiveCard("user", text))
        self._invalidate()

    # ── Native confirmation bridge + defensive terminal fallback ─────────

    def read_single_key(self) -> str:
        was = self._passthrough
        self._passthrough = True
        try:
            return super().read_single_key()
        finally:
            self._passthrough = was

    def confirm_action(self, action: str, payload: dict) -> bool:
        if self.native_confirmation_handler is not None and not self._passthrough:
            return bool(self.native_confirmation_handler(action, payload))
        return self._run_passthrough(lambda: super(TuiConsoleUI, self).confirm_action(action, payload))

    def prompt_confirmation_choice(self, **kwargs: Any) -> str:
        return self._run_passthrough(lambda: super(TuiConsoleUI, self).prompt_confirmation_choice(**kwargs))

    def _run_passthrough(self, fn):
        self._passthrough = True
        if self.app is not None:
            try:
                self.app.renderer.erase()
            except Exception:
                pass
        try:
            return fn()
        finally:
            self._passthrough = False
            self._invalidate()


class _ScrollTextControl(FormattedTextControl):
    """Keep scrolling within the text snapshot captured for this render."""

    def create_content(self, width, height):
        content = super().create_content(width, height)
        cursor = content.cursor_position
        content.cursor_position = Point(
            x=cursor.x, y=max(0, min(cursor.y, content.line_count - 1))
        )
        return content


class _PlaceholderProcessor(Processor):
    """Subtle hint text shown inside the composer while empty."""

    def __init__(self, text_provider: Callable[[], str]) -> None:
        self._text_provider = text_provider

    def apply_transformation(self, ti):
        if ti.lineno == 0 and not ti.document.text:
            return Transformation([("class:placeholder", self._text_provider())])
        return Transformation(ti.fragments)


@lru_cache(maxsize=4)
def _scene_fragments(lines: tuple[str, ...]) -> list[tuple[str, str]]:
    """Parse a banner scene once; the welcome screen repaints several times a second."""
    return list(to_formatted_text(ANSI("\n".join(lines))))


def _modal_row(ui: ConsoleUI, text: str, width: int, selected: bool) -> str:
    """One list row in a dialog; the selected one is a solid full-width bar."""
    if not ui.use_color:
        return f"{'>' if selected else ' '} {text}"
    text = clip_cells(text, width - 2, "." if ascii_required() else "…")
    if not selected:
        return f"  {text}"
    p = ui.palette
    fill = f"\x1b[{bg_ansi(panel_head(p, p.border_strong))}m"
    pad = " " * (width - 2 - cell_width(text))
    text = text.replace("\x1b[0m", f"\x1b[0m{fill}")
    return f"\x1b[{bg_ansi(p.accent)}m {fill} {text}{pad}\x1b[0m"


def _framed(
    content: Any,
    title: Callable[[], ANSI] | None = None,
    *,
    style: str,
    border: Callable[[], str],
    plain: bool = False,
    gap_below: bool = False,
    pad_when: Any = None,
    **size: Any,
) -> HSplit:
    """``content`` in the same panel the transcript uses: a title row, a left
    bar in the state colour, and a closing row."""

    def edge(part: str, **kwargs: Any) -> Window:
        """A box line, or in a solid panel the bar (left) or plain fill."""
        def look() -> str:
            if not not plain:
                return border()
            if gap_below and part.startswith("bottom"):
                return "class:surface"  # separates it from the panel underneath
            neutral_title = part == "top_left" and title is not None and border() == "class:box"
            if part in {"top_left", "bottom_left", "left"} and not neutral_title:
                return border().replace("class:box", "class:bar")
            if part.startswith("top") and title is not None:
                return border().replace("class:box", "class:head")
            return style

        glyph = {"left": "vertical", "right": "vertical", "top": "horizontal", "bottom": "horizontal"}.get(part, part)
        return Window(
            char=lambda: " " if not plain else getattr(box_glyphs(ascii_required()), glyph), style=look, **kwargs
        )

    top: list[Any] = [edge("top_left", width=1, height=1)]
    if plain or title is None:
        top.append(edge("top", width=1, height=1))
    if title is not None:
        top.append(Window(
            FormattedTextControl(title, focusable=False), height=1, dont_extend_width=True,
            style=lambda: border().replace("class:box", "class:head") if not plain else style,
        ))
    top += [edge("top", height=1), edge("top_right", width=1, height=1)]
    side = 1 if plain else 2

    def blank_rows() -> list[Any]:
        """A spare row of fill between the edge and the text, when there is room."""
        if pad_when is None:
            return []
        return [ConditionalContainer(
            VSplit([edge("left", width=1), Window(char=" ", style=style), edge("right", width=1)], height=1),
            filter=pad_when,
        )]

    return HSplit([
        VSplit(top, height=1),
        *blank_rows(),
        VSplit([
            edge("left", width=1),
            Window(width=side, char=" ", style=style),
            content,
            Window(width=side, char=" ", style=style),
            edge("right", width=1),
        ]),
        *(blank_rows() if gap_below else []),
        VSplit([
            edge("bottom_left", width=1, height=1),
            edge("bottom", height=1),
            edge("bottom_right", width=1, height=1),
        ], height=1),
    ], style=style, **size)


# ── Sidebar, approval & status line rendering ─────────────────────────


def _mascot_state_color(ui: ConsoleUI) -> str:
    p = ui.palette
    return {
        "idle": p.accent,
        "thinking": p.thinking,
        "working": p.accent,
        "verifying": p.thinking,
        "speaking": p.thinking,
        "waiting": p.warning,
        "retrying": p.warning,
        "success": p.success,
        "unverified": p.warning,
        "blocked": p.warning,
        "error": p.danger,
        "cancelled": p.ink_muted,
    }.get(ui.mascot.state, p.accent)


def _compact_count(n: int) -> str:
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M".replace(".0M", "M")
    if n >= 1000:
        return f"{n / 1000:.1f}k".replace(".0k", "k")
    return str(n)


def _line_meter(ui: ConsoleUI, fraction: float, width: int) -> str:
    """A thin line meter: coloured progress over a quiet track."""
    p = ui.palette
    fraction = max(0.0, min(1.0, fraction))
    filled = round(fraction * width)
    if fraction > 0 and filled == 0:
        filled = 1
    color = p.success if fraction < 0.7 else (p.warning if fraction < 0.9 else p.danger)
    if ui.use_color:  # solid blocks of background colour, so no gaps
        return ui.style(" " * filled, bg_ansi(color)) + ui.style(" " * (width - filled), bg_ansi(p.border_strong))
    glyph = "=" if ascii_required() else "━"
    track = "-" if ascii_required() else "━"
    return ui.style(glyph * filled, fg_ansi(color)) + ui.style(track * (width - filled), fg_ansi(p.border))


def _sidebar_is_tall(ui: ConsoleUI) -> bool:
    """Room for blank rows inside every sidebar panel, the plan included."""
    return ui.terminal_rows() >= 40


def _sidebar_box(ui: ConsoleUI, title: str, rows: list[str], border: Optional[str] = None) -> list[str]:
    p = ui.palette
    return box_lines(
        rows, _SIDEBAR_CONTENT_WIDTH, border_hex=border or p.border_strong,
        title=ui.style(title, "1", fg_ansi(border or p.ink_muted)),
        use_color=ui.use_color, ascii_only=ascii_required(), palette=p, pad=_sidebar_is_tall(ui),
    ) + _panel_gap(ui)


def _panel_gap(ui: ConsoleUI) -> list[str]:
    """Solid panels need a blank row between them; line-drawn ones do not."""
    return [""] if ui.use_color else []


_EDIT_TOOL_WORDS = ("edit", "write", "replace", "create", "patch", "move", "delete")
_PLAN_PHASES = ("explore", "implement", "verify", "review")


def _is_edit_tool(name: str) -> bool:
    lowered = name.lower()
    return any(word in lowered for word in _EDIT_TOOL_WORDS)


def _sidebar_status(ui: TuiConsoleUI) -> list[str]:
    """One line for what Apsara is doing, and the running tool under it."""
    p = ui.palette
    if ui.asking:
        dot = "*" if ascii_required() else "●"
        return [ui.style(f"{dot} {ui.asking}", "1", fg_ansi(p.warning))]
    state = ui.mascot.state
    color = _mascot_state_color(ui)
    led = pixel_led(color, use_color=ui.use_color, ascii_only=ascii_required())
    if state in activity.ACTIVE_STATES:
        verb, detail, _tool = _activity_state(ui)
        started = getattr(ui, "_turn_started_at", None) or time.monotonic()
        secs = int(time.monotonic() - started)
        clock = f"{secs}s" if secs < 60 else f"{secs // 60}m {secs % 60:02d}s"
        out = [f"{led} {ui.style(verb, '1', fg_ansi(color))}  {ui.style(clock, fg_ansi(p.ink_faint))}"]
        if detail:
            out.append(f"  {ui.style(_clip(detail, _SIDEBAR_CONTENT_WIDTH - PANEL_INSET - 2), fg_ansi(p.ink_muted))}")
        return out
    return [f"{led} {ui.style(ui.mascot.label(), '1', fg_ansi(color))}"]


def _sidebar_attention(ui: TuiConsoleUI, entry: Any, context_frac: float) -> list[tuple[str, str, str]]:
    """(colour, message, command) for things that need the user, worst first."""
    p = ui.palette
    notes: list[tuple[str, str, str]] = []
    if entry is not None and entry.tier != "local" and not is_key_available(entry):
        notes.append((p.danger, f"No {entry.provider} key", f"/key set {entry.provider}"))
    if context_frac >= 0.8:
        notes.append((p.danger if context_frac >= 0.9 else p.warning, "Context almost full", "/clear"))
    budget = ui._run_budget
    if budget:
        for used, limit, what in (
            (budget["steps_used"], budget["step_limit"], "steps"),
            (budget["tool_calls_used"], budget["tool_call_limit"], "tool calls"),
            (budget["reported_usage"] + budget["estimated_usage"], budget["usage_limit"], "turn tokens"),
        ):
            if limit and used / limit >= 0.8:
                notes.append((p.warning, f"{int(used / limit * 100)}% of {what} used", "/details"))
    return notes


def _sidebar_text(
    ui: TuiConsoleUI,
    options: Any,
    current_model: str,
    session_label: str,
    history: list[dict[str, Any]],
    session_started: str,
    git_cache: Optional[GitStatusCache] = None,
) -> ANSI:
    """A quiet sidebar: only what changes while Apsara works.

    Everything else lives behind a command: /status (tokens, cost), /model,
    /session, /details (turn limits). The status bar already carries the
    branch, path, model and mode.
    """
    from apsara_cli import __version__

    p = ui.palette
    plain = ascii_required()
    ink = fg_ansi(p.ink)
    sec = fg_ansi(p.ink_secondary)
    muted = fg_ansi(p.ink_muted)
    faint = fg_ansi(p.ink_faint)
    gold = fg_ansi(p.accent)
    width = _SIDEBAR_CONTENT_WIDTH - PANEL_INSET  # inside the box edges

    body: list[str] = [""]  # level with the first message

    body.extend(box_lines(
        _sidebar_status(ui), _SIDEBAR_CONTENT_WIDTH, border_hex=p.border_strong,
        title=brand_wordmark(ui), right=ui.style("v" + __version__, muted),
        use_color=ui.use_color, ascii_only=plain, palette=p, pad=_sidebar_is_tall(ui),
    ))
    body.extend(_panel_gap(ui))

    # ── Context ─────────────────────────────────────────────────────────
    entry = lookup_model(current_model)
    context_tokens = ui._context_tokens
    context_budget = ui._context_budget or (entry.context_window if entry else 0)
    context_frac = context_tokens / context_budget if context_budget else 0.0
    if context_budget:
        pct = min(100, int(context_frac * 100))
        rows = [
            f"{_line_meter(ui, context_frac, width - 5)} {ui.style(f'{pct}%'.rjust(4), sec)}",
            f"{ui.style(_compact_count(context_tokens), ink)}"
            f"{ui.style(f' of {_compact_count(context_budget)} tokens', faint)}",
        ]
    else:
        rows = [f"{ui.style(_compact_count(context_tokens), ink)}{ui.style(' tokens', faint)}"]
    body.extend(_sidebar_box(ui, "Context", rows))

    # ── Plan: the engine's phases while a turn runs ─────────────────────
    budget = ui._run_budget
    phase = str(budget.get("phase") or "") if budget and ui.mascot.state in activity.ACTIVE_STATES else ""
    if phase:
        rows = []
        current = _PLAN_PHASES.index(phase) if phase in _PLAN_PHASES else len(_PLAN_PHASES)
        for i, name in enumerate(_PLAN_PHASES):
            if i < current:
                mark, style = ("+" if plain else "✓"), fg_ansi(p.success)
                label = ui.style(name.title(), muted)
            elif i == current:
                mark, style = ("*" if plain else "●"), fg_ansi(_mascot_state_color(ui))
                label = ui.style(name.title(), "1", ink)
            else:
                mark, style = ("o" if plain else "○"), faint
                label = ui.style(name.title(), faint)
            rows.append(f"{ui.style(mark, style)} {label}")
        body.extend(_sidebar_box(ui, "Plan", rows))

    # ── Changes this session ────────────────────────────────────────────
    changes = list(ui.session_changes.items())
    if changes:
        rows = []
        marks = {"created": ("+", p.success), "deleted": ("-", p.danger)}
        limit = max(3, min(10, ui.terminal_rows() - 26))
        for path, action in changes[-limit:]:
            mark, color = marks.get(action, ("~", p.warning))
            rows.append(f"{ui.style(mark, '1', fg_ansi(color))} {ui.style(_shorten_path(path, width - 2), sec)}")
        hidden = len(changes) - min(len(changes), limit)
        more = f"+{hidden} more · " if hidden else ""
        rows.append(ui.style(more + "/diff to review", faint))
    else:
        rows = [ui.style("No files changed yet", faint)]
    body.extend(_sidebar_box(ui, "Changes", rows))

    # ── Needs attention (only when something does) ──────────────────────
    notes = _sidebar_attention(ui, entry, context_frac)
    if notes:
        rows = []
        for color, message, command in notes[:3]:
            rows.append(ui.style(_clip(message, width), fg_ansi(color)))
            rows.append(f"  {ui.style(command, '1', gold)}")
        body.extend(_sidebar_box(ui, "Attention", rows, border=p.warning))

    # ── Where the rest lives ────────────────────────────────────────────
    body.extend(_sidebar_box(ui, "Commands", [
        f"{ui.style(command.ljust(10), sec)}{ui.style(purpose, faint)}"
        for command, purpose in (
            ("/status", "usage and health"),
            ("/model", "switch model"),
            ("/session", "session and folder"),
            ("^K", "everything else"),
            ("^B", "hide sidebar"),
        )
    ]))
    return ANSI("\n".join(body))


def _chat_text(ui: TuiConsoleUI) -> ANSI:
    body_lines = ui.rendered_lines()
    activity = _activity_lines(ui)
    if activity:
        body_lines.append("")
        body_lines.extend(activity)
    return ANSI("\n".join(body_lines))


def _activity_state(ui: TuiConsoleUI) -> tuple[str, str, str]:
    """(verb, detail, tool name) for the current activity."""
    state = ui.mascot.state
    running = None
    group = getattr(ui, "_open_tools", None)
    if group is not None:
        running = next((e for e in reversed(group.entries) if e.status == "running"), None)
    tool = running.name if running else ""
    started = getattr(ui, "_turn_started_at", None) or time.monotonic()
    verb = activity.verb_for(state, tool, time.monotonic() - started)
    if running is not None:
        detail = f"{running.name}  {running.target}".strip()
    elif state == "speaking":
        detail = "streaming the answer"
    elif state == "verifying":
        detail = "running checks"
    else:
        detail = ""
    return verb, detail, tool


def _shimmer_verb(ui: ConsoleUI, verb: str, color_hex: str, now: float) -> str:
    """The verb in its state colour with a soft highlight sweeping across it."""
    if not ui.mascot.animation:
        return ui.style(verb, "1", fg_ansi(color_hex))
    span = len(verb) + 8
    head = (now * 14) % span - 4
    out = []
    for i, ch in enumerate(verb):
        lift = max(0.0, 1 - abs(i - head) / 3.5) * 0.65
        out.append(ui.style(ch, "1", fg_ansi(blend_hex(ui.palette.ink, color_hex, lift))))
    return "".join(out)


def _working_line(ui: TuiConsoleUI) -> list[str]:
    """One line while Apsara works: the four-square loader, a verb, the clock."""
    p = ui.palette
    now = time.monotonic()
    state = ui.mascot.state
    color = _mascot_state_color(ui)
    verb, detail, _tool = _activity_state(ui)
    started = getattr(ui, "_turn_started_at", None) or now
    secs = int(now - started)
    elapsed = f"{secs}s" if secs < 60 else f"{secs // 60}m {secs % 60:02d}s"
    animate = ui.mascot.animation
    mark = activity.square_mark(
        state, now, color_hex=color, surface_hex=p.canvas, use_color=ui.use_color,
        ascii_only=ascii_required(), animate=animate,
    )
    dots = ("." * (1 + int(now * 2.5) % 3)) if animate else "..."
    used = 2 + activity.mark_width() + 1 + len(verb) + 3 + 1
    tail_plain = f"{elapsed} · ctrl+c to stop"
    room = max(0, ui.content_width() - used - 4)
    tail = ""
    if detail and room > len(tail_plain) + 6:
        tail += ui.style(_clip(detail, room - len(tail_plain) - 3), fg_ansi(p.ink_secondary)) + ui.style(" · ", fg_ansi(p.ink_faint))
    tail += ui.style(_clip(tail_plain, max(0, room)), fg_ansi(p.ink_faint))
    return [
        f"  {mark} {_shimmer_verb(ui, verb, color, now)}"
        f"{ui.style(dots.ljust(3), '1', fg_ansi(color))} {tail}"
    ]


def _activity_lines(ui: TuiConsoleUI) -> list[str]:
    if ui.mascot.state == "waiting":
        return []  # the approval card and tool group already say so
    if ui.mascot.state in activity.ACTIVE_STATES:
        return _working_line(ui)
    if ui.mascot.enabled:
        if ui.mascot.state not in {"thinking", "working", "verifying", "speaking", "waiting", "retrying"}:
            return []
    elif not ui._spinner_frame:
        return []
    return ui.compose_activity_lines(ui._spinner_tick)


def _workspace_line(
    ui: TuiConsoleUI, options: Any, git_cache: Optional[GitStatusCache], width: int
) -> str:
    """Where Apsara is working: the folder, then the branch when it fits."""
    p = ui.palette
    branch, dirty = git_cache.snapshot() if git_cache is not None else (None, 0)
    git_part = ""
    if branch:
        git_part = ui.style("  " + _shorten_path(branch, 24), fg_ansi(p.ink_muted))
        if dirty:
            git_part += ui.style(f" +{dirty}", fg_ansi(p.accent))
    path = _display_workspace_path(Path(options.workspace_root))
    room = width - cell_width(git_part)
    if room < min(len(path), 16):
        git_part, room = "", width
    return ui.style(_shorten_path(path, max(1, min(48, room))), fg_ansi(p.ink_faint)) + git_part


def _status_right(ui: TuiConsoleUI, options: Any, current_model: str) -> ANSI:
    """Context use (unless the sidebar already shows it) and session cost."""
    p = ui.palette
    entry = lookup_model(current_model)
    budget = ui._context_budget or (entry.context_window if entry else 0)
    cols = ui.terminal_columns()
    parts: list[str] = []
    if budget and cols >= 60 and not ui.sidebar_is_rendered():
        pct = min(100, int(ui._context_tokens / budget * 100))
        color = p.ink_faint if pct < 70 else (p.warning if pct < 90 else p.danger)
        parts.append(ui.style(f"{pct}% context", fg_ansi(color)))
    if cols >= 50:
        parts.append(ui.style(ui.session_cost_label(), fg_ansi(p.ink_faint)))
    return ANSI(ui.style(" · ", fg_ansi(p.ink_faint)).join(parts))


def _approval_content_lines(ui: TuiConsoleUI, approval: dict[str, Any]) -> list[str]:
    """Body of the inline tool-permission box."""
    p = ui.palette
    action_label = str(approval.get("action") or "").strip()
    question = f"Allow Apsara to {action_label}?" if action_label else "Allow this action?"
    lines: list[str] = [
        ui.style(question, "1", fg_ansi(p.ink)),
        ui.style(str(approval.get("title", "Action requires approval")), fg_ansi(p.ink_muted)),
    ]
    content = (
        approval.get("full")
        if approval.get("show_full") and approval.get("full")
        else approval.get("preview")
    )
    if content:
        lines.append("")
        for raw in str(content).splitlines():
            if raw.startswith(("+++", "---")):
                styled = ui.style(raw, fg_ansi(p.ink_faint))
            elif raw.startswith("@@"):
                styled = ui.style(raw, fg_ansi(p.diff_hunk))
            elif raw.startswith("+"):
                styled = ui.style(raw, fg_ansi(p.diff_add_fg), bg_ansi(p.diff_add_bg))
            elif raw.startswith("-"):
                styled = ui.style(raw, fg_ansi(p.diff_del_fg), bg_ansi(p.diff_del_bg))
            else:
                styled = ui.style(raw, fg_ansi(p.ink_secondary))
            lines.append(styled)
    return lines


def _approval_text(ui: TuiConsoleUI, approval: dict[str, Any]) -> ANSI:
    return ANSI("\n".join(_approval_content_lines(ui, approval)))


def _approval_footer(ui: TuiConsoleUI, approval: dict[str, Any]) -> ANSI:
    """Desktop's Allow once / Allow for this chat / Deny buttons, as key chips."""
    p = ui.palette
    allow_always = approval.get("allow_always", not approval.get("is_trust"))
    has_full_diff = approval.get("full") and approval.get("full") != approval.get("preview")
    width = ui.content_width()
    if width < 72:
        available = max(8, width - 14)
        if available < 20:
            hints = [
                ui.style("↵", "1", fg_ansi(p.accent)) + " allow",
                ui.style("n", "1", fg_ansi(p.danger)) + " deny",
            ]
            visible_length = len("↵ allow · n deny")
        else:
            hints = [
                ui.style("enter", "1", fg_ansi(p.accent)) + " allow",
                ui.style("n", "1", fg_ansi(p.danger)) + " deny",
            ]
            visible_length = len("enter allow · n deny")
        optional: list[tuple[str, str]] = []
        if allow_always:
            optional.append((ui.style("a", "1", fg_ansi(p.thinking)) + " always", "a always"))
        if has_full_diff:
            optional.append((ui.style("v", "1", fg_ansi(p.ink_secondary)) + " diff", "v diff"))
        for styled_hint, visible_hint in optional:
            candidate_length = visible_length + len(" · ") + len(visible_hint)
            if candidate_length <= available:
                hints.append(styled_hint)
                visible_length = candidate_length
        return ANSI(" · ".join(hints))

    def key(label: str) -> str:
        return ui.style(f" {label} ", fg_ansi(p.ink_secondary), bg_ansi(p.subtle_strong))

    # Filled primary button, outlined secondary, quiet text button.
    hints = [
        ui.style(" Allow once ", "1", fg_ansi(p.accent_ink), bg_ansi(p.accent))
        + ui.style(" ↵ ", fg_ansi(p.accent_ink), bg_ansi(p.accent)),
    ]
    if allow_always:
        hints.append(
            ui.style(" Allow for this chat ", fg_ansi(p.ink), bg_ansi(p.subtle))
            + key("a")
        )
    hints.append(ui.style(" Deny ", fg_ansi(p.danger)) + key("esc"))
    extras = []
    if has_full_diff:
        extras.append(ui.style("v", fg_ansi(p.ink_secondary)) + ui.dim(" preview" if approval.get("show_full") else " full diff"))
    extras.append(ui.dim("↑↓ scroll"))
    line = "  ".join(hints)
    for i, extra in enumerate(extras):
        candidate = line + ("  " if i == 0 else ui.dim(" · ")) + extra
        if cell_width(candidate) <= width - 11:  # margins and box edges
            line = candidate
    return ANSI(line)


def _restore_history(ui: TuiConsoleUI, history: list[dict[str, Any]]) -> None:
    """Restore user and final-assistant messages without exposing tool internals."""
    p = ui.palette
    turns = sum(1 for message in history if message.get("role") == "user")
    ui.lines.extend([
        "",
        f"  {ui.style('↺', fg_ansi(p.success))} "
        f"{ui.style(f'Resumed {turns} prior turn' + ('s' if turns != 1 else ''), '1', fg_ansi(p.ink))}",
        f"  {ui.dim('Saved conversation restored below')}",
    ])
    for message in history:
        role = message.get("role")
        content = str(message.get("content") or "").strip()
        if not content:
            continue
        if role == "user":
            ui.append_user_message(content)
        elif role == "assistant" and not message.get("tool_calls"):
            ui._header_pending = True
            ui.assistant(content)


def _refresh_context_usage(
    ui: TuiConsoleUI, history: list[dict[str, Any]], model: str
) -> None:
    """Keep the sidebar's capacity meter tied to the current request."""
    from apsara_cli.cli.history import input_token_budget
    from apsara_cli.engine.executor import SYSTEM_PROMPT
    from apsara_cli.engine.llm import estimate_request_tokens

    tokens = estimate_request_tokens(
        [{"role": "system", "content": SYSTEM_PROMPT}] + history,
        model=model,
    )
    ui.set_context_usage(tokens, input_token_budget(model))


def _cycle_execution_mode(options: Any) -> str:
    """Cycle ``Build -> Read-only -> Dry-run -> Build`` live in the TUI."""
    if not options.read_only and not options.dry_run:
        options.read_only = True
        options.dry_run = False
        return "Read-only"
    if options.read_only and not options.dry_run:
        options.read_only = False
        options.dry_run = True
        return "Dry-run"
    options.read_only = False
    options.dry_run = False
    return "Build"


def _set_execution_mode(options: Any, mode_key: str) -> str:
    if mode_key == "read_only":
        options.read_only = True
        options.dry_run = False
        return "Read-only"
    if mode_key == "dry_run":
        options.read_only = False
        options.dry_run = True
        return "Dry-run"
    options.read_only = False
    options.dry_run = False
    return "Build"


async def tui_loop(args: object, config: object) -> int:
    options = resolve_runtime_options(args, config.defaults)

    from apsara_cli.cli.chat import _load_stored_keys
    _load_stored_keys()

    theme = build_ui_theme(args, config)
    ui = TuiConsoleUI(use_color=options.use_color, auto_approve=options.auto_approve, theme=theme)
    ui.mascot.configure(config.ui)

    style_ref = [build_tui_style(ui.palette)]
    ui.on_theme_change(lambda: style_ref.__setitem__(0, build_tui_style(ui.palette)))

    git_cache = GitStatusCache(Path(options.workspace_root))

    history: list[dict[str, Any]] = []
    if not options.stateless:
        history = load_session_messages(options.workspace_root, options.session)
        ui.restore_usage(load_session_usage(options.workspace_root, options.session))
    _refresh_context_usage(ui, history, options.model)
    session_label = sanitize_session_name(options.session) if not options.stateless else "stateless"

    state: dict[str, Any] = {
        "model": options.model,
        "welcome": not history,
        "busy": False,
    }
    turn_controller = TurnController()
    sidebar_state = {"visible": ui.sidebar_visible}
    ui.sidebar_visible = sidebar_state["visible"]

    # ── Modal overlays: /models picker + Desktop-grade Ctrl+K Command Palette ──
    picker: dict[str, Any] = {
        "active": False, "sections": [], "selected": 0,
        "future": None, "filter": "", "full_rows": 0, "installed": None,
    }
    picker_active = Condition(lambda: picker["active"])

    palette_modal: dict[str, Any] = {
        "active": False, "query": "", "selected": 0, "items": [], "full_rows": 0,
    }
    palette_active = Condition(lambda: palette_modal["active"])

    keyprompt: dict[str, Any] = {"mode": None, "future": None, "label": "", "keys": []}
    queued: list[str] = []  # tasks typed while a turn runs
    exit_armed = {"until": 0.0}  # Ctrl+C asks twice before quitting
    kp_key = Condition(lambda: keyprompt["mode"] == "key")
    kp_yesno = Condition(lambda: keyprompt["mode"] == "yesno")
    kp_any = Condition(lambda: keyprompt["mode"] is not None)

    approval: dict[str, Any] = {
        "active": False,
        "title": "",
        "preview": "",
        "full": "",
        "show_full": False,
        "result": "reject",
        "event": None,
        "is_trust": False,
        "action": "",
    }
    approval_active = Condition(lambda: approval["active"])
    any_modal = picker_active | palette_active | approval_active

    subtitle, _ = banner_taglines(config)
    topography_enabled = getattr(config.ui, "welcome_topography", None) is True

    session_started = (
        ("resumed · " if history else "new · ") + datetime.now().strftime("%m-%d %H:%M")
    )

    # ── Transcript & Sidebar windows ──────────────────────────────────────

    def _chat_cursor_position() -> Point:
        activity = _activity_lines(ui)
        total = len(ui.rendered_lines()) + (1 + len(activity) if activity else 0)
        if follow["on"]:
            return Point(x=0, y=max(total - 1, 0))
        return Point(x=0, y=max(chat_window.vertical_scroll, 0))

    chat_control = _ScrollTextControl(
        lambda: _chat_text(ui), focusable=False, get_cursor_position=_chat_cursor_position
    )
    chat_window = Window(
        content=chat_control,
        wrap_lines=True,
        always_hide_cursor=True,
        style="class:surface",
    )

    def _sidebar_cursor_position() -> Point:
        return Point(x=0, y=max(sidebar_window.vertical_scroll, 0))

    sidebar_control = _ScrollTextControl(
        lambda: _sidebar_text(
            ui, options, state["model"], session_label, history, session_started, git_cache
        ),
        focusable=False,
        get_cursor_position=_sidebar_cursor_position,
    )
    sidebar_window = Window(
        content=sidebar_control,
        width=_SIDEBAR_CONTENT_WIDTH,
        wrap_lines=True,
        always_hide_cursor=True,
        style="class:sidebar",
    )
    sidebar_shell = VSplit([
        Window(width=_PANEL_GUTTER, char=" ", style="class:sidebar"),
        sidebar_window,
        Window(width=_PANEL_GUTTER, char=" ", style="class:sidebar"),
    ], width=_SIDEBAR_TOTAL_WIDTH, style="class:sidebar")

    # ── Status line: where on the left, how much on the right ─────────────

    def _status_right_text() -> ANSI:
        return _status_right(ui, options, state["model"])

    def _status_left_text() -> ANSI:
        right = fragment_list_width(to_formatted_text(_status_right_text()))
        return ANSI(_workspace_line(ui, options, git_cache, max(8, ui.terminal_columns() - right - 12)))

    def _line(left, right, style: str) -> VSplit:
        """One row, inset to line up with the text inside the boxes."""
        return VSplit([
            Window(width=5, style=style),
            Window(FormattedTextControl(left, focusable=False), height=1, style=style),
            Window(
                FormattedTextControl(right, focusable=False),
                height=1, align=WindowAlign.RIGHT, dont_extend_width=True, style=style,
            ),
            Window(width=5, style=style),
        ], height=1, style=style)

    status_bar = _line(_status_left_text, _status_right_text, "class:statusbar")

    # ── Input buffer with @file + /command autocomplete ───────────────────

    history_dir = Path.home() / ".apsara"
    history_dir.mkdir(parents=True, exist_ok=True)
    input_buffer = Buffer(
        completer=SlashCompleter(workspace_root=Path(options.workspace_root)),
        # Typing "/" or "@" opens the suggestion menu straight away.
        complete_while_typing=True,
        auto_suggest=AutoSuggestFromHistory(),
        history=FileHistory(str(history_dir / "input_history")),
        multiline=True,
    )

    def _placeholder_text() -> str:
        if keyprompt["mode"] == "key":
            return f"Paste your {keyprompt['label']} (it stays hidden)"
        if keyprompt["mode"] == "yesno":
            return keyprompt["label"]
        if time.monotonic() < exit_armed["until"]:
            return "Press ctrl+c again to quit"
        if state["busy"] and not state["welcome"]:
            return "Type your next task while this one runs"
        room = welcome_width().preferred if state["welcome"] else ui.content_width() - 5
        if room < (60 if state["welcome"] else 67):
            return "Describe a coding task…"
        if state["welcome"] and not (options.dry_run or options.read_only):
            return "Describe a coding task… or type 1-4 for a quick start"
        if options.dry_run:
            return "Describe a task to preview in dry-run mode…"
        if options.read_only:
            return "Ask about the codebase in read-only mode… (@file to mention)"
        return "Describe a coding task… (@file to mention, / for commands)"

    _placeholder = _PlaceholderProcessor(_placeholder_text)

    # ── Composer: the prompt box, with mode and model on the line below ──

    def _composer_border() -> str:
        if keyprompt["mode"] is not None:
            return "class:box-attention"
        return "class:box-busy" if state["busy"] else "class:box-ready"

    def _composer_hints() -> list[tuple[str, str]]:
        if keyprompt["mode"] is not None:
            return keyprompt["keys"]
        if state["busy"]:
            return ([("enter", "queue")] if input_buffer.text else []) + [("ctrl+c", "stop")]
        return [("enter", "send"), ("S-Tab", "mode"), ("^K", "commands")]

    def _make_framed_composer(input_height, width=None, hints=None):
        control_window = Window(
            content=BufferControl(
                buffer=input_buffer,
                input_processors=[
                    ConditionalProcessor(PasswordProcessor(), kp_key),
                    _placeholder,
                ],
            ),
            height=input_height,
            dont_extend_height=True,
            wrap_lines=True,
            style="class:composer",
        )

        def _panel_w() -> int:
            return width().preferred if callable(width) else max(16, ui.content_width() - 5)

        def _input_rows() -> Dimension:
            text_width = max(1, _panel_w() - 6)  # box edges, padding and the prompt mark
            preferred = control_window.preferred_height(text_width, 6).preferred
            max_allowed = max(1, ui.terminal_rows() - 10)
            clamped = max(1, min(preferred, max_allowed))
            return Dimension(min=1, preferred=clamped, max=clamped)

        def _prompt_mark() -> list[tuple[str, str]]:
            return [(f"{_composer_border()} bold bg:{ui.palette.card}", ">" if ascii_required() else "❯")]

        def _mode_left() -> ANSI:
            return ANSI(clip_cells(build_mode_line(ui, options, state["model"]), _panel_w() - 4))

        def _mode_right() -> ANSI:
            if hints is None:
                return ANSI("")
            p = ui.palette
            room = _panel_w() - 6 - cell_width(build_mode_line(ui, options, state["model"])) - 2
            line = ""
            for key, label in hints():
                part = f"{ui.style(key, fg_ansi(p.ink_muted))} {ui.style(label, fg_ansi(p.ink_faint))}"
                candidate = f"{line}{ui.style(' · ', fg_ansi(p.ink_faint))}{part}" if line else part
                if cell_width(candidate) > room:
                    break
                line = candidate
            return ANSI(line)

        box = _framed(
            VSplit([
                Window(FormattedTextControl(_prompt_mark, focusable=False), width=2, style="class:composer"),
                control_window,
            ], height=_input_rows, style="class:composer"),
            style="class:composer",
            border=_composer_border,
            plain=not ui.use_color,
        )
        mode_line = VSplit([
            Window(width=3, style="class:surface"),
            Window(FormattedTextControl(_mode_left, focusable=False), height=1, style="class:surface"),
            Window(
                FormattedTextControl(_mode_right, focusable=False),
                height=1, align=WindowAlign.RIGHT, dont_extend_width=True, style="class:surface",
            ),
            Window(width=3, style="class:surface"),
        ], height=1, style="class:surface")
        return HSplit([box, mode_line], width=width, style="class:surface"), control_window, _input_rows

    chat_box, chat_input_window, _ = _make_framed_composer(
        Dimension(min=1, max=6), hints=_composer_hints
    )

    # ── Inline approval box ──────────────────────────────────────────────

    approval_window = Window(
        content=FormattedTextControl(lambda: _approval_text(ui, approval), focusable=False),
        height=lambda: Dimension(min=2, preferred=max(2, _approval_card_height().preferred - _approval_chrome()), max=max(2, _approval_card_height().max - _approval_chrome())),
        wrap_lines=True,
        always_hide_cursor=True,
        style="class:approval",
    )
    approval_footer_window = Window(
        FormattedTextControl(lambda: _approval_footer(ui, approval), focusable=False),
        height=1,
        style="class:approval",
    )

    approval_roomy = Condition(lambda: ui.use_color and ui.terminal_rows() >= 30)

    def _approval_chrome() -> int:
        """Rows around the text: title, gap, buttons, closing row, blank rows."""
        return 4 + (2 if approval_roomy() else 0)

    def _approval_card_height() -> Dimension:
        # Leave the transcript ~10 rows when there is room, but on a short
        # terminal give the space to the diff: it is what the user is approving.
        rows = ui.terminal_rows()
        cap = max(6, min(24, max(rows - 16, min(14, rows - 8))))
        inner = max(1, ui.content_width() - 11)
        body = _approval_content_lines(ui, approval)
        need = sum(max(1, -(-cell_width(line) // inner)) for line in body) + _approval_chrome()
        h = max(6, min(cap, need))
        return Dimension(min=h if rows >= 16 else min(5, h), preferred=h, max=h)

    approval_card = _framed(
        HSplit([
            approval_window,
            ConditionalContainer(
                Window(height=1, char=" ", style="class:approval"),
                filter=Condition(lambda: ui.terminal_rows() >= 18),
            ),
            approval_footer_window,
        ], style="class:approval"),
        lambda: ANSI(ui.style("  Awaiting approval " if ui.use_color else " Awaiting approval ", "1", fg_ansi(ui.palette.warning))),
        style="class:approval",
        border=lambda: "class:box-attention",
        plain=not ui.use_color,
        gap_below=True,
        pad_when=approval_roomy,
        height=_approval_card_height,
    )

    approval_inline = ConditionalContainer(
        content=VSplit([
            Window(width=2, char=" ", style="class:surface"),
            approval_card,
            Window(width=3, char=" ", style="class:surface"),
        ], height=_approval_card_height, style="class:surface"),
        filter=approval_active,
    )

    def _chat_note_text() -> ANSI:
        """What the user can't otherwise see: a queued task, or output further down."""
        p = ui.palette
        room = max(8, ui.content_width() - 8)
        if queued:
            follow["note_below"] = 0
            more = f" (+{len(queued) - 1} more)" if len(queued) > 1 else ""
            task = _clip(" ".join(queued[0].split()), max(8, room - 12 - len(more)))
            return ANSI(f"{ui.style('Up next', '1', fg_ansi(p.accent))}  {ui.style(task + more, fg_ansi(p.ink_muted))}")
        info = chat_window.render_info
        below = 0 if follow["on"] or info is None else max(0, _chat_max_scroll() - chat_window.vertical_scroll)
        follow["note_below"] = below
        if below > 0:
            arrow = "" if ascii_required() else "↓ "
            lines = "line" if below == 1 else "lines"
            return ANSI(
                f"{ui.style(f'{arrow}{below} more {lines}', fg_ansi(p.ink_muted))}"
                f"{ui.style('  pgdn', fg_ansi(p.ink_faint))}"
            )
        return ANSI("")

    def _transcript_container():
        show_chat_pad = Condition(lambda: ui.terminal_rows() >= 18)
        conversation = HSplit([
            chat_window,
            ConditionalContainer(
                Window(
                    FormattedTextControl(_chat_note_text, focusable=False),
                    height=1, align=WindowAlign.CENTER, style="class:surface",
                ),
                filter=show_chat_pad | Condition(lambda: bool(queued)),
            ),
            approval_inline,
            VSplit([
                Window(width=2, style="class:surface"),
                chat_box,
                Window(width=3, style="class:surface"),
            ], style="class:surface"),
        ], style="class:surface")

        if sidebar_state["visible"] and ui.sidebar_is_rendered():
            return VSplit([
                conversation,
                Window(width=1, char=" ", style="class:surface"),
                sidebar_shell,
            ], style="class:surface")
        return conversation

    chat_root = HSplit([
        DynamicContainer(_transcript_container),
        status_bar,
    ], style="class:surface")

    # ── Welcome: one titled box with the scene, then the composer ─────────
    from apsara_cli import __version__

    def welcome_illustration() -> tuple[int, tuple[str, ...]]:
        width = _welcome_panel_width(ui.terminal_columns())
        # Sized without the composer's height, which depends on this width. A
        # prompt long enough to need the scene's rows simply takes them.
        rows = ui.terminal_rows() - (2 if _has_welcome_notice() else 0)
        return welcome_art(ui, width, rows, angkor=True)

    def welcome_width() -> Dimension:
        cols = max(1, ui.terminal_columns())
        illustration_width, _ = welcome_illustration()
        width = illustration_width if illustration_width >= 56 else min(86, _welcome_panel_width(cols))
        width = max(1, min(width, cols))
        return Dimension(min=min(12, width), preferred=width, max=width)

    def _welcome_layout_flags() -> dict[str, bool]:
        """Compute strictly viewport-safe Welcome tiers so 'window too small' never triggers."""
        rows = ui.terminal_rows()
        panel_w = welcome_width().preferred
        art_rows = len(welcome_illustration()[1])
        has_notice = _has_welcome_notice()
        notice_h = (2 if panel_w < 64 else 1) if has_notice else 0
        # Essentials: title(1) + composer edges and mode line(3) + status line(1)
        used = 5 + welcome_input_rows().preferred + notice_h

        # Tiered optional rows allocated strictly within remaining vertical budget
        budget = max(0, rows - used)

        def take(need: int, cond: bool = True) -> bool:
            nonlocal budget
            if cond and budget >= need:
                budget -= need
                return True
            return False

        # The details panel closes the box. Without room for it a one-line
        # greeting does; without that the title stands alone as plain text.
        closing = 0 if ui.use_color else 1  # a line-drawn box has a bottom edge
        show_details = take(_WELCOME_DETAILS + closing, panel_w >= 56)
        show_box = show_details or take(1 + closing, rows >= 14)
        show_art = take(art_rows, show_details and art_rows > 0)
        return {
            "art": show_art,
            "details": show_details,
            "box": show_box,
            "box_gap": take(1, show_box),
            "notice": has_notice,
        }

    show_illustration = Condition(lambda: _welcome_layout_flags()["art"])

    welcome_box, welcome_input_window, welcome_input_rows = _make_framed_composer(
        Dimension(min=1, max=4), width=welcome_width,
        hints=lambda: _composer_hints()[:2],
    )
    welcome_title = config.ui.welcome_title or "Apsara Agentic"

    def _welcome_header_text() -> ANSI:
        p = ui.palette
        name = ui.style(welcome_title, "1", fg_ansi(p.accent)) if config.ui.welcome_title else brand_wordmark(ui)
        flags = _welcome_layout_flags()
        if not flags["box"]:
            return ANSI(f"  {name}")
        return ANSI(_welcome_card_lines()[0])

    welcome_header = Window(
        FormattedTextControl(_welcome_header_text, focusable=False), height=1, style="class:surface"
    )

    illustration_window = Window(
        FormattedTextControl(lambda: _scene_fragments(welcome_illustration()[1]), focusable=False),
        height=lambda: len(welcome_illustration()[1]),
        align=WindowAlign.CENTER,
        style="class:surface",
    )

    def _welcome_card_lines() -> list[str]:
        """The welcome panel: its title row, then details or a one-line greeting."""
        p = ui.palette
        name = ui.style(welcome_title, "1", fg_ansi(p.accent)) if config.ui.welcome_title else brand_wordmark(ui)
        if _welcome_layout_flags()["details"]:
            body = _welcome_details()
        else:
            body = [
                f"{ui.style(time_of_day_greeting(), '1', fg_ansi(p.ink))}"
                f"{ui.style(' · ' + subtitle, fg_ansi(p.ink_muted))}"
            ]
        return box_lines(
            body, welcome_width().preferred, border_hex=p.border_strong,
            title=f"{name} {ui.style('v' + __version__, fg_ansi(p.ink_muted))}",
            right=ui.style(p.name, fg_ansi(p.ink_muted)),
            use_color=ui.use_color, ascii_only=ascii_required(), palette=p,
            pad=ui.terminal_rows() >= 34,
        )

    def _welcome_details() -> list[str]:
        """Workspace facts on the left, quick starters on the right."""
        p = ui.palette
        left_w = welcome_width().preferred - PANEL_INSET - 24
        branch, dirty = git_cache.snapshot()
        entry = lookup_model(state["model"])
        ready = entry is None or entry.tier == "local" or is_key_available(entry)
        room = left_w - 11
        name = entry.display_name if entry else state["model"].split("/")[-1]
        key_state = (
            ui.style("  ready", fg_ansi(p.success)) if ready else ui.style("  needs a key", fg_ansi(p.warning))
        )
        if cell_width(name) + cell_width(key_state) > room:
            # Too narrow for both: a missing key matters more than the name,
            # which the composer shows anyway.
            name, key_state = (name, "") if ready else ("", key_state.replace("  ", "", 1))
        greeting = ui.style(time_of_day_greeting(), "1", fg_ansi(p.ink))
        tagline = ui.style(f" · {subtitle}", fg_ansi(p.ink_muted))
        if cell_width(greeting) + cell_width(tagline) <= left_w - 2:
            greeting += tagline

        def field(label: str, value: str) -> str:
            return f"{ui.style(label.ljust(9), fg_ansi(p.ink_faint))}{value}"

        if branch:
            git = ui.style(_shorten_path(branch, room - 12), fg_ansi(p.ink_secondary))
            changed = f"  {dirty} changed" if dirty else "  clean"
            git += ui.style(changed, fg_ansi(p.accent if dirty else p.ink_faint))
        else:
            git = ui.style("not a git repository", fg_ansi(p.ink_faint))
        folder = _shorten_path(_display_workspace_path(Path(options.workspace_root)), room)
        left = [
            greeting,
            field("Folder", ui.style(folder, fg_ansi(p.ink_secondary))),
            field("Branch", git),
            field("Model", ui.style(_clip(name, max(1, room - cell_width(key_state))), fg_ansi(p.ink_secondary)) + key_state),
        ]
        right = [
            f"{ui.style(number, '1', fg_ansi(p.accent))}  {ui.style(label, fg_ansi(p.ink_secondary))}"
            for number, label, _prompt in _QUICK_STARTERS
        ]
        ellipsis = "." if ascii_required() else "…"
        rows = []
        for fact, starter in zip(left, right):
            fact = clip_cells(fact, left_w - 2, ellipsis)
            rows.append(f"{fact}{' ' * (left_w - cell_width(fact))}{starter}")
        return rows

    def _welcome_notice_text() -> ANSI:
        p = ui.palette
        entry = lookup_model(state["model"])
        notice = ""
        if entry and entry.tier == "paid":
            notice = f"Paid model · {model_price_label(state['model'])} · funded {entry.provider} account required"
        elif entry and entry.tier != "local" and not is_key_available(entry):
            notice = "You’ll be prompted for a provider key securely on first use."
        return ANSI(ui.style(notice, fg_ansi(p.warning)) if notice else "")

    def _has_welcome_notice() -> bool:
        entry = lookup_model(state["model"])
        if not entry:
            return False
        return entry.tier == "paid" or (entry.tier != "local" and not is_key_available(entry))

    def _gap(flag: str) -> ConditionalContainer:
        return ConditionalContainer(
            Window(height=1, char=" ", style="class:surface"),
            filter=Condition(lambda: _welcome_layout_flags()[flag]),
        )

    welcome_card = HSplit([
        ConditionalContainer(illustration_window, filter=show_illustration),
        ConditionalContainer(
            Window(
                FormattedTextControl(lambda: ANSI("\n".join(_welcome_card_lines()[1:])), focusable=False),
                height=lambda: len(_welcome_card_lines()) - 1,
                style="class:surface",
            ),
            filter=Condition(lambda: _welcome_layout_flags()["box"]),
        ),
    ])

    welcome_panel = HSplit([
        welcome_header,
        welcome_card,
        _gap("box_gap"),
        welcome_box,
        ConditionalContainer(
            Window(
                FormattedTextControl(_welcome_notice_text, focusable=False),
                wrap_lines=True,
                dont_extend_height=True,
                align=WindowAlign.CENTER,
                style="class:surface",
            ),
            filter=Condition(_has_welcome_notice),
        ),
    ], width=welcome_width, style="class:surface")

    # ── Optional Ambient Topography Margins (off by default for serene focus) ──

    def _topo_enabled() -> bool:
        return (
            topography_enabled
            and ui.use_color
            and not ascii_required()
            and ui.terminal_columns() >= 86
            and ui.terminal_rows() >= 26
        )

    def _topo_metrics() -> tuple[int, int, int, int, int, int]:
        cols = ui.terminal_columns()
        rows = ui.terminal_rows()
        panel_w = welcome_width().preferred
        left_w = max(0, (cols - panel_w) // 2)
        right_w = max(0, cols - panel_w - left_w)
        flags = _welcome_layout_flags()
        art_rows = len(welcome_illustration()[1]) if flags["art"] else 0
        panel_h = (
            1  # title
            + (len(_welcome_card_lines()) - 1 if flags["box"] else 0)
            + art_rows
            + 3 + welcome_input_rows().preferred  # composer box and mode line
            + sum(flags[k] for k in ("box_gap", "notice"))
        )
        slack = max(0, rows - panel_h - 1)
        top_h = max(0, slack // 2)
        return cols, rows, left_w, right_w, top_h, panel_h

    def _topo_slice(side: str):
        cols, rows, left_w, right_w, top_h, panel_h = _topo_metrics()
        phase = ui._ambient_phase if ui.mascot.animation else 0.0
        enabled = _topo_enabled()
        panel_w = welcome_width().preferred
        sx_r = max(18.0, panel_w * 0.62)
        sy_r = max(10.0, panel_h * 0.62)
        if side == "top":
            return topography_region_fragments(
                region_x=0, region_y=0, region_w=cols, region_h=max(1, top_h),
                total_cols=cols, total_rows=rows, palette=ui.palette, phase=phase,
                use_color=ui.use_color, enabled=enabled, sanctuary_rx=sx_r, sanctuary_ry=sy_r,
            )
        if side == "left":
            return topography_region_fragments(
                region_x=0, region_y=top_h, region_w=max(0, left_w), region_h=max(1, panel_h),
                total_cols=cols, total_rows=rows, palette=ui.palette, phase=phase,
                use_color=ui.use_color, enabled=enabled, sanctuary_rx=sx_r, sanctuary_ry=sy_r,
            )
        if side == "right":
            return topography_region_fragments(
                region_x=left_w + panel_w, region_y=top_h, region_w=max(0, right_w), region_h=max(1, panel_h),
                total_cols=cols, total_rows=rows, palette=ui.palette, phase=phase,
                use_color=ui.use_color, enabled=enabled, sanctuary_rx=sx_r, sanctuary_ry=sy_r,
            )
        bottom_y = min(rows - 1, top_h + panel_h)
        bottom_h = max(1, rows - bottom_y - 1)
        return topography_region_fragments(
            region_x=0, region_y=bottom_y, region_w=cols, region_h=bottom_h,
            total_cols=cols, total_rows=rows, palette=ui.palette, phase=phase,
            use_color=ui.use_color, enabled=enabled, sanctuary_rx=sx_r, sanctuary_ry=sy_r,
        )

    def _welcome_hints_text() -> ANSI:
        p = ui.palette
        other_theme = "light" if p.mode == "dark" else "dark"
        items = [("/", "commands"), ("@", "files"), ("^K", "palette"), ("/theme", other_theme)]
        return ANSI(ui.style(" · ", fg_ansi(p.ink_faint)).join(
            f"{ui.style(key, fg_ansi(p.ink_secondary))} {ui.style(label, fg_ansi(p.ink_faint))}"
            for key, label in items
        ) + (ui.style(f"   {config.ui.powered_by}", fg_ansi(p.ink_faint)) if config.ui.powered_by else ""))

    welcome_bar = Window(
        FormattedTextControl(_welcome_hints_text, focusable=False),
        height=1,
        align=WindowAlign.CENTER,
        style="class:statusbar",
    )

    welcome_root = HSplit([
        Window(
            FormattedTextControl(lambda: _topo_slice("top"), focusable=False),
            height=lambda: Dimension(min=0, preferred=_topo_metrics()[4], max=_topo_metrics()[4]),
            style="class:surface",
            char=" ",
        ),
        VSplit([
            Window(
                FormattedTextControl(lambda: _topo_slice("left"), focusable=False),
                width=lambda: Dimension(min=0, preferred=_topo_metrics()[2], max=_topo_metrics()[2]),
                style="class:surface",
                char=" ",
            ),
            welcome_panel,
            Window(
                FormattedTextControl(lambda: _topo_slice("right"), focusable=False),
                width=lambda: Dimension(min=0, preferred=_topo_metrics()[3], max=_topo_metrics()[3]),
                style="class:surface",
                char=" ",
            ),
        ], style="class:surface"),
        Window(
            FormattedTextControl(lambda: _topo_slice("bottom"), focusable=False),
            height=Dimension(min=0, weight=3),
            style="class:surface",
            char=" ",
        ),
        welcome_bar,
    ], style="class:surface")

    # ── Chat-pane scrolling ──────────────────────────────────────────────

    follow: dict[str, Any] = {"on": True, "last_set": 0, "pin": None, "note_below": 0}

    def _show_panel(panel: Optional[_CommandPanel]) -> None:
        """Start a long panel at its title instead of its last lines."""
        if panel is None or ui.lines[-1] is not panel:
            return
        info = chat_window.render_info
        # Before the chat has been drawn once, allow for the composer and status rows.
        visible = info.window_height if info is not None else ui.terminal_rows() - 7
        height = len(ui._command_panel_lines(panel, max(_MIN_CARD_PANEL_WIDTH, ui.content_width() - 3)))
        if height > visible:
            follow["pin"] = len(ui.rendered_lines()) - height

    def _chat_max_scroll() -> int:
        ri = chat_window.render_info
        if ri is None:
            return 0
        return max(ri.content_height - ri.window_height, 0)

    def _before_render(app_) -> None:
        if state["welcome"] or picker["active"] or palette_modal["active"]:
            return
        if follow["pin"] is not None:
            chat_window.vertical_scroll = follow["pin"]
            follow.update(on=False, pin=None)
            return
        max_scroll = _chat_max_scroll()
        cur = chat_window.vertical_scroll
        if follow["on"]:
            if cur < follow["last_set"]:
                follow["on"] = False
            else:
                chat_window.vertical_scroll = max_scroll
                follow["last_set"] = max_scroll
        elif cur >= max_scroll:
            follow["on"] = True
            follow["last_set"] = cur

    def _after_render(app_) -> None:
        sidebar_info = sidebar_window.render_info
        if sidebar_info is not None:
            sidebar_max = max(sidebar_info.content_height - sidebar_info.window_height, 0)
            if sidebar_window.vertical_scroll > sidebar_max:
                sidebar_window.vertical_scroll = sidebar_max
                app_.invalidate()

        if state["welcome"] or picker["active"] or palette_modal["active"]:
            return
        max_scroll = _chat_max_scroll()
        if not follow["on"]:
            below = 0 if chat_window.render_info is None else max(0, max_scroll - chat_window.vertical_scroll)
            if not queued and ui.terminal_rows() >= 18 and below != follow["note_below"]:
                app_.invalidate()
            return
        follow["last_set"] = max_scroll
        if chat_window.vertical_scroll != max_scroll:
            chat_window.vertical_scroll = max_scroll
            app_.invalidate()

    # ── Searchable dialogs: the model picker and the command palette ──────

    def _dialog_width(widest: int) -> int:
        return max(20, min(widest, ui.terminal_columns() - 4))

    def _make_dialog(
        *, title: str, name: str, widest: int, active: Condition, note: Callable[[], str],
        query: Callable[[], str], placeholder: str, count: Callable[[], str],
        lines: Callable[[], tuple[list[str], int]], full_rows: Callable[[], int],
        keys: list[tuple[str, str]], detail: Optional[Callable[[], list[str]]] = None,
    ) -> tuple[ConditionalContainer, Window]:
        """A dialog whose search field and help stay put while its list scrolls.

        ``lines`` returns the list and the row to keep in view. ``full_rows`` is
        the unfiltered length, so the dialog keeps its size while you type.
        """
        style = f"class:{name}"
        roomy = Condition(lambda: ui.terminal_rows() >= 20)
        airy = Condition(lambda: ui.use_color and ui.terminal_rows() >= 28)

        def inner() -> int:
            return _dialog_width(widest) - (PANEL_INSET if ui.use_color else 4)

        def height() -> Dimension:
            chrome = 4 + (3 if roomy() else 0) + (1 if airy() else 0) + (2 if detail and roomy() else 0)
            rows = max(5, min(full_rows() + chrome, 32, ui.terminal_rows() - 2))
            return Dimension(min=1, preferred=rows, max=rows)

        def title_text() -> ANSI:
            p = ui.palette
            head = f"{'  ' if ui.use_color else ' '}{ui.style(title, '1', fg_ansi(p.accent))} "
            if not ui.use_color:
                return ANSI(head)
            right = ui.style(note(), fg_ansi(p.ink_muted))
            gap = inner() + 2 - cell_width(head) - cell_width(right)
            return ANSI(f"{head}{' ' * gap}{right}" if gap > 0 else head)

        def search_text() -> ANSI:
            p = ui.palette
            typed = query()
            mark = ui.style(">" if ascii_required() else "❯", "1", fg_ansi(p.accent))
            matches = ui.style(count(), fg_ansi(p.ink_muted)) if typed else ""
            room = inner() - 5 - cell_width(matches)
            if typed:
                # Keep the end in view: that is where the typing happens.
                while cell_width(typed) > room - 1:
                    typed = typed[1:]
                field = ui.style(typed, fg_ansi(p.ink)) + ui.style("_" if ascii_required() else "▏", fg_ansi(p.accent))
            else:
                field = ui.style(clip_cells(placeholder, room), fg_ansi(p.ink_faint))
            return ANSI(f" {mark} {field}{' ' * max(1, inner() - 4 - cell_width(field) - cell_width(matches))}{matches}")

        def keys_text() -> ANSI:
            p = ui.palette
            line = ""
            for key, label in keys:
                part = f"{ui.style(key, fg_ansi(p.ink_secondary))} {ui.style(label, fg_ansi(p.ink_faint))}"
                candidate = f"{line}{ui.style(' · ', fg_ansi(p.ink_faint))}{part}" if line else part
                if cell_width(candidate) > inner():
                    break
                line = candidate
            return ANSI(line)

        list_window = Window(
            FormattedTextControl(
                lambda: ANSI("\n".join(lines()[0])),
                focusable=False,
                get_cursor_position=lambda: Point(x=0, y=lines()[1]),
            ),
            wrap_lines=False,
            always_hide_cursor=True,
            # Two rows of context, so a section's heading shows with its first item.
            scroll_offsets=ScrollOffsets(top=2, bottom=2),
            style=style,
        )

        def overflows() -> bool:
            info = list_window.render_info
            return info is not None and info.content_height > info.window_height

        list_window.right_margins = [ConditionalMargin(ScrollbarMargin(), Condition(overflows))]

        def gap() -> ConditionalContainer:
            return ConditionalContainer(Window(height=1, char=" ", style=style), filter=roomy)

        body: list[Any] = [
            Window(
                FormattedTextControl(search_text, focusable=False), height=1,
                style=lambda: "class:surface" if ui.use_color else style,
            ),
            gap(),
            list_window,
            gap(),
        ]
        if detail is not None:
            body.append(ConditionalContainer(
                Window(FormattedTextControl(lambda: ANSI("\n".join(detail())), focusable=False), height=2, style=style),
                filter=roomy,
            ))
            body.append(gap())
        body.append(Window(FormattedTextControl(keys_text, focusable=False), height=1, style=style))

        dialog = _framed(
            HSplit(body, style=style),
            title_text,
            style=style,
            border=lambda: "class:box",
            pad_when=airy,
            plain=not ui.use_color,
            width=lambda: Dimension.exact(_dialog_width(widest)),
        )
        centered = ConditionalContainer(
            content=HSplit([
                Window(char=" ", style="class:overlay"),
                VSplit([
                    Window(char=" ", style="class:overlay"),
                    dialog,
                    Window(char=" ", style="class:overlay"),
                ], height=height),
                Window(char=" ", style="class:overlay"),
            ]),
            filter=active,
        )
        return centered, list_window

    # ── /models picker ───────────────────────────────────────────────────

    _MODEL_DIALOG_WIDTH = 86

    def _model_ready(entry) -> bool:
        """Usable right now: its key is set, or Ollama has it installed."""
        if not model_availability(entry)[0]:
            return False
        if entry.tier == "local":
            return entry.model_id.lower() in (picker["installed"] or ())
        return is_key_available(entry)

    def _picker_sections(query: str) -> list[tuple[str, list[Any]]]:
        """Models usable right now first, then the rest by level."""
        words = query.lower().split()

        def matches(entry) -> bool:
            text = " ".join([
                entry.model_id, entry.display_name, entry.provider, entry.tier, entry.level,
                MODEL_LEVEL_LABELS[entry.level], *entry.aliases, "ready" if _model_ready(entry) else "",
            ]).lower()
            return all(word in text for word in words)

        found = [entry for level in MODEL_LEVELS for entry in selectable_models() if entry.level == level and matches(entry)]
        usable = [entry for entry in found if model_availability(entry)[0]]
        ready = [entry for entry in usable if _model_ready(entry) or entry.model_id == state["model"]]
        ready.sort(key=lambda entry: entry.model_id != state["model"])  # the current one leads
        waiting = [entry for entry in usable if entry not in ready]
        sections = [("Ready to use", ready)]
        sections += [
            (f"{MODEL_LEVEL_LABELS[level]} · needs an API key",
             [entry for entry in waiting if entry.level == level and entry.tier != "local"])
            for level in MODEL_LEVELS
        ]
        sections.append((
            "Local · Ollama is not running" if picker["installed"] is None else "Local · not installed yet",
            [entry for entry in waiting if entry.tier == "local"],
        ))
        sections.append(("No longer available", [entry for entry in found if entry not in usable]))
        return [(label, entries) for label, entries in sections if entries]

    def _picker_price(entry) -> str:
        if entry.tier == "local":
            return "local"
        label = model_price_label(entry.model_id)
        if entry.tier == "paid":
            return label.split(" ")[0].replace("/", " / ") if label.startswith("$") else "paid"
        # A free promotion that has expired is not shown as free.
        return "may bill" if label.startswith("promo expired") else "free"

    def _picker_row(entry, selected: bool, width: int) -> str:
        p = ui.palette
        current = entry.model_id == state["model"]
        if current:
            status = ui.style("current", "1", fg_ansi(p.accent))
        elif not model_availability(entry)[0]:
            status = ui.style("retired" if model_lifecycle(entry) == "retired" else "blocked", fg_ansi(p.ink_faint))
        elif _model_ready(entry):
            status = ui.style("ready", fg_ansi(p.success))
        else:
            status = ui.style("set up" if entry.tier == "local" else "add key", fg_ansi(p.ink_muted if selected else p.ink_faint))
        quiet = fg_ansi(p.ink_secondary if selected else p.ink_muted)
        # Drop the least useful columns first when the dialog is narrow.
        columns = [(entry.provider, 10, 48), (format_context_window(entry.context_window), 5, 72), (_picker_price(entry), 13, 60)]
        shown = [(text, size) for text, size, needs in columns if width >= needs]
        name_w = width - 2 - 11 - sum(size + 2 for _, size in shown)
        name = _clip(entry.display_name, name_w)
        name_style = ("1", fg_ansi(p.accent if selected else p.ink)) if selected or current or _model_ready(entry) else (fg_ansi(p.ink_secondary),)
        row = ui.style(name, *name_style) + " " * (name_w - cell_width(name))
        for text, size in shown:
            row += f"  {ui.style(_clip(text, size).ljust(size), quiet)}"
        return _modal_row(ui, f"{row}  {status}", width, selected)

    def _picker_lines() -> tuple[list[str], int]:
        p = ui.palette
        width = _dialog_width(_MODEL_DIALOG_WIDTH) - 7  # panel padding and the scrollbar
        out: list[str] = []
        cursor = index = 0
        for label, entries in picker["sections"]:
            if out:
                out.append("")
            out.append(ui.style(label, "1", fg_ansi(p.ink_muted)))
            for entry in entries:
                if index == picker["selected"]:
                    cursor = len(out)
                out.append(_picker_row(entry, index == picker["selected"], width))
                index += 1
        if not out:
            out = [
                ui.style("No models match.", fg_ansi(p.ink_secondary)),
                ui.style("Try a provider such as openai or groq, or a word like free or local.", fg_ansi(p.ink_faint)),
            ]
        return out, cursor

    def _picker_entries() -> list[Any]:
        return [entry for _label, entries in picker["sections"] for entry in entries]

    def _picker_detail() -> list[str]:
        """What the highlighted model is, and what Enter will do."""
        p = ui.palette
        entries = _picker_entries()
        if not entries:
            return ["", ""]
        entry = entries[picker["selected"]]
        room = _dialog_width(_MODEL_DIALOG_WIDTH) - 6
        available, health = model_availability(entry)
        if not available:
            action = ui.style(health, fg_ansi(p.warning))
        elif entry.model_id == state["model"]:
            action = ui.style("You are using this model", fg_ansi(p.accent))
        elif _model_ready(entry):
            action = ui.style("Enter switches to it", fg_ansi(p.success))
        elif entry.tier == "local":
            name = entry.model_id.partition("/")[2]
            action = ui.style(
                "Start Ollama to use it" if picker["installed"] is None else f"Install it with: ollama pull {name}",
                fg_ansi(p.warning),
            )
        else:
            action = ui.style(f"Enter asks for {entry.env_var}", fg_ansi(p.warning))
        price = ui.style(f" · {model_price_label(entry.model_id)}", fg_ansi(p.ink_muted))
        return [
            clip_cells(ui.style(entry.notes, fg_ansi(p.ink_secondary)), room),
            clip_cells(action + price, room),
        ]

    def _picker_note() -> str:
        models = [entry for entry in selectable_models() if model_availability(entry)[0]]
        return f"{sum(_model_ready(entry) for entry in models)} of {len(models)} ready"

    picker_centered, picker_window = _make_dialog(
        title="Select model", name="picker", widest=_MODEL_DIALOG_WIDTH, active=picker_active,
        note=_picker_note,
        query=lambda: picker["filter"],
        placeholder="Search by name or provider, or try free, local, ready",
        count=lambda: f"{len(_picker_entries())} found",
        lines=_picker_lines,
        full_rows=lambda: picker["full_rows"],
        detail=_picker_detail,
        keys=[("↑↓", "move"), ("enter", "select"), ("esc", "close"), ("pgup/pgdn", "jump")],
    )

    # ── Ctrl+K command palette ──────────────────────

    def _palette_entries(query: str) -> list[dict[str, Any]]:
        p = ui.palette
        next_theme_label = (
            "Switch to Angkor Sandstone (Light)"
            if p.mode == "dark"
            else "Switch to Khmer Dusk (Dark)"
        )
        all_items: list[dict[str, Any]] = [
            {
                "group": "ACTIONS",
                "title": next_theme_label,
                "shortcut": "/theme",
                "keywords": "theme dark light appearance sandstone dusk color",
                "action": ("theme_toggle", None),
            },
            {
                "group": "ACTIONS",
                "title": "Switch AI model…",
                "shortcut": "/models",
                "keywords": "model provider openai anthropic groq gemini ollama",
                "action": ("open_models", None),
            },
            {
                "group": "ACTIONS",
                "title": f"Cycle execution mode (now: {turn_mode_word(options)})",
                "shortcut": "S-Tab",
                "keywords": "mode build read-only dry-run agent plan",
                "action": ("cycle_mode", None),
            },
            {
                "group": "ACTIONS",
                "title": "Hide details sidebar" if sidebar_state["visible"] else "Show details sidebar",
                "shortcut": "^B",
                "keywords": "sidebar panel context details layout",
                "action": ("toggle_sidebar", None),
            },
            {
                "group": "ACTIONS",
                "title": "Hide Apsara mascot" if ui.mascot.enabled else "Show Apsara mascot",
                "shortcut": "/mascot",
                "keywords": "mascot sprite animation apsara",
                "action": ("toggle_mascot", None),
            },
            {
                "group": "ACTIONS",
                "title": "Start fresh conversation (clear history)",
                "shortcut": "/clear",
                "keywords": "new chat clear reset history",
                "action": ("run_cmd", "/clear"),
            },
            {
                "group": "WORKSPACE",
                "title": "Inspect Git diff & modified files",
                "shortcut": "/diff",
                "keywords": "git diff status changes workspace",
                "action": ("run_cmd", "/diff"),
            },
            {
                "group": "WORKSPACE",
                "title": "View session context & cost",
                "shortcut": "/status",
                "keywords": "status tokens budget cost usage",
                "action": ("run_cmd", "/status"),
            },
            {
                "group": "WORKSPACE",
                "title": "Inspect last turn internal steps",
                "shortcut": "/details",
                "keywords": "details trace tools reasoning",
                "action": ("run_cmd", "/details"),
            },
            {
                "group": "WORKSPACE",
                "title": "List atomic turn checkpoints",
                "shortcut": "/turns",
                "keywords": "checkpoints undo rollback turns",
                "action": ("run_cmd", "/turns"),
            },
            {
                "group": "WORKSPACE",
                "title": "List provider API keys",
                "shortcut": "/key list",
                "keywords": "api key auth credentials",
                "action": ("run_cmd", "/key list"),
            },
            {
                "group": "COMMANDS",
                "title": "Show all slash commands",
                "shortcut": "/help",
                "keywords": "help commands shortcuts reference",
                "action": ("run_cmd", "/help"),
            },
            {
                "group": "COMMANDS",
                "title": "List enabled tools & MCP connectors",
                "shortcut": "/tools",
                "keywords": "tools mcp plugins",
                "action": ("run_cmd", "/tools"),
            },
            {
                "group": "COMMANDS",
                "title": "Browse installed skills",
                "shortcut": "/skills",
                "keywords": "skills workflows",
                "action": ("run_cmd", "/skills"),
            },
            {
                "group": "COMMANDS",
                "title": "Export latest run as Markdown report",
                "shortcut": "/report",
                "keywords": "report markdown export",
                "action": ("run_cmd", "/report"),
            },
            {
                "group": "COMMANDS",
                "title": "Quit Apsara CLI",
                "shortcut": "^D",
                "keywords": "exit quit close",
                "action": ("exit_app", None),
            },
        ]
        q = query.strip().lower()
        if not q:
            return all_items
        return [
            item
            for item in all_items
            if q in item["title"].lower()
            or q in item["keywords"].lower()
            or q in item["shortcut"].lower()
            or q in item["group"].lower()
        ]

    def _refresh_palette_items() -> None:
        items = _palette_entries(palette_modal["query"])
        palette_modal["items"] = items
        if not items:
            palette_modal["selected"] = 0
        else:
            palette_modal["selected"] = max(0, min(palette_modal["selected"], len(items) - 1))

    def _open_palette() -> None:
        if approval["active"] or picker["active"] or keyprompt["mode"] is not None:
            return
        palette_modal["query"] = ""
        palette_modal["selected"] = 0
        _refresh_palette_items()
        palette_modal["full_rows"] = len(_palette_lines()[0])
        palette_window.vertical_scroll = 0
        palette_modal["active"] = True
        ui._invalidate()

    def _close_palette() -> None:
        palette_modal["active"] = False
        palette_modal["query"] = ""
        ui._invalidate()

    def _execute_palette_selection(event) -> None:
        items = palette_modal["items"]
        if not items:
            _close_palette()
            return
        chosen = items[palette_modal["selected"]]
        kind, payload = chosen["action"]
        _close_palette()

        if kind == "theme_toggle":
            new_p = ui.toggle_theme_mode(config_theme=getattr(config, "theme", None))
            if not state["welcome"]:
                ui.success(f"Switched theme to {new_p.name} ({new_p.mode}).")
            return
        if kind == "cycle_mode":
            new_mode = _cycle_execution_mode(options)
            if not state["welcome"]:
                ui.info(f"Mode switched to {new_mode}.")
            ui._invalidate()
            return
        if kind == "toggle_sidebar":
            sidebar_state["visible"] = not sidebar_state["visible"]
            ui.sidebar_visible = sidebar_state["visible"]
            ui._invalidate()
            return
        if kind == "toggle_mascot":
            ui.mascot.enabled = not ui.mascot.enabled
            ui._mascot_changed()
            return
        if kind == "exit_app":
            event.app.exit()
            return
        if kind == "open_models":
            if state["welcome"]:
                state["welcome"] = False
                event.app.layout.focus(chat_input_window)
            event.app.create_background_task(_run_model_picker(""))
            return
        if kind == "run_cmd" and isinstance(payload, str):
            if state["welcome"]:
                state["welcome"] = False
                event.app.layout.focus(chat_input_window)
            if not state["busy"]:
                state["busy"] = True
                follow["on"] = True
                event.app.create_background_task(_handle_submission(payload))

    def _palette_lines() -> tuple[list[str], int]:
        p = ui.palette
        width = _dialog_width(_PALETTE_WIDTH) - 7  # panel padding and the scrollbar
        out: list[str] = []
        cursor = 0
        group = None
        for index, item in enumerate(palette_modal["items"]):
            if item["group"] != group:
                group = item["group"]
                if out:
                    out.append("")
                out.append(ui.style(group.capitalize(), "1", fg_ansi(p.ink_muted)))
            selected = index == palette_modal["selected"]
            if selected:
                cursor = len(out)
            shortcut = item["shortcut"]
            title = _clip(item["title"], width - 5 - len(shortcut))
            gap = " " * (width - 3 - cell_width(title) - len(shortcut))
            name_style = ("1", fg_ansi(p.accent)) if selected else (fg_ansi(p.ink),)
            keys = ui.style(shortcut, fg_ansi(p.ink_secondary if selected else p.ink_muted))
            out.append(_modal_row(ui, f"{ui.style(title, *name_style)}{gap}{keys}", width, selected))
        return out or [ui.style("No matching actions or commands.", fg_ansi(p.ink_secondary))], cursor

    _PALETTE_WIDTH = 74

    palette_centered, palette_window = _make_dialog(
        title="Command palette", name="palette", widest=_PALETTE_WIDTH, active=palette_active,
        note=lambda: "^K",
        query=lambda: palette_modal["query"],
        placeholder="Search actions and commands",
        count=lambda: f"{len(palette_modal['items'])} found",
        lines=_palette_lines,
        full_rows=lambda: palette_modal["full_rows"],
        keys=[("↑↓", "move"), ("enter", "run"), ("esc", "close"), ("pgup/pgdn", "jump")],
    )

    body = FloatContainer(
        content=DynamicContainer(lambda: welcome_root if state["welcome"] else chat_root),
        style="class:surface",
        floats=[
            Float(
                xcursor=True,
                ycursor=True,
                content=CompletionsMenu(max_height=14, scroll_offset=1),
            ),
            Float(left=0, right=0, top=0, bottom=0, content=picker_centered),
            Float(left=0, right=0, top=0, bottom=0, content=palette_centered),
        ],
    )

    # ── Model picker helpers ─────────────────────────────────────────────

    def _render_picker() -> None:
        ui._invalidate()

    def _apply_picker_filter(query: str) -> bool:
        """Search the models; the best match, or the current model, is selected."""
        picker["filter"] = query
        picker["sections"] = _picker_sections(query)
        entries = _picker_entries()
        picker["selected"] = 0 if query else next(
            (i for i, entry in enumerate(entries) if entry.model_id == state["model"]), 0
        )
        picker_window.vertical_scroll = 0
        _render_picker()
        return bool(entries)

    def _picker_move(delta: int, *, wrap: bool = True) -> None:
        count = len(_picker_entries())
        if count:
            target = picker["selected"] + delta
            picker["selected"] = target % count if wrap else max(0, min(count - 1, target))
            _render_picker()

    def _picker_resolve(model_id) -> None:
        fut = picker["future"]
        if fut is not None and not fut.done():
            fut.set_result(model_id)

    async def _run_model_picker(filt: str) -> None:
        installed = await asyncio.to_thread(discover_ollama_models)
        # None means Ollama did not answer, which is not the same as nothing installed.
        picker["installed"] = None if installed is None else {entry.model_id.lower() for entry in installed}
        _apply_picker_filter("")
        picker["full_rows"] = len(_picker_lines()[0])
        if filt and not _apply_picker_filter(filt):
            ui.warning(f"No models match '{filt}'. Try a provider like 'openai', 'groq', 'anthropic'.")
            return

        picker["future"] = asyncio.get_event_loop().create_future()
        picker["active"] = True
        picker_window.vertical_scroll = 0
        _render_picker()
        try:
            chosen = await picker["future"]
        finally:
            picker["active"] = False
            picker["future"] = None

        input_buffer.reset()
        ui._invalidate()
        if chosen is None:
            if not ui.lines:  # opened from the welcome screen: go back to it
                state["welcome"] = True
                app.layout.focus(welcome_input_window)
            return
        await _switch_and_report("/models", chosen)

    async def _switch_and_report(command: str, name: str) -> None:
        if ui.lines:
            ui.lines.append("")
        start = len(ui.lines)
        state["model"] = await _switch_model_tui(name)
        ui.collapse_command(command, start)

    # ── Inline API-key entry (native, in-pane) ───────────────────────────

    def _kp_resolve(value) -> None:
        fut = keyprompt["future"]
        if fut is not None and not fut.done():
            fut.set_result(value)

    async def _prompt_for_key(env_var: str) -> Optional[str]:
        p = ui.palette
        previous_activity = ui.mascot.state
        ui.set_mascot_state("waiting")
        ui.lines.append(
            f"  {ui.style('?', '1', fg_ansi(p.accent))} Enter your {ui.style(env_var, '1', fg_ansi(p.accent))}"
        )
        keyprompt.update(label=env_var, keys=[("enter", "continue"), ("esc", "skip")])
        input_buffer.reset()
        keyprompt["future"] = asyncio.get_event_loop().create_future()
        keyprompt["mode"] = "key"
        ui.asking = "Waiting for your key"
        ui._invalidate()
        try:
            raw = await keyprompt["future"]
        finally:
            keyprompt["mode"] = None
            keyprompt["future"] = None
            ui.asking = ""
            input_buffer.reset()
            ui.set_mascot_state(previous_activity)
        return raw.strip() or None

    async def _prompt_yes_no(
        question: str, yes_label: str = "y  save", no_label: str = "n  session only"
    ) -> bool:
        p = ui.palette
        # "y  switch" -> the key and what it does, shown where the user is looking.
        choices = [tuple(label.split(None, 1)) for label in (yes_label, no_label)]
        ask = f"  {ui.style('?', '1', fg_ansi(p.accent))} {question}"
        ui.lines.append(ask)
        row = len(ui.lines) - 1
        keyprompt.update(
            label=f"{question} ({choices[0][0]} = {choices[0][1]}, {choices[1][0]} = {choices[1][1]})",
            keys=choices,
        )
        keyprompt["future"] = asyncio.get_event_loop().create_future()
        keyprompt["mode"] = "yesno"
        ui.asking = "Waiting for your answer"
        ui._invalidate()
        try:
            answer = await keyprompt["future"]
        finally:
            keyprompt["mode"] = None
            keyprompt["future"] = None
            ui.asking = ""
        if row < len(ui.lines) and ui.lines[row] == ask:
            ui.lines[row] = f"{ask}  {ui.style('Yes' if answer else 'No', '1', fg_ansi(p.ink_muted))}"
        return answer

    async def _switch_model_tui(raw_name: str) -> str:
        from apsara_cli.engine.models import resolve_model_id

        p = ui.palette
        resolved = resolve_model_id(raw_name)
        entry = lookup_model(raw_name)
        if entry is None:
            ui.warning(
                f"'{raw_name}' is not in the built-in registry. Its pricing is unknown "
                "and the provider may bill requests."
            )
            if resolved != state["model"] and not await _prompt_yes_no(
                "Switch to this custom model?", "y  switch", "n  cancel"
            ):
                ui.info("Model switch cancelled — continuing with the current model.")
                return state["model"]
            if resolved != state["model"]:
                ui.info(f"Switched to {ui.style(resolved, '1', fg_ansi(p.accent))}")
            _refresh_context_usage(ui, history, resolved)
            return resolved

        selectable, health_message = model_availability(entry)
        if not selectable:
            ui.error(health_message)
            return state["model"]
        if health_message:
            ui.warning(health_message)

        ctx = format_context_window(entry.context_window)
        ui.print_line()
        ui.print_line(
            f"  {ui.style('●', '1', fg_ansi(p.accent))} "
            f"{ui.style(entry.display_name, '1', fg_ansi(p.ink))}  "
            f"{ui.dim(entry.model_id)}  {ui.dim(ctx + ' ctx')}"
        )
        ui.print_line(f"  {ui.dim(model_price_label(entry.model_id))}")
        if entry.tier == "paid" and resolved != state["model"]:
            ui.warning(
                f"{entry.display_name} is a paid model. Requests may be billed by "
                f"{entry.provider.capitalize()} at its current rates."
            )
            confirmed = await _prompt_yes_no("Switch to this paid model?", "y  switch", "n  cancel")
            if not confirmed:
                ui.info("Model switch cancelled — continuing with the current model.")
                return state["model"]
        if entry.tier == "local":
            ui.print_line(f"  {ui.style('✓ local model — no API key required', fg_ansi(p.success))}")
        elif is_key_available(entry):
            ui.print_line(f"  {ui.style(f'✓ {entry.env_var} is set', fg_ansi(p.success))}")
        else:
            ui.print_line(
                f"  {ui.style('○', fg_ansi(p.danger))} "
                f"{ui.style(entry.env_var, '1', fg_ansi(p.accent))} "
                f"{ui.style('is not set', fg_ansi(p.danger))}"
            )
            raw_key = await _prompt_for_key(entry.env_var)
            if raw_key:
                from apsara_cli.engine.models import validate_key_format
                looks_valid, message = validate_key_format(entry.env_var, raw_key)
                if not looks_valid:
                    ui.warning(f"That doesn't match the usual format. {message}")
                    if not await _prompt_yes_no("Use this key anyway?", "y  use", "n  cancel"):
                        raw_key = None
            if raw_key:
                os.environ[entry.env_var] = raw_key
                ui.success(f"{entry.env_var} active for this session.")
                if await _prompt_yes_no("Save securely for future sessions?"):
                    try:
                        from apsara_cli.cli.auth import save_provider_key
                        save_provider_key(
                            entry.provider,
                            api_key=raw_key,
                            default_model=entry.model_id,
                        )
                        ui.success("Saved securely to ~/.apsara/credentials.json")
                    except Exception as exc:
                        ui.error(f"Could not save the provider key: {exc}")
                else:
                    ui.info("Key active for this session only — not saved to disk.")
            else:
                ui.warning(f"No key entered. Use /key set {entry.provider} when you're ready.")

        if resolved != state["model"]:
            ui.info(f"Switched to {ui.style(resolved, '1', fg_ansi(p.accent))}")
        _refresh_context_usage(ui, history, resolved)
        return resolved

    # ── Native inline approval bridge ────────────────────────────────────

    def _native_confirm(action: str, payload: dict[str, Any]) -> bool:
        is_trust = action == "trust_workspace_code"
        allows_blanket = action_allows_blanket_approval(action)
        if ui.approve_all and allows_blanket:
            return True

        title, preview, diff_preview, diff_full, _diff_editor, _path_hint = describe_action(
            action, payload
        )
        done = threading.Event()
        approval.update({
            "active": True,
            "action": action.replace("_", " "),
            "title": title,
            "preview": diff_preview or preview or "",
            "full": diff_full or diff_preview or preview or "",
            "show_full": False,
            "result": "reject",
            "event": done,
            "is_trust": is_trust,
            "allow_always": allows_blanket,
        })
        approval_window.vertical_scroll = 0
        ui.stop_spinner()
        ui.set_mascot_state("waiting")
        ui._invalidate()
        done.wait()

        result = approval["result"]
        if result == "always" and allows_blanket:
            ui.approve_all = True
        ui.set_mascot_state("working")
        ui.start_spinner("Apsara is working")
        return result in {"approve", "always"}

    # ── Key Bindings ─────────────────────────────────────────────────────

    kb = KeyBindings()

    @kb.add("c-c", filter=~any_modal & ~kp_any)
    def _interrupt(event) -> None:
        if state["busy"]:
            if turn_controller.cancel():
                ui.warning("Cancelling the active turn…")
            return
        if input_buffer.text:  # clear the draft first, like a shell
            input_buffer.reset()
            return
        if time.monotonic() < exit_armed["until"]:
            event.app.exit()
            return
        exit_armed["until"] = time.monotonic() + 2.0
        event.app.invalidate()

    @kb.add("c-d", filter=~approval_active)
    def _eof(event) -> None:
        event.app.exit()

    @kb.add("escape", "enter", filter=~any_modal & ~kp_any)
    def _newline(event) -> None:
        event.current_buffer.insert_text("\n")

    @kb.add("s-tab", filter=~any_modal & ~kp_any)
    def _cycle_mode_key(event) -> None:
        """Shift+Tab cycles Build -> Read-only -> Dry-run live like Desktop's mode pill."""
        if state["busy"]:
            return
        new_mode = _cycle_execution_mode(options)
        if not state["welcome"]:
            ui.info(f"Mode switched to {new_mode}.")
        event.app.invalidate()

    # Quick-starter Alt+1..4 shortcuts on the Welcome screen
    for _idx, (_num, _lbl, _starter_prompt) in enumerate(_QUICK_STARTERS):
        def _make_starter_handler(prompt_text: str):
            def _handler(event) -> None:
                if not state["welcome"] or state["busy"]:
                    return
                input_buffer.text = prompt_text
                input_buffer.cursor_position = len(prompt_text)
                event.app.invalidate()
            return _handler

        kb.add("escape", _num, filter=Condition(lambda: state["welcome"]) & ~any_modal & ~kp_any)(
            _make_starter_handler(_starter_prompt)
        )

    # ── Native action-review overlay bindings ────────────────────────────

    def _approval_resolve(result: str) -> None:
        approval["result"] = result
        approval["active"] = False
        done = approval.get("event")
        if done is not None:
            done.set()
        ui._invalidate()

    @kb.add("enter", filter=approval_active, eager=True)
    @kb.add("y", filter=approval_active, eager=True)
    @kb.add("Y", filter=approval_active, eager=True)
    def _approval_accept(event) -> None:
        _approval_resolve("approve")

    @kb.add("a", filter=approval_active, eager=True)
    @kb.add("A", filter=approval_active, eager=True)
    def _approval_always(event) -> None:
        if approval.get("allow_always"):
            _approval_resolve("always")

    @kb.add("n", filter=approval_active, eager=True)
    @kb.add("N", filter=approval_active, eager=True)
    @kb.add("q", filter=approval_active, eager=True)
    @kb.add("escape", filter=approval_active, eager=True)
    @kb.add("c-c", filter=approval_active, eager=True)
    def _approval_reject(event) -> None:
        _approval_resolve("reject")

    @kb.add("v", filter=approval_active, eager=True)
    @kb.add("V", filter=approval_active, eager=True)
    def _approval_toggle_full(event) -> None:
        if approval.get("full") and approval.get("full") != approval.get("preview"):
            approval["show_full"] = not approval["show_full"]
            approval_window.vertical_scroll = 0
            ui._invalidate()

    @kb.add("up", filter=approval_active, eager=True)
    @kb.add("k", filter=approval_active, eager=True)
    def _approval_scroll_up(event) -> None:
        approval_window.vertical_scroll = max(approval_window.vertical_scroll - 1, 0)

    @kb.add("down", filter=approval_active, eager=True)
    @kb.add("j", filter=approval_active, eager=True)
    def _approval_scroll_down(event) -> None:
        approval_window.vertical_scroll += 1

    @kb.add("pageup", filter=approval_active, eager=True)
    def _approval_page_up(event) -> None:
        approval_window.vertical_scroll = max(approval_window.vertical_scroll - 10, 0)

    @kb.add("pagedown", filter=approval_active, eager=True)
    def _approval_page_down(event) -> None:
        approval_window.vertical_scroll += 10

    # ── /models picker bindings ──────────────────────────────────────────

    @kb.add("up", filter=picker_active, eager=True)
    def _picker_up(event) -> None:
        _picker_move(-1)

    @kb.add("down", filter=picker_active, eager=True)
    def _picker_down(event) -> None:
        _picker_move(1)

    @kb.add("pageup", filter=picker_active, eager=True)
    def _picker_page_up(event) -> None:
        _picker_move(-8, wrap=False)

    @kb.add("pagedown", filter=picker_active, eager=True)
    def _picker_page_down(event) -> None:
        _picker_move(8, wrap=False)

    @kb.add("enter", filter=picker_active, eager=True)
    def _picker_accept(event) -> None:
        entries = _picker_entries()
        if entries and model_availability(entries[picker["selected"]])[0]:
            _picker_resolve(entries[picker["selected"]].model_id)

    @kb.add("escape", filter=picker_active, eager=True)
    @kb.add("c-c", filter=picker_active, eager=True)
    def _picker_cancel(event) -> None:
        _picker_resolve(None)

    @kb.add("backspace", filter=picker_active, eager=True)
    def _picker_backspace(event) -> None:
        _apply_picker_filter(picker["filter"][:-1])

    @kb.add(Keys.Any, filter=picker_active, eager=True, is_global=True)
    def _picker_search(event) -> None:
        char = event.data
        if char and char.isprintable():
            _apply_picker_filter(picker["filter"] + char)

    # ── Command Palette bindings (Ctrl+K / Ctrl+P) ───────────────────────

    @kb.add("c-k", filter=~approval_active & ~picker_active & ~kp_any, eager=True)
    @kb.add("c-p", filter=~approval_active & ~picker_active & ~kp_any, eager=True)
    def _toggle_palette_key(event) -> None:
        if palette_modal["active"]:
            _close_palette()
        else:
            _open_palette()

    @kb.add("up", filter=palette_active, eager=True)
    def _palette_up(event) -> None:
        items = palette_modal["items"]
        if items:
            palette_modal["selected"] = (palette_modal["selected"] - 1) % len(items)
            ui._invalidate()

    @kb.add("down", filter=palette_active, eager=True)
    def _palette_down(event) -> None:
        items = palette_modal["items"]
        if items:
            palette_modal["selected"] = (palette_modal["selected"] + 1) % len(items)
            ui._invalidate()

    @kb.add("pageup", filter=palette_active, eager=True)
    def _palette_page_up(event) -> None:
        palette_modal["selected"] = max(0, palette_modal["selected"] - 8)
        ui._invalidate()

    @kb.add("pagedown", filter=palette_active, eager=True)
    def _palette_page_down(event) -> None:
        palette_modal["selected"] = max(0, min(len(palette_modal["items"]) - 1, palette_modal["selected"] + 8))
        ui._invalidate()

    @kb.add("enter", filter=palette_active, eager=True)
    def _palette_accept(event) -> None:
        _execute_palette_selection(event)

    @kb.add("escape", filter=palette_active, eager=True)
    @kb.add("c-c", filter=palette_active, eager=True)
    def _palette_cancel(event) -> None:
        _close_palette()

    @kb.add("backspace", filter=palette_active, eager=True)
    def _palette_backspace(event) -> None:
        palette_modal["query"] = palette_modal["query"][:-1]
        palette_modal["selected"] = 0
        _refresh_palette_items()
        ui._invalidate()

    @kb.add(Keys.Any, filter=palette_active, eager=True, is_global=True)
    def _palette_search(event) -> None:
        char = event.data
        if char and char.isprintable():
            palette_modal["query"] += char
            palette_modal["selected"] = 0
            _refresh_palette_items()
            ui._invalidate()

    # ── Inline key-prompt bindings ───────────────────────────────────────

    @kb.add("enter", filter=kp_key, eager=True)
    def _kp_key_submit(event) -> None:
        text = input_buffer.text
        input_buffer.reset()
        _kp_resolve(text)

    @kb.add("escape", filter=kp_key, eager=True)
    def _kp_key_skip(event) -> None:
        input_buffer.reset()
        _kp_resolve("")

    @kb.add("y", filter=kp_yesno, eager=True)
    @kb.add("Y", filter=kp_yesno, eager=True)
    @kb.add("enter", filter=kp_yesno, eager=True)
    def _kp_yes(event) -> None:
        _kp_resolve(True)

    @kb.add(Keys.Any, filter=kp_yesno, eager=True)
    def _kp_ignore(event) -> None:
        """Only the offered keys answer; anything else would hide the question."""

    @kb.add("n", filter=kp_yesno, eager=True)
    @kb.add("N", filter=kp_yesno, eager=True)
    @kb.add("escape", filter=kp_yesno, eager=True)
    def _kp_no(event) -> None:
        _kp_resolve(False)

    # ── Sidebar & Scroll bindings ────────────────────────────────────────

    @kb.add("c-b", filter=~any_modal)
    def _toggle_sidebar(event) -> None:
        sidebar_state["visible"] = not sidebar_state["visible"]
        ui.sidebar_visible = sidebar_state["visible"]
        event.app.invalidate()

    @kb.add("c-up", filter=~any_modal)
    def _scroll_sidebar_up(event) -> None:
        if not sidebar_state["visible"]:
            return
        sidebar_window.vertical_scroll = max(sidebar_window.vertical_scroll - 1, 0)
        event.app.invalidate()

    @kb.add("c-down", filter=~any_modal)
    def _scroll_sidebar_down(event) -> None:
        if not sidebar_state["visible"]:
            return
        info = sidebar_window.render_info
        max_scroll = max(info.content_height - info.window_height, 0) if info else 0
        sidebar_window.vertical_scroll = min(sidebar_window.vertical_scroll + 1, max_scroll)
        event.app.invalidate()

    @kb.add("pageup", filter=~any_modal)
    def _scroll_up(event) -> None:
        ri = chat_window.render_info
        page = max((ri.window_height if ri else 10) - 1, 1)
        follow["on"] = False
        chat_window.vertical_scroll = max(chat_window.vertical_scroll - page, 0)

    @kb.add("pagedown", filter=~any_modal)
    def _scroll_down(event) -> None:
        ri = chat_window.render_info
        page = max((ri.window_height if ri else 10) - 1, 1)
        max_scroll = _chat_max_scroll()
        new_scroll = min(chat_window.vertical_scroll + page, max_scroll)
        chat_window.vertical_scroll = new_scroll
        if new_scroll >= max_scroll:
            follow["on"] = True
            follow["last_set"] = new_scroll

    # ── Submission handler ───────────────────────────────────────────────

    async def _handle_submission(text: str) -> None:
        completed = False
        try:
            if text == "/models" or text.startswith("/models "):
                await _run_model_picker(text[len("/models"):].strip().lower())
                completed = True
                return

            if text.startswith("/model "):
                raw_name = text[len("/model "):].strip()
                if not raw_name:
                    ui.error("Usage: /model <model-id-or-alias>")
                    return
                await _switch_and_report(text, raw_name)
                completed = True
                return

            if text == "/clear":
                ui.lines.clear()
            unsaved = options.stateless and any(m.get("role") == "user" for m in history)
            if text in {"/exit", "/quit"} and unsaved:
                if await _prompt_yes_no("This conversation is not saved. Quit?", "y  quit", "n  stay"):
                    app.exit()
                completed = True
                return
            if text.startswith("/"):
                if ui.lines:
                    ui.lines.append("")
                start = len(ui.lines)
                keep, new_model = handle_chat_command(
                    text, history, state["model"], options, config, ui
                )
                state["model"] = new_model
                git_cache.invalidate()
                _show_panel(ui.collapse_command(text, start))
                completed = True
                if not keep:
                    app.exit()
                return

            ui.append_user_message(text)

            if _model_needs_key(state["model"]):
                state["model"] = await _switch_model_tui(state["model"])
                if _model_needs_key(state["model"]):
                    ui.warning("A provider key is required before this request can run.")
                    ui.set_mascot_state("blocked")
                    return

            def _run_agent_turn():
                return turn_controller.run(
                    execute_instruction(text, state["model"], list(history), options, ui)
                )

            try:
                new_history, usage = await asyncio.to_thread(_run_agent_turn)
            except asyncio.CancelledError:
                ui.stop_spinner()
                ui.set_mascot_state("cancelled")
                ui.append_turn_footer("cancelled")
                ui.print_line(f"      {ui.dim('Your conversation and file checkpoints are preserved.')}")
                return
            history[:] = new_history
            if usage and usage.get("total_tokens") is not None:
                ui.usage(usage)
            save_if_needed(history, state["model"], options, ui)
            git_cache.invalidate()
            ui.mascot.finish_turn(ui._turn_outcome, getattr(ui, "last_run_state", "completed"))
            completed = ui._turn_outcome not in {"blocked", "error", "cancelled", "failed"}
        except Exception as exc:
            ui.stop_spinner()
            ui.set_mascot_state("error")
            ui.error(f"Turn failed: {exc}")
        finally:
            state["busy"] = False
            if queued and completed and app.is_running:
                _start(queued.pop(0))
            elif queued:
                # The turn stopped early, so hand the queue back to be reviewed.
                draft = [input_buffer.text] if input_buffer.text else []
                input_buffer.text = "\n".join([*queued, *draft])
                input_buffer.cursor_position = len(input_buffer.text)
                queued.clear()
            ui._invalidate()

    def _start(text: str) -> None:
        state["busy"] = True
        follow["on"] = True
        if not text.startswith("/"):
            ui.mascot.begin_turn()
            ui._invalidate()
        app.create_background_task(_handle_submission(text))

    @kb.add(
        "enter",
        filter=(
            Condition(lambda: bool(input_buffer.complete_state))
            & ~any_modal
            & ~kp_any
        ),
    )
    def _accept_completion(event) -> None:
        """Enter in the suggestion menu: fill in the highlighted item, else send."""
        complete = input_buffer.complete_state
        chosen = complete.current_completion if complete else None
        if chosen is None and complete and len(complete.completions) == 1:
            chosen = complete.completions[0]
        if chosen is not None:
            # Fill it in and let the user add arguments or press Enter again.
            input_buffer.apply_completion(chosen)
            input_buffer.cancel_completion()
            return
        input_buffer.cancel_completion()
        _submit(event)

    @kb.add(
        "enter",
        filter=(
            Condition(lambda: not input_buffer.complete_state)
            & ~any_modal
            & ~kp_any
        ),
    )
    def _submit(event) -> None:
        text = input_buffer.text.strip()
        input_buffer.reset()
        if not text:
            return
        if state["busy"]:
            queued.append(text)
            return
        # Allow /theme switching directly on the welcome screen without forcing chat transition!
        if state["welcome"] and (text == "/theme" or text.startswith("/theme ")):
            choice = text[len("/theme"):].strip().lower()
            if choice in {"dark", "light", "toggle", "dusk", "sandstone", "khmer-dusk", "angkor-sandstone"}:
                if choice == "toggle":
                    ui.toggle_theme_mode(config_theme=getattr(config, "theme", None))
                else:
                    ui.set_theme_mode(choice, config_theme=getattr(config, "theme", None))
                event.app.invalidate()
                return
        # A bare starter number fills in its prompt, ready to edit or send.
        starter = next((prompt for number, _label, prompt in _QUICK_STARTERS if number == text), None)
        if state["welcome"] and starter:
            input_buffer.text = starter
            input_buffer.cursor_position = len(starter)
            return
        if state["welcome"]:
            state["welcome"] = False
            event.app.layout.focus(chat_input_window)
        _start(text)

    app = Application(
        layout=Layout(
            body,
            focused_element=welcome_input_window if state["welcome"] else chat_input_window,
        ),
        key_bindings=kb,
        style=DynamicStyle(lambda: style_ref[0]),
        color_depth=color_depth_for_ui(options.use_color),
        full_screen=True,
        mouse_support=True,
        before_render=_before_render,
        after_render=_after_render,
    )
    app.ttimeoutlen = 0.05
    ui.attach(app)
    ui.native_confirmation_handler = _native_confirm

    if history:
        _restore_history(ui, history)

    await app.run_async(pre_run=lambda: app.create_background_task(ui._mascot_loop()))
    return 0
