import asyncio
import os
from pathlib import Path
from typing import Optional

try:
    from prompt_toolkit import PromptSession
    from prompt_toolkit.history import FileHistory
    from prompt_toolkit.auto_suggest import AutoSuggestFromHistory
    from prompt_toolkit.completion import Completer, Completion
    from prompt_toolkit.key_binding import KeyBindings
    from prompt_toolkit.formatted_text import ANSI
    from prompt_toolkit.styles import Style
    from prompt_toolkit.output.color_depth import ColorDepth
    from prompt_toolkit.filters import Condition, is_done
    from prompt_toolkit.layout import HSplit, Layout, Window, ConditionalContainer
    from prompt_toolkit.layout.controls import FormattedTextControl
    from prompt_toolkit.layout.dimension import Dimension
    HAS_PROMPT_TOOLKIT = True
except ImportError:
    HAS_PROMPT_TOOLKIT = False

_KEY_PROVIDERS = ["openai", "anthropic", "groq", "google", "xai", "mistral", "deepseek"]
_ALL_PROVIDERS = _KEY_PROVIDERS + ["ollama"]

_TOP_LEVEL = [
    "/help", "/details", "/clear", "/history", "/tools", "/skills", "/add", "/bug",
    "/status", "/model", "/models", "/theme", "/key", "/session", "/save", "/mascot",
    "/sessions", "/usage", "/budget", "/diff", "/turns", "/undo-turn", "/checkpoints", "/undo", "/processes", "/logs", "/stop",
    "/report", "/memory", "/exit", "/quit",
]

_COMMAND_DESCRIPTIONS: dict[str, str] = {
    "/help": "Show all slash commands",
    "/details": "Inspect internal agent steps from last turn",
    "/clear": "Clear in-memory conversation history",
    "/history": "Show recent conversation turns",
    "/tools": "List enabled workspace & MCP tools",
    "/skills": "Browse or preview installed skills",
    "/add": "Pin a file into conversation context",
    "/bug": "Save a privacy-safe diagnostic bundle",
    "/status": "Context usage, health, and session cost",
    "/model": "Show or switch the active model",
    "/models": "Open interactive model picker",
    "/theme": "Switch Khmer Dusk (dark) / Angkor Sandstone (light)",
    "/key": "List, add, or remove provider API keys",
    "/session": "Show active session & workspace info",
    "/save": "Persist the current session immediately",
    "/mascot": "Toggle Apsara mascot visibility or motion",
    "/sessions": "List or clear saved sessions",
    "/usage": "Token totals by model and saved session",
    "/budget": "Inspect active turn step/tool/token budgets",
    "/diff": "Show Git status and workspace changes",
    "/turns": "List atomic checkpoints by agent turn",
    "/undo-turn": "Roll back changes from an agent turn",
    "/checkpoints": "List automatic file snapshots",
    "/undo": "Restore a file checkpoint snapshot",
    "/processes": "List running background processes",
    "/logs": "Inspect output from a background process",
    "/stop": "Terminate a background process",
    "/report": "Export the latest run as Markdown",
    "/memory": "View or add persistent project notes",
    "/exit": "Quit Apsara CLI",
    "/quit": "Quit Apsara CLI",
}

_SUB_COMMANDS: dict[str, list[str]] = {
    "/theme": ["dark", "light", "toggle"],
    "/mascot": ["on", "off", "still", "animate"],
    "/key": ["list", "set", "remove", *[f"set {p}" for p in _KEY_PROVIDERS], *[f"remove {p}" for p in _KEY_PROVIDERS]],
    "/models": list(_ALL_PROVIDERS),
    "/sessions": ["clear"],
    "/memory": ["show", "add"],
    "/bug": ["--include-content"],
}

_SKIP_INDEX_DIRS = frozenset({
    ".git", ".hg", ".svn", ".venv", "venv", "node_modules", "__pycache__",
    ".pytest_cache", ".mypy_cache", ".ruff_cache", "dist", "build", ".next",
    "target", ".dart_tool", ".apsara", ".apsara-cli",
})


