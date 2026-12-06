import asyncio
import subprocess

import pytest
from prompt_toolkit.application import Application, create_app_session
from prompt_toolkit.data_structures import Size
from prompt_toolkit.document import Document
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput
from prompt_toolkit.utils import get_cwidth
from pygments.token import Token

from apsara_cli.cli import chat, tui
from apsara_cli.cli.input import SlashCompleter
from apsara_cli.cli.options import resolve_runtime_options
from apsara_cli.cli.parser import build_parser
from apsara_cli.config.cli_config import load_cli_config
from apsara_cli.shared.theme import (
    ANGKOR_SANDSTONE,
    KHMER_DUSK,
    blend_hex,
    fg_ansi,
    normalize_theme_mode,
    pixel_activity_wave,
    pixel_divider,
    pygments_style_for_mode,
    read_git_status_summary,
    rich_theme_for_mode,
    time_of_day_greeting,
    topography_region_fragments,
)
from apsara_cli.shared.ui import ConsoleUI, Theme, highlight_prompt_tokens


# ── Palette & Theme Primitives ────────────────────────────────────────────────


def test_desktop_palettes_match_exact_desktop_tokens():
    assert KHMER_DUSK.mode == "dark"
    assert KHMER_DUSK.name == "Khmer Dusk"
    assert KHMER_DUSK.canvas == "#12151e"
    assert KHMER_DUSK.sidebar == "#0e1119"
    assert KHMER_DUSK.card == "#1c2332"
    assert KHMER_DUSK.code_bg == "#0f131c"
    assert KHMER_DUSK.accent == "#edc78b"
    assert KHMER_DUSK.thinking == "#61a4ff"
    assert KHMER_DUSK.success == "#54c488"
    assert KHMER_DUSK.danger == "#ef6c62"

    assert ANGKOR_SANDSTONE.mode == "light"
    assert ANGKOR_SANDSTONE.name == "Angkor Sandstone"
    assert ANGKOR_SANDSTONE.canvas == "#f4f2ea"
    assert ANGKOR_SANDSTONE.sidebar == "#ebe8de"
    assert ANGKOR_SANDSTONE.card == "#fcfaf2"
    assert ANGKOR_SANDSTONE.code_bg == "#f0ede3"
    assert ANGKOR_SANDSTONE.accent == "#a66e1b"
    assert ANGKOR_SANDSTONE.thinking == "#2e6fd8"
    assert ANGKOR_SANDSTONE.success == "#2a7e52"
    assert ANGKOR_SANDSTONE.danger == "#c9433b"


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("dark", "dark"),
        ("khmer-dusk", "dark"),
        ("dusk", "dark"),
        ("light", "light"),
        ("angkor-sandstone", "light"),
        ("sandstone", "light"),
    ],
)
def test_normalize_theme_mode_aliases(raw, expected):
    assert normalize_theme_mode(raw) == expected


def test_normalize_theme_mode_rejects_unknown():
    with pytest.raises(ValueError):
        normalize_theme_mode("neon-cyberpunk")


def test_blend_hex_endpoints_and_midpoint():
    # Composites fg over bg at opacity alpha in [0, 1].
    assert blend_hex("#ffffff", "#000000", 0.0) == "#000000"
    assert blend_hex("#ffffff", "#000000", 1.0) == "#ffffff"
    assert blend_hex("#ffffff", "#000000", 0.5) == "#808080"


@pytest.mark.parametrize("mode,palette", [("dark", KHMER_DUSK), ("light", ANGKOR_SANDSTONE)])
def test_pygments_and_rich_themes_set_explicit_contrast(mode, palette):
    pyg_style = pygments_style_for_mode(mode)
    assert pyg_style.background_color == palette.code_bg
    assert pyg_style.default_style == palette.ink
    assert pyg_style.styles[Token] == palette.ink

    rich_theme = rich_theme_for_mode(mode)
    assert "markdown.h1" in rich_theme.styles
    assert "markdown.code" in rich_theme.styles


