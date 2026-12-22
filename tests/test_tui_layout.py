import asyncio
import threading
from io import StringIO
import pytest

from prompt_toolkit.application import Application, create_app_session
from prompt_toolkit.data_structures import Point, Size
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output.vt100 import Vt100_Output
from prompt_toolkit.output import DummyOutput
from prompt_toolkit.utils import get_cwidth

from apsara_cli.cli import tui
from apsara_cli.cli.parser import build_parser
from apsara_cli.config.cli_config import load_cli_config


@pytest.mark.parametrize("lines,cursor_row", [(2, 79), (1, 40)])
def test_scroll_cursor_stays_inside_captured_text_snapshot(lines, cursor_row):
    # Output grows between fragment capture and the cursor callback, or the
    # sidebar shrinks while retaining an older mouse-scroll position.
    control = tui._ScrollTextControl(
        "\n".join(f"line {i}" for i in range(lines)),
        get_cursor_position=lambda: Point(x=0, y=cursor_row),
    )
    content = control.create_content(80, 24)
    from prompt_toolkit.layout import Window
    window = Window(content=control, wrap_lines=True)
    window._scroll(content, 80, 24)
    assert content.cursor_position.y == lines - 1
    assert content.get_line(content.cursor_position.y)


class _BackgroundOutput(DummyOutput):
    """Track painted cells against a non-black terminal profile background."""

    def __init__(self, columns, rows):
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


@pytest.mark.parametrize("columns,rows", [(133, 45), (80, 24)])
def test_welcome_paints_blank_regions_over_a_non_black_terminal(monkeypatch, tmp_path, columns, rows):
    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.setattr(tui.Path, "home", lambda: tmp_path)
    monkeypatch.setattr("apsara_cli.cli.chat._load_stored_keys", lambda: None)
    captured = {}

    def make_app(**kwargs):
        captured["app"] = Application(**kwargs)
        return captured["app"]

    monkeypatch.setattr(tui, "Application", make_app)
    args = build_parser().parse_args(["chat", "--workspace", str(tmp_path), "--stateless", "--color"])
    config = load_cli_config(str(tmp_path / "config.toml"), str(tmp_path))

    def check_welcome_layout(has_art):
        screen = captured["app"].renderer._last_screen
        viewport = ["".join(cell.char for _, cell in sorted(row.items()))
                    for _, row in sorted(screen.data_buffer.items())]
        title_row = next(y for y, row in enumerate(viewport) if "Apsara Agentic" in row)
        assert any("Describe a coding task" in row for row in viewport)
        pixels = [y for y, row in enumerate(viewport) if any(glyph in row for glyph in "▀▄█")]
        assert bool(pixels) == has_art
        # Panels are solid fills: no line characters that could show gaps.
        assert not any(char in row for row in viewport for char in "╭╮╰╯│─")
        if has_art:
            prompt_row = next(y for y, row in enumerate(viewport) if "Describe a coding task" in row)
            assert title_row < min(pixels) <= max(pixels) < prompt_row

    async def exercise():
        output = _BackgroundOutput(columns, rows)
        with create_pipe_input() as pipe, create_app_session(input=pipe, output=output):
            task = asyncio.create_task(tui.tui_loop(args, config))
            try:
                for _ in range(100):
                    if "app" in captured and captured["app"].renderer._last_screen is not None:
                        break
                    await asyncio.sleep(.01)
                assert all(bg != "terminal-profile" for row in output.cells for bg in row)
                check_welcome_layout(has_art=columns > 80)
                assert output.cells[0][0] == "12151e"
                assert output.cells[rows - 3][columns - 1] == "12151e"
                assert output.cells[rows - 1][columns - 1] == "12151e"
                output.columns, output.rows = ((80, 24) if columns > 80 else (133, 45))
                captured["app"].invalidate()
                for _ in range(100):
                    if len(output.cells) == output.rows and len(output.cells[0]) == output.columns:
                        break
                    await asyncio.sleep(.01)
                assert len(output.cells) == output.rows
                assert len(output.cells[0]) == output.columns
                check_welcome_layout(has_art=output.columns > 80)
                assert all(bg != "terminal-profile" for row in output.cells for bg in row)
            finally:
                pipe.send_text("\x04")
                assert await asyncio.wait_for(task, 2) == 0

    asyncio.run(exercise())