class WorkspaceFileIndex:
    """Fast cached workspace file list for Desktop-style ``@file`` autocomplete."""

    def __init__(self, workspace_root: Path, max_files: int = 800, ttl_seconds: float = 10.0) -> None:
        self.workspace_root = workspace_root
        self.max_files = max_files
        self.ttl_seconds = ttl_seconds
        self._files: list[str] = []
        self._loaded_at: float = 0.0

    def files(self) -> list[str]:
        import time as _time

        now = _time.monotonic()
        if self._loaded_at and (now - self._loaded_at) < self.ttl_seconds:
            return self._files
        self._loaded_at = now
        found: list[str] = []
        try:
            root = self.workspace_root.resolve()
            for dirpath, dirnames, filenames in os.walk(root):
                dirnames[:] = sorted(
                    d for d in dirnames
                    if d not in _SKIP_INDEX_DIRS and not d.startswith(".")
                )
                for fname in sorted(filenames):
                    if fname.startswith(".") and fname not in {".env.example", ".gitignore"}:
                        continue
                    rel = os.path.relpath(os.path.join(dirpath, fname), root)
                    found.append(rel.replace(os.sep, "/"))
                    if len(found) >= self.max_files:
                        self._files = found
                        return self._files
        except OSError:
            pass
        self._files = found
        return self._files

    def search(self, query: str, limit: int = 8) -> list[str]:
        all_files = self.files()
        q = query.strip().lower()
        if not q:
            return all_files[:limit]

        scored: list[tuple[int, str]] = []
        for path in all_files:
            low = path.lower()
            base = path.rsplit("/", 1)[-1].lower()
            if base.startswith(q):
                scored.append((0, path))
            elif q in base:
                scored.append((1, path))
            elif q in low:
                scored.append((2, path))
            else:
                # Subsequence fuzzy match (e.g. "tui" -> "src/apsara_cli/cli/tui.py")
                it = iter(low)
                if all(ch in it for ch in q):
                    scored.append((3, path))
        scored.sort(key=lambda item: (item[0], len(item[1]), item[1]))
        return [path for _, path in scored[:limit]]


class SlashCompleter(Completer):
    """Progressive slash-command & Desktop-style ``@file`` workspace completer.

    Typing ``/`` shows top-level commands with short descriptions. After a known
    prefix (e.g. ``/key `` or ``/theme ``) the sub-commands appear instead.
    Typing ``@`` anywhere on a token boundary opens fuzzy workspace file matches
    when a ``workspace_root`` is provided.
    """

    def __init__(self, workspace_root: Optional[Path] = None) -> None:
        self._file_index = (
            WorkspaceFileIndex(workspace_root) if workspace_root is not None else None
        )

    def get_completions(self, document, complete_event):
        text = document.text_before_cursor

        # 1. Desktop-style @file fuzzy workspace file mention completion
        if self._file_index is not None:
            at_match = _detect_at_token(text)
            if at_match is not None:
                start_offset, query = at_match
                replace_len = len(text) - start_offset
                for rel_path in self._file_index.search(query, limit=8):
                    base = rel_path.rsplit("/", 1)[-1]
                    yield Completion(
                        f"@{rel_path}",
                        -replace_len,
                        display=f"@{base}",
                        display_meta=rel_path,
                    )
                return

        # 2. Slash commands
        if not text.startswith("/"):
            return

        word = document.get_word_before_cursor(WORD=True)

        # Decide whether to show top-level or sub-commands.
        parts = text.split(None, 1)  # e.g. ["/key", "list"]
        if len(parts) == 1 or (len(parts) == 2 and not text.endswith(" ")):
            prefix = parts[0]
            for cmd in _TOP_LEVEL:
                if cmd.startswith(prefix) and cmd != prefix:
                    yield Completion(
                        cmd,
                        -len(word),
                        display=cmd,
                        display_meta=_COMMAND_DESCRIPTIONS.get(cmd, ""),
                    )
        else:
            parent = parts[0]
            sub_commands = _SUB_COMMANDS.get(parent)
            if sub_commands is None:
                return
            suffix = parts[1] if len(parts) > 1 else ""
            for sub in sub_commands:
                if sub.startswith(suffix) and sub != suffix:
                    yield Completion(sub, -len(word), display=sub)


def _detect_at_token(text: str) -> Optional[tuple[int, str]]:
    """Return ``(at_index, query)`` when the cursor is inside an ``@file`` token."""
    if not text:
        return None
    i = len(text) - 1
    while i >= 0:
        ch = text[i]
        if ch in {" ", "\n", "\t"}:
            return None
        if ch == "@":
            if i == 0 or text[i - 1] in {" ", "\n", "\t", "("}:
                return (i, text[i + 1:])
            return None
        i -= 1
    return None