def test_pixel_primitives_and_time_of_day_greeting():
    div_plain = pixel_divider(12, KHMER_DUSK, use_color=False, ascii_only=True)
    assert div_plain == "-" * 12

    div_color = pixel_divider(12, KHMER_DUSK, use_color=True, ascii_only=False)
    assert "─" in div_color
    assert "\033[" in div_color

    wave_plain = pixel_activity_wave(0, KHMER_DUSK.accent, KHMER_DUSK.canvas, use_color=False, ascii_only=True)
    assert wave_plain == "*.."
    wave_color = pixel_activity_wave(1, KHMER_DUSK.accent, KHMER_DUSK.canvas, use_color=True, ascii_only=False)
    assert "▪" in wave_color
    assert "\033[" in wave_color

    assert time_of_day_greeting(9) == "Good morning"
    assert time_of_day_greeting(14) == "Good afternoon"
    assert time_of_day_greeting(20) == "Good evening"
    assert time_of_day_greeting(2) == "Good morning"


def test_topography_region_fragments_sanctuary_and_disable():
    # Center of the canvas falls inside the elliptical sanctuary and stays blank.
    center = topography_region_fragments(
        region_x=50,
        region_y=18,
        region_w=20,
        region_h=4,
        total_cols=120,
        total_rows=40,
        palette=KHMER_DUSK,
        phase=0.0,
        use_color=True,
        enabled=True,
    )
    center_text = "".join(text for _, text in center).replace("\n", "")
    assert center_text.strip() == ""

    # Far left edge renders subtle ASCII code glyphs when enabled in color mode.
    edge = topography_region_fragments(
        region_x=0,
        region_y=0,
        region_w=18,
        region_h=12,
        total_cols=120,
        total_rows=40,
        palette=KHMER_DUSK,
        phase=3.0,
        use_color=True,
        enabled=True,
    )
    edge_text = "".join(text for _, text in edge).replace("\n", "")
    assert edge_text.strip() != ""

    # Disabled or no-color returns pure blank canvas cells.
    disabled = topography_region_fragments(
        region_x=0,
        region_y=0,
        region_w=18,
        region_h=6,
        total_cols=120,
        total_rows=40,
        palette=ANGKOR_SANDSTONE,
        phase=0.0,
        use_color=False,
        enabled=True,
    )
    assert "".join(text for _, text in disabled).replace("\n", "").strip() == ""


def test_read_git_status_summary_reports_branch_and_dirty_count(tmp_path):
    assert read_git_status_summary(tmp_path) == (None, 0)

    subprocess.run(["git", "init", "-b", "feat/demo"], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=tmp_path, check=True, capture_output=True)
    (tmp_path / "a.txt").write_text("hello\n", encoding="utf-8")
    subprocess.run(["git", "add", "a.txt"], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=tmp_path, check=True, capture_output=True)

    assert read_git_status_summary(tmp_path) == ("feat/demo", 0)

    (tmp_path / "b.txt").write_text("dirty\n", encoding="utf-8")
    assert read_git_status_summary(tmp_path) == ("feat/demo", 1)


# ── Config, Parser, ConsoleUI & /theme Command ────────────────────────────────


def test_cli_flag_config_and_theme_resolution(tmp_path, monkeypatch):
    monkeypatch.delenv("APSARA_THEME", raising=False)
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text('[ui]\ntheme_mode = "light"\nwelcome_topography = false\n', encoding="utf-8")
    config = load_cli_config(str(cfg_path), str(tmp_path))
    assert config.ui.theme_mode == "light"
    assert config.ui.welcome_topography is False

    args_default = build_parser().parse_args(["chat", "--workspace", str(tmp_path)])
    assert chat.resolve_theme_mode(args_default, config) == "light"

    args_override = build_parser().parse_args(["chat", "--workspace", str(tmp_path), "--theme", "dark"])
    assert chat.resolve_theme_mode(args_override, config) == "dark"