def test_composer_keeps_focus_across_submission_sidebar_toggle_and_resize(monkeypatch, tmp_path):
    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.setenv("OPENCODE_API_KEY", "layout-test")
    monkeypatch.setattr(tui.Path, "home", lambda: tmp_path)
    monkeypatch.setattr("apsara_cli.cli.chat._load_stored_keys", lambda: None)
    captured = {}

    def make_app(**kwargs):
        captured["app"] = Application(**kwargs)
        return captured["app"]

    async def execute(instruction, model, history, options, ui):
        ui.assistant("Layout test response\n\n" + "\n".join(f"- line {i}" for i in range(80)))
        return [*history, {"role": "user", "content": instruction},
                {"role": "assistant", "content": "Layout test response"}], None

    monkeypatch.setattr(tui, "Application", make_app)
    monkeypatch.setattr(tui, "execute_instruction", execute)
    args = build_parser().parse_args([
        "chat", "--workspace", str(tmp_path), "--model", "bunny", "--stateless",
    ])
    config = load_cli_config(str(tmp_path / "config.toml"), str(tmp_path))

    async def wait_for(predicate):
        for _ in range(100):
            if predicate():
                return
            await asyncio.sleep(.01)
        raise AssertionError("UI did not reach expected state")

    def rows():
        screen = captured["app"].renderer._last_screen
        return ["".join(c.char for _, c in sorted(row.items()))
                for _, row in sorted(screen.data_buffer.items())] if screen else []

    async def exercise():
        size = {"rows": 36, "columns": 144}
        output = Vt100_Output(StringIO(), lambda: Size(**size), enable_cpr=False)
        with create_pipe_input() as pipe, create_app_session(input=pipe, output=output):
            task = asyncio.create_task(tui.tui_loop(args, config))
            await wait_for(lambda: "app" in captured and any("OpenCode Zen" in r for r in rows()))
            pipe.send_text("Explain the code\r")
            await wait_for(lambda: any("line 79" in r for r in rows()))
            app = captured["app"]
            composer_row = next(r for r in rows() if "Build · Space Bunny Free" in r)
            assert composer_row.index("Space Bunny Free") < 100
            await wait_for(lambda: any("❯ Describe a coding task" in r for r in rows()))
            prompt_row = next(r for r in rows() if "❯ Describe a coding task" in r)
            assert prompt_row.rstrip().endswith("│") and prompt_row.rindex("│") < 103  # clear of the sidebar

            pipe.send_text("first " + "word " * 40 + "last")  # A long draft wraps and stays visible.
            await wait_for(lambda: any("❯ first" in r for r in rows()) and any("word last" in r for r in rows()))
            pipe.send_text("\x15")
            await wait_for(lambda: app.current_buffer.text == "")

            pipe.send_text("pending draft")
            await wait_for(lambda: app.current_buffer.text == "pending draft")
            pipe.send_text("\x1b[5~")  # PageUp browses output without moving input focus.
            await wait_for(lambda: not any("line 79" in r for r in rows()))
            assert app.current_buffer.text == "pending draft"
            pipe.send_text("\x1b[6~")
            await wait_for(lambda: any("line 79" in r for r in rows()))
            pipe.send_text("\x02")  # Ctrl+B toggles details while preserving the draft.
            await wait_for(lambda: not any("─ Context ─" in r for r in rows()))
            assert app.current_buffer.text == "pending draft"

            pipe.send_text("\x02")
            await wait_for(lambda: any("─ Context ─" in r for r in rows()))
            size["columns"] = 80
            app.invalidate()
            await wait_for(lambda: not any("─ Context ─" in r for r in rows()))
            assert app.current_buffer.text == "pending draft"
            assert any("OpenCode Zen" in r for r in rows())
            pipe.send_text("\x04")
            assert await asyncio.wait_for(task, 2) == 0

    asyncio.run(exercise())