_session: Optional[object] = None
_input_chrome: dict[str, object] = {"footer": None, "continuation": "  ▌ "}


def color_depth_for_ui(use_color: Optional[bool]):
    """Let an explicit color choice override inherited NO_COLOR for the renderer."""
    if use_color is None or not HAS_PROMPT_TOOLKIT:
        return None
    if not use_color:
        return ColorDepth.DEPTH_1_BIT
    if os.environ.get("COLORTERM", "").lower() in {"truecolor", "24bit"}:
        return ColorDepth.DEPTH_24_BIT
    return ColorDepth.DEPTH_8_BIT


def _build_session(workspace_root: Path) -> object:
    history_dir = Path.home() / ".apsara"
    history_dir.mkdir(parents=True, exist_ok=True)

    from apsara_cli.shared.theme import KHMER_DUSK, build_inline_style

    completer = SlashCompleter(workspace_root=workspace_root)

    kb = KeyBindings()

    @kb.add("enter")
    def _submit(event):
        event.current_buffer.validate_and_handle()

    @kb.add("escape", "enter")
    def _newline(event):
        event.current_buffer.insert_text("\n")

    @kb.add("c-p")
    def _command_palette(event):
        """ctrl+p: browse every slash command in the completion menu."""
        buffer = event.current_buffer
        if not buffer.text.startswith("/"):
            buffer.text = "/"
            buffer.cursor_position = 1
        buffer.start_completion(select_first=False)

    session = PromptSession(
        history=FileHistory(str(history_dir / "input_history")),
        auto_suggest=AutoSuggestFromHistory(),
        completer=completer,
        complete_while_typing=True,
        key_bindings=kb,
        multiline=True,
        prompt_continuation=lambda width, line_number, is_soft_wrap: ANSI(
            str(_input_chrome["continuation"])
        ),
        reserve_space_for_menu=0,
        style=build_inline_style(KHMER_DUSK),
    )
    # Keep model/status directly below the composer without reserving the
    # terminal's bottom row. Retain PromptSession's editing, search and menus.
    original_layout = session.app.layout
    # Make room for an open completion menu, but keep idle input compact.
    original_layout.current_window.height = lambda: Dimension(
        min=8 if session.default_buffer.complete_state is not None else 1
    )
    footer = ConditionalContainer(
        Window(
            FormattedTextControl(lambda: ANSI(str(_input_chrome["footer"] or ""))),
            height=1,
            dont_extend_height=True,
        ),
        filter=Condition(lambda: _input_chrome["footer"] is not None) & ~is_done,
    )
    session.app.layout = Layout(
        HSplit([original_layout.container, footer]),
        focused_element=original_layout.current_control,
    )
    return session


async def get_password_async(prompt_text: str) -> str:
    """
    Read a masked secret (API key) using prompt_toolkit's password mode.
    Characters are hidden as the user types. Falls back to getpass when
    prompt_toolkit is unavailable.
    """
    if not HAS_PROMPT_TOOLKIT:
        import getpass as _gp
        return _gp.getpass(prompt_text)
    from prompt_toolkit import PromptSession as _PS
    from prompt_toolkit.formatted_text import ANSI as _ANSI
    session = _PS()
    try:
        return await session.prompt_async(_ANSI(prompt_text), is_password=True)
    except (EOFError, KeyboardInterrupt):
        return ""


async def get_input_async(
    prompt_text: str,
    workspace_root: Path,
    toolbar: Optional[str] = None,
    continuation: Optional[str] = None,
    use_color: Optional[bool] = None,
) -> str:
    """
    Async input using prompt_toolkit's prompt_async() so it doesn't conflict
    with the outer asyncio event loop started by asyncio.run() in parser.py.
    `toolbar` renders inline below the input while typing. Falls back to a stdin read
    when prompt_toolkit is unavailable. Raises KeyboardInterrupt or EOFError.
    """
    if not HAS_PROMPT_TOOLKIT:
        loop = asyncio.get_event_loop()
        result = await loop.run_in_executor(None, lambda: input(prompt_text))
        if toolbar:
            print(toolbar)
        return result

    global _session
    if _session is None:
        _session = _build_session(workspace_root)

    _input_chrome["footer"] = toolbar
    _input_chrome["continuation"] = continuation or "  ▌ "
    return await _session.prompt_async(
        ANSI(prompt_text),
        color_depth=color_depth_for_ui(use_color),
    )