def test_console_ui_theme_switching_and_prompt_token_highlighting():
    changes: list[str] = []
    ui = ConsoleUI(use_color=True, theme=Theme.from_palette(KHMER_DUSK))
    ui._theme_changed = lambda: changes.append(ui.palette.mode)

    assert ui.palette == KHMER_DUSK
    ui.set_theme_mode("light")
    assert ui.palette == ANGKOR_SANDSTONE
    assert changes == ["light"]

    ui.toggle_theme_mode()
    assert ui.palette == KHMER_DUSK
    assert changes == ["light", "dark"]

    highlighted = highlight_prompt_tokens("Check @src/app.py and run /theme", KHMER_DUSK, use_color=True)
    assert fg_ansi(KHMER_DUSK.thinking) in highlighted
    assert fg_ansi(KHMER_DUSK.accent) in highlighted

    plain = highlight_prompt_tokens("Check @src/app.py and /theme", KHMER_DUSK, use_color=False)
    assert plain == "Check @src/app.py and /theme"


def test_handle_chat_command_theme_switches_and_validates(tmp_path):
    ui = ConsoleUI(use_color=True, theme=Theme.from_palette(KHMER_DUSK))
    lines: list[str] = []
    ui.print_line = lambda text="": lines.append(text)

    args = build_parser().parse_args(["chat", "--workspace", str(tmp_path), "--stateless"])
    config = load_cli_config(str(tmp_path / "missing.toml"), str(tmp_path))
    options = resolve_runtime_options(args, config.defaults)

    keep, _ = chat.handle_chat_command("/theme light", [], "bunny", options, config, ui)
    assert keep is True
    assert ui.palette.mode == "light"
    assert any("Angkor Sandstone" in line for line in lines)

    keep, _ = chat.handle_chat_command("/theme toggle", [], "bunny", options, config, ui)
    assert keep is True
    assert ui.palette.mode == "dark"

    lines.clear()
    keep, _ = chat.handle_chat_command("/theme bogus", [], "bunny", options, config, ui)
    assert keep is True
    assert any("Unknown theme" in line for line in lines)


# ── Slash + @file Autocomplete ────────────────────────────────────────────────


def test_slash_and_at_file_completer(tmp_path):
    (tmp_path / "src" / "apsara").mkdir(parents=True)
    (tmp_path / "src" / "apsara" / "theme_engine.py").write_text("", encoding="utf-8")
    (tmp_path / "README.md").write_text("", encoding="utf-8")
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "config").write_text("", encoding="utf-8")
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "node_modules" / "ignored.js").write_text("", encoding="utf-8")

    completer = SlashCompleter(workspace_root=tmp_path)

    # Slash command completion includes /theme with metadata description.
    slash_doc = Document("/th", cursor_position=3)
    slash_completions = list(completer.get_completions(slash_doc, None))
    theme_match = next((c for c in slash_completions if c.text == "/theme"), None)
    assert theme_match is not None
    assert "khmer dusk" in theme_match.display_meta_text.lower()
    assert "angkor sandstone" in theme_match.display_meta_text.lower()

    # @file fuzzy completion resolves workspace files and skips ignored dirs.
    at_doc = Document("explain @theme_eng", cursor_position=len("explain @theme_eng"))
    at_completions = list(completer.get_completions(at_doc, None))
    texts = [c.text for c in at_completions]
    assert "@src/apsara/theme_engine.py" in texts
    assert not any(".git" in t or "node_modules" in t for t in texts)


# ── Live Full-Screen TUI Desktop Interactions ─────────────────────────────────


class _BgCaptureOutput(DummyOutput):
    def __init__(self, columns: int, rows: int):
        self.columns, self.rows = columns, rows
        self.x = self.y = 0
        self.background = "terminal-profile"
        self.erase_down()

    def get_size(self):
        return Size(rows=self.rows, columns=self.columns)

    def set_attributes(self, attrs, color_depth):
        self.background = attrs.bgcolor or "terminal-profile"

    def reset_attributes(self):
        self.background = "terminal-profile"

    def erase_down(self):
        self.cells = [["terminal-profile"] * self.columns for _ in range(self.rows)]

    def write(self, text):
        for char in text:
            if char == "\r":
                self.x = 0
            elif char == "\n":
                self.y += 1
            else:
                width = get_cwidth(char)
                for offset in range(width):
                    if self.y < self.rows and self.x + offset < self.columns:
                        self.cells[self.y][self.x + offset] = self.background
                self.x += width

    def cursor_up(self, amount):
        self.y = max(0, self.y - amount)

    def cursor_forward(self, amount):
        self.x += amount

    def cursor_backward(self, amount):
        self.x = max(0, self.x - amount)