@pytest.mark.parametrize("flag,colored", [("--color", True), ("--no-color", False)])
def test_tui_color_choice_controls_rendered_output_with_no_color_env(monkeypatch, tmp_path, flag, colored):
    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.setenv("COLORTERM", "truecolor")
    monkeypatch.setenv("NO_COLOR", "1")
    monkeypatch.setattr(tui.Path, "home", lambda: tmp_path)
    monkeypatch.setattr("apsara_cli.cli.chat._load_stored_keys", lambda: None)
    captured = {}

    def make_app(**kwargs):
        captured["app"] = Application(**kwargs)
        return captured["app"]

    monkeypatch.setattr(tui, "Application", make_app)
    args = build_parser().parse_args(["chat", "--workspace", str(tmp_path), "--stateless", flag])
    config = load_cli_config(str(tmp_path / "config.toml"), str(tmp_path))

    async def exercise():
        stream = StringIO()
        output = Vt100_Output(stream, lambda: Size(rows=36, columns=120), enable_cpr=False)
        with create_pipe_input() as pipe, create_app_session(input=pipe, output=output):
            task = asyncio.create_task(tui.tui_loop(args, config))
            for _ in range(100):
                if "app" in captured and captured["app"].renderer._last_screen is not None:
                    break
                await asyncio.sleep(.01)
            emitted = stream.getvalue()
            assert bool("38;2;" in emitted or "48;2;" in emitted) is colored
            pipe.send_text("\x04")
            assert await asyncio.wait_for(task, 2) == 0

    asyncio.run(exercise())


def test_mascot_tracks_live_turn_approval_resize_failure_and_interrupt(monkeypatch, tmp_path):
    from apsara_cli.shared.events import print_event

    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.setenv("OPENCODE_API_KEY", "mascot-test")
    monkeypatch.setattr(tui.Path, "home", lambda: tmp_path)
    monkeypatch.setattr("apsara_cli.cli.chat._load_stored_keys", lambda: None)
    captured = {}
    gates = [threading.Event() for _ in range(4)]

    def make_app(**kwargs):
        captured["app"] = Application(**kwargs)
        return captured["app"]

    async def gate(index):
        while not gates[index].is_set():
            await asyncio.sleep(.01)

    async def execute(instruction, model, history, options, ui):
        captured["ui"] = ui
        ui.begin_turn()
        if instruction == "fail":
            raise RuntimeError("demo failure")
        if instruction == "interrupt":
            captured["interrupt_started"] = True
            await asyncio.Event().wait()
        print_event({"type": "status", "message": "Apsara is thinking"}, ui)
        await gate(0)
        print_event({"type": "tool_call", "name": "read_file", "arguments": {"path": "demo.py"}}, ui)
        await gate(1)
        assert ui.confirm_action("write_to_file", {"path": "demo.py", "content": "demo"})
        print_event({"type": "run_state", "state": "verifying"}, ui)
        await gate(2)
        print_event({"type": "response_start"}, ui)
        print_event({"type": "text_chunk", "content": "A simulated response."}, ui)
        await gate(3)
        print_event({"type": "response_end"}, ui)
        print_event({"type": "run_state", "state": "completed_unverified"}, ui)
        print_event({"type": "final_answer", "content": "Please verify the changes."}, ui)
        ui.finish_turn()
        return [*history, {"role": "user", "content": instruction},
                {"role": "assistant", "content": "Please verify the changes."}], None

    monkeypatch.setattr(tui, "Application", make_app)
    monkeypatch.setattr(tui, "execute_instruction", execute)
    args = build_parser().parse_args([
        "chat", "--workspace", str(tmp_path), "--model", "bunny", "--stateless", "--color",
    ])
    config = load_cli_config(str(tmp_path / "config.toml"), str(tmp_path))

    def rows():
        screen = captured["app"].renderer._last_screen
        return ["".join(c.char for _, c in sorted(row.items()))
                for _, row in sorted(screen.data_buffer.items())] if screen else []

    async def visible(text):
        for _ in range(200):
            if "app" in captured and any(text in row for row in rows()):
                return
            await asyncio.sleep(.01)
        raise AssertionError(f"The mascot never displayed {text!r}: {rows()}")

    async def exercise():
        size = {"rows": 36, "columns": 144}
        output = Vt100_Output(StringIO(), lambda: Size(**size), enable_cpr=False)
        with create_pipe_input() as pipe, create_app_session(input=pipe, output=output):
            task = asyncio.create_task(tui.tui_loop(args, config))
            try:
                await visible("OpenCode Zen")
                assert not any("Mascot ·" in row for row in rows())
                pipe.send_text("demo\r")
                await visible("ctrl+c to stop")
                # One line in the chat: the four-square loader and the verb.
                assert len(tui._activity_lines(captured["ui"])) == 1
                activity_row = next(row for row in rows() if "ctrl+c to stop" in row)
                chat_part = activity_row
                assert chat_part.lstrip().startswith("▀▀ Thinking")
                app = captured["app"]
                size["columns"] = 80
                app.invalidate()
                for _ in range(200):
                    if not any(" Context  " in row for row in rows()):
                        break
                    await asyncio.sleep(.01)
                await visible("ctrl+c to stop")
                assert not any(" Context  " in row for row in rows())
                # Sidebar hidden: still the same single line.
                assert len(tui._activity_lines(captured["ui"])) == 1
                size["columns"] = 144
                app.invalidate()
                await visible(" Context  ")
                gates[0].set()
                await visible("read_file  demo.py")
                gates[1].set()
                await visible("Awaiting approval")
                pipe.send_text("y")
                await visible("Verifying")
                gates[2].set()
                await visible("Writing")
                assert captured["ui"].mascot.state == "speaking"
                assert len(tui._activity_lines(captured["ui"])) == 1
                gates[3].set()
                await visible("Please verify the changes.")
                assert captured["ui"].mascot.state == "unverified"
                await visible("enter send")  # Final text can paint before the worker returns.
                pipe.send_text("/mascot still\r")
                await visible("Mascot is visible · still")
                assert not captured["ui"].mascot.animation
                pipe.send_text("/mascot off\r")
                await visible("Mascot is hidden")
                assert not any("Mascot ·" in row for row in rows())
                pipe.send_text("/mascot on\r")
                for _ in range(200):
                    if captured["ui"].mascot.enabled:
                        break
                    await asyncio.sleep(.01)
                assert captured["ui"].mascot.enabled
                await visible("enter send")
                pipe.send_text("fail\r")
                await visible("Turn failed: demo failure")
                assert captured["ui"].mascot.state == "error"
                pipe.send_text("interrupt\r")
                await visible("ctrl+c to stop")
                for _ in range(200):
                    if captured.get("interrupt_started"):
                        break
                    await asyncio.sleep(.01)
                assert captured.get("interrupt_started")
                pipe.send_text("\x03")
                await visible("Stopped")
                assert captured["ui"].mascot.state == "cancelled"
                assert not tui._activity_lines(captured["ui"])
            finally:
                for event in gates:
                    event.set()
                pipe.send_text("\x1b")  # Release an approval if an earlier assertion failed.
                await asyncio.sleep(.6)
                pipe.send_text("\x03")
                await asyncio.sleep(.1)
                pipe.send_text("\x04")
                assert await asyncio.wait_for(task, 3) == 0

    asyncio.run(exercise())