def test_tui_live_theme_switch_mode_cycle_starters_and_command_palette(monkeypatch, tmp_path):
    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.setenv("COLORTERM", "truecolor")
    monkeypatch.setenv("OPENCODE_API_KEY", "test-key")
    monkeypatch.setattr(tui.Path, "home", lambda: tmp_path)
    monkeypatch.setattr("apsara_cli.cli.chat._load_stored_keys", lambda: None)

    captured: dict = {}

    def make_app(**kwargs):
        captured["app"] = Application(**kwargs)
        return captured["app"]

    async def fake_execute(instruction, model, history, options, ui):
        ui.assistant(f"Echo: `{instruction}`")
        return [
            *history,
            {"role": "user", "content": instruction},
            {"role": "assistant", "content": f"Echo: `{instruction}`"},
        ], None

    monkeypatch.setattr(tui, "Application", make_app)
    monkeypatch.setattr(tui, "execute_instruction", fake_execute)

    args = build_parser().parse_args([
        "chat", "--workspace", str(tmp_path), "--model", "bunny", "--stateless", "--color",
    ])
    config = load_cli_config(str(tmp_path / "config.toml"), str(tmp_path))

    def rows() -> list[str]:
        screen = captured["app"].renderer._last_screen
        if not screen:
            return []
        return [
            "".join(c.char for _, c in sorted(row.items()))
            for _, row in sorted(screen.data_buffer.items())
        ]

    async def wait_for(predicate, label: str):
        for _ in range(150):
            if "app" in captured and predicate():
                return
            await asyncio.sleep(0.01)
        raise AssertionError(f"Timed out waiting for {label}; rows={rows()[:8]}")

    async def exercise():
        output = _BgCaptureOutput(136, 42)
        with create_pipe_input() as pipe, create_app_session(input=pipe, output=output):
            task = asyncio.create_task(tui.tui_loop(args, config))
            try:
                # 1. Starts in Khmer Dusk (dark) on Welcome screen.
                await wait_for(lambda: any("Khmer Dusk" in r for r in rows()), "welcome dark")
                assert output.cells[0][0] == "12151e"

                # 2. Shift+Tab cycles execution mode live (Build -> Read-only -> Dry-run -> Build).
                pipe.send_text("\x1b[Z")  # Shift+Tab (backtab)
                await wait_for(lambda: any("Read-only · Space Bunny Free" in r for r in rows()), "read-only mode")
                pipe.send_text("\x1b[Z")
                await wait_for(lambda: any("Dry-run · Space Bunny Free" in r for r in rows()), "dry-run mode")
                pipe.send_text("\x1b[Z")
                await wait_for(lambda: any("Build · Space Bunny Free" in r for r in rows()), "build mode")

                # 3. Live /theme light right on the Welcome screen repaints canvas to Angkor Sandstone!
                pipe.send_text("/theme light\r")
                await wait_for(lambda: any("Angkor Sandstone" in r for r in rows()), "welcome light")
                assert output.cells[0][0] == "f4f2ea"

                # 4. Alt+1 fills quick-starter prompt into the composer.
                pipe.send_text("\x1b1")
                await wait_for(
                    lambda: "Walk me through the architecture" in captured["app"].current_buffer.text,
                    "alt+1 starter",
                )

                # 5. Submit into active Chat workspace while in Light mode, then open Ctrl+K palette.
                pipe.send_text("\r")
                await wait_for(lambda: any("Echo:" in r for r in rows()), "assistant reply")
                assert output.cells[0][0] == "f4f2ea"

                # 6. Ctrl+K opens Command Palette, filtering and toggling theme back to Khmer Dusk!
                pipe.send_text("\x0b")  # Ctrl+K
                await wait_for(lambda: any("Command Palette" in r for r in rows()), "command palette open")
                pipe.send_text("khmer")
                await wait_for(lambda: any("Switch to Khmer Dusk" in r for r in rows()), "filtered theme entry")
                pipe.send_text("\r")
                await wait_for(lambda: output.cells[0][0] == "12151e", "switched back to dark via palette")
                assert not any("Command Palette" in r for r in rows())
            finally:
                pipe.send_text("\x04")
                assert await asyncio.wait_for(task, 3) == 0

    asyncio.run(exercise())


def test_quadrant_mascot_portrait_and_theme_aware_welcome_banner(monkeypatch):
    from apsara_cli.cli import banner
    from apsara_cli.shared.mascot import ApsaraMascot

    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.setattr("apsara_cli.shared.mascot.ascii_required", lambda: False)

    mascot = ApsaraMascot()
    mascot.animation = False
    full_lines = mascot.render(26, color=True, bg_hex=KHMER_DUSK.sidebar)
    portrait_lines = mascot.render(20, color=True, bg_hex=KHMER_DUSK.card, portrait=True)
    assert len(full_lines) == mascot.height(26)
    assert len(portrait_lines) == mascot.height(20, portrait=True)
    assert len(portrait_lines) < len(full_lines)
    assert any(g in "".join(full_lines) for g in "▘▝▖▌▞▛▗▚▐▜▙▟")
    assert any(g in "".join(portrait_lines) for g in "▘▝▖▌▞▛▗▚▐▜▙▟")

    ui_dark = ConsoleUI(use_color=True, theme=Theme.from_palette(KHMER_DUSK))
    ui_light = ConsoleUI(use_color=True, theme=Theme.from_palette(ANGKOR_SANDSTONE))
    dw, dark_scene = banner.welcome_art(ui_dark, 80, 34, angkor=True)
    lw, light_scene = banner.welcome_art(ui_light, 80, 34, angkor=True)
    assert dw == lw == 68
    assert len(dark_scene) == len(light_scene) == 12
    assert dark_scene != light_scene


@pytest.mark.parametrize("cols,rows_n", [(100, 30), (80, 24), (80, 20), (70, 16), (60, 14), (50, 12)])
def test_tui_never_shows_window_too_small_on_compact_terminals(monkeypatch, tmp_path, cols, rows_n):
    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.setenv("COLORTERM", "truecolor")
    monkeypatch.setattr(tui.Path, "home", lambda: tmp_path)
    monkeypatch.setattr("apsara_cli.cli.chat._load_stored_keys", lambda: None)

    captured: dict = {}

    def make_app(**kwargs):
        captured["app"] = Application(**kwargs)
        return captured["app"]

    monkeypatch.setattr(tui, "Application", make_app)
    args = build_parser().parse_args([
        "chat", "--workspace", str(tmp_path), "--model", "bunny", "--stateless", "--color",
    ])
    config = load_cli_config(str(tmp_path / "config.toml"), str(tmp_path))

    async def exercise():
        output = _BgCaptureOutput(cols, rows_n)
        with create_pipe_input() as pipe, create_app_session(input=pipe, output=output):
            task = asyncio.create_task(tui.tui_loop(args, config))
            try:
                for _ in range(100):
                    if "app" in captured and captured["app"].renderer._last_screen is not None:
                        await asyncio.sleep(0.03)
                        break
                    await asyncio.sleep(0.01)
                screen = captured["app"].renderer._last_screen
                assert screen is not None
                rendered = "\n".join(
                    "".join(c.char for _, c in sorted(row.items()))
                    for _, row in sorted(screen.data_buffer.items())
                )
                assert "too small" not in rendered.lower()
                assert "Apsara" in rendered
            finally:
                pipe.send_text("\x04")
                assert await asyncio.wait_for(task, 3) == 0

    asyncio.run(exercise())