def test_typing_slash_on_the_welcome_screen_opens_command_suggestions(monkeypatch, tmp_path):
    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.setattr(tui.Path, "home", lambda: tmp_path)
    monkeypatch.setattr("apsara_cli.cli.chat._load_stored_keys", lambda: None)
    captured = {}

    def make_app(**kwargs):
        captured["app"] = Application(**kwargs)
        return captured["app"]

    monkeypatch.setattr(tui, "Application", make_app)
    args = build_parser().parse_args(["chat", "--workspace", str(tmp_path), "--stateless", "--color"])
    config = load_cli_config(str(tmp_path / "config.toml"), str(tmp_path))

    def viewport():
        screen = captured["app"].renderer._last_screen
        if screen is None:
            return []
        return ["".join(cell.char for _, cell in sorted(row.items()))
                for _, row in sorted(screen.data_buffer.items())]

    async def until(predicate):
        for _ in range(300):
            if "app" in captured and predicate(viewport()):
                return
            await asyncio.sleep(.01)
        raise AssertionError(viewport())

    async def exercise():
        output = _BackgroundOutput(130, 40)
        with create_pipe_input() as pipe, create_app_session(input=pipe, output=output):
            task = asyncio.create_task(tui.tui_loop(args, config))
            try:
                await until(lambda rows: any("Describe a coding task" in row for row in rows))
                assert any("3  Write tests" in row for row in viewport())
                pipe.send_text("3\r")  # a starter number fills in its prompt, unsent
                await until(lambda rows: any("Suggest and add unit tests" in row for row in rows))
                assert any("3  Write tests" in row for row in viewport())
                pipe.send_text("\x15")
                await until(lambda rows: any("Describe a coding task" in row for row in rows))
                pipe.send_text("/")
                await until(lambda rows: any("/help" in row and "slash commands" in row for row in rows))
                pipe.send_text("the")
                await until(lambda rows: any("/theme" in row and "Switch" in row for row in rows))
                pipe.send_text("\x1b[B")  # highlight the first match
                await asyncio.sleep(.1)
                pipe.send_text("\r")  # Enter fills it in rather than sending "/the"
                await until(lambda rows: not any("Switch" in row for row in rows))
                buffer = captured["app"].current_buffer
                assert buffer.text == "/theme"
            finally:
                pipe.send_text("\x15\x04")
                assert await asyncio.wait_for(task, 2) == 0

    asyncio.run(exercise())


def test_model_picker_pins_search_and_lists_usable_models_first(monkeypatch, tmp_path):
    from apsara_cli.engine.models import MODELS

    monkeypatch.setenv("TERM", "xterm-256color")
    for entry in MODELS:
        if entry.env_var:
            monkeypatch.delenv(entry.env_var, raising=False)
    monkeypatch.setenv("OPENCODE_API_KEY", "picker-test")
    monkeypatch.setattr(tui.Path, "home", lambda: tmp_path)
    monkeypatch.setattr("apsara_cli.cli.chat._load_stored_keys", lambda: None)
    llama = next(entry for entry in MODELS if entry.model_id == "ollama/llama3.2")
    monkeypatch.setattr(tui, "discover_ollama_models", lambda: [llama])
    captured = {}

    def make_app(**kwargs):
        captured["app"] = Application(**kwargs)
        return captured["app"]

    monkeypatch.setattr(tui, "Application", make_app)
    args = build_parser().parse_args([
        "chat", "--workspace", str(tmp_path), "--model", "bunny", "--stateless", "--color",
    ])
    config = load_cli_config(str(tmp_path / "config.toml"), str(tmp_path))

    def rows():
        screen = captured["app"].renderer._last_screen if "app" in captured else None
        if screen is None:
            return []
        return ["".join(cell.char for _, cell in sorted(row.items()))
                for _, row in sorted(screen.data_buffer.items())]

    async def until(predicate):
        for _ in range(300):
            if predicate(rows()):
                return
            await asyncio.sleep(.01)
        raise AssertionError("\n".join(rows()))

    def shows(text):
        return lambda current: any(text in row for row in current)

    async def exercise():
        output = _BackgroundOutput(110, 34)
        with create_pipe_input() as pipe, create_app_session(input=pipe, output=output):
            task = asyncio.create_task(tui.tui_loop(args, config))
            try:
                await until(shows("Describe a coding task"))
                pipe.send_text("/models\r")
                await until(shows("You are using this model"))
                where = {name: next(y for y, row in enumerate(rows()) if name in row)
                         for name in ("Ready to use", "Space Bunny Free", "Llama 3.2", "needs an API key")}
                assert list(where.values()) == sorted(where.values())  # an installed local model is ready
                assert not any("Big Pickle" in row for row in rows()[:where["needs an API key"]])  # retired
                # Columns line up whatever the names' lengths.
                prices = [row.index("$") for row in rows() if "add key" in row and "$" in row]
                assert len(prices) > 3 and len(set(prices)) == 1

                pipe.send_text("\x1b[A")  # Up wraps to the last row; the search stays visible.
                await until(shows("No longer available"))
                assert any("Search by name or provider" in row for row in rows())

                pipe.send_text("opus 5")
                await until(lambda current: any("opus 5" in row and "found" in row for row in current))
                await until(shows("Enter asks for ANTHROPIC_API_KEY"))
                pipe.send_text("zzz")
                await until(shows("No models match."))
                pipe.send_text("\r")  # Enter on an empty list does nothing.
                await asyncio.sleep(.05)
                assert shows("No models match.")(rows())
                pipe.send_text("\x7f" * 9 + "qwen4")
                await until(shows("ollama pull"))
                pipe.send_text("\x03")
                await until(shows("Khmer Dusk"))  # cancelling returns to the welcome screen
            finally:
                pipe.send_text("\x15\x04")
                assert await asyncio.wait_for(task, 2) == 0

    asyncio.run(exercise())


def test_queue_drafts_and_command_panels(monkeypatch, tmp_path):
    """Typing is never lost: tasks queue behind a turn and Ctrl+C clears before quitting."""
    import threading

    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.setenv("OPENCODE_API_KEY", "queue-test")
    monkeypatch.setattr(tui.Path, "home", lambda: tmp_path)
    monkeypatch.setattr("apsara_cli.cli.chat._load_stored_keys", lambda: None)
    captured, ran, gate, outcome = {}, [], threading.Event(), {"next": ""}

    def make_app(**kwargs):
        captured["app"] = Application(**kwargs)
        return captured["app"]

    async def execute(instruction, model, history, options, ui):
        ran.append(instruction)
        while not gate.is_set():
            await asyncio.sleep(.01)
        ui.assistant(f"Finished {instruction}")
        ui.set_turn_outcome(outcome["next"])
        return [*history, {"role": "user", "content": instruction}], None

    monkeypatch.setattr(tui, "Application", make_app)
    monkeypatch.setattr(tui, "execute_instruction", execute)
    args = build_parser().parse_args([
        "chat", "--workspace", str(tmp_path), "--model", "bunny", "--stateless", "--color",
    ])
    config = load_cli_config(str(tmp_path / "config.toml"), str(tmp_path))

    def rows():
        screen = captured["app"].renderer._last_screen if "app" in captured else None
        if screen is None:
            return []
        return ["".join(cell.char for _, cell in sorted(row.items()))
                for _, row in sorted(screen.data_buffer.items())]

    async def until(predicate):
        for _ in range(400):
            if predicate():
                return
            await asyncio.sleep(.01)
        raise AssertionError((ran, "\n".join(rows())))

    def shown(text):
        return any(text in row for row in rows())

    async def exercise():
        output = _BackgroundOutput(110, 30)
        with create_pipe_input() as pipe, create_app_session(input=pipe, output=output):
            task = asyncio.create_task(tui.tui_loop(args, config))
            try:
                await until(lambda: shown("Describe a coding task"))
                draft = lambda: captured["app"].current_buffer.text  # noqa: E731

                # A long command opens at its title and says there is more below.
                pipe.send_text("/help\r")
                await until(lambda: shown("/help") and shown("CONVERSATION") and shown("more lines"))

                # /clear also clears what is on screen.
                pipe.send_text("/clear\r")
                await until(lambda: shown("Session cleared") and not shown("CONVERSATION"))

                # A task typed during a turn waits, then runs by itself.
                pipe.send_text("first\r")
                await until(lambda: ran == ["first"])
                pipe.send_text("second\r")
                await until(lambda: shown("Up next  second"))
                gate.set()
                await until(lambda: ran == ["first", "second"] and shown("Finished second"))
                assert not shown("Up next")

                # If the turn fails, the queued task comes back to be reviewed.
                gate.clear()
                outcome["next"] = "error"
                pipe.send_text("third\r")
                await until(lambda: ran[-1] == "third")
                pipe.send_text("fourth\r")
                await until(lambda: shown("Up next  fourth"))
                gate.set()
                await until(lambda: draft() == "fourth")
                assert ran == ["first", "second", "third"]

                # Ctrl+C clears a draft, then asks once more before quitting.
                pipe.send_text("\x03")
                await until(lambda: draft() == "")
                pipe.send_text("\x03")
                await until(lambda: shown("ctrl+c again to quit"))
                assert not task.done()
                pipe.send_text("\x03")
                assert await asyncio.wait_for(task, 2) == 0
            finally:
                gate.set()
                if not task.done():
                    pipe.send_text("\x04")
                    await asyncio.wait_for(task, 2)

    asyncio.run(exercise())
