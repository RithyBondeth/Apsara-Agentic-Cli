"""The mascot must reflect real outcomes and remain safe for terminal layout."""

import hashlib
import re
from importlib.resources import files
from types import SimpleNamespace

import pytest
from prompt_toolkit.utils import get_cwidth

from apsara_cli.config.cli_config import load_cli_config
from apsara_cli.shared.mascot import ApsaraMascot, artwork


def test_bundled_sprite_matches_the_approved_artwork():
    asset = artwork()
    data = files("apsara_cli.shared").joinpath("assets/apsara.png").read_bytes()
    assert hashlib.sha256(data).hexdigest() == asset["source_sha256"]
    states = {"thinking", "working", "verifying", "waiting", "success", "error"}
    assert set(asset["states"]) == states
    for frame in [asset["pixels"], *asset["states"].values()]:
        assert len(frame) == asset["height"]
        assert all(len(row) == asset["width"] for row in frame)
        assert set("".join(frame)) <= set(asset["palette"]) | {" "}

    mascot = ApsaraMascot()
    mascot.animation = False
    frames = set()
    for state in sorted(states | {"idle"}):
        mascot.begin_turn()
        mascot.set_state(state)
        frames.add(mascot.render(18))
    assert len(frames) == 7


def test_welcome_uses_the_sprite_only_when_it_fits(monkeypatch):
    from apsara_cli.cli import banner
    from apsara_cli.shared.ui import ConsoleUI

    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.setattr("apsara_cli.shared.mascot.ascii_required", lambda: False)
    ui = ConsoleUI(use_color=True)
    full = banner.welcome_logo_lines(ui, 104, 40)
    compact = banner.welcome_logo_lines(ui, 80, 30)
    # Standalone art is the 20x14-cell head-and-crown portrait plus the wordmark.
    assert len(full) == 15
    assert len(compact) == 15
    assert full[-1] == compact[-1] == ui.style("APSARA AGENTIC", "1")
    assert any("48;2;" in line for line in full[:-1])
    assert any(glyph in "".join(full[:-1]) for glyph in "▘▝▖▌▞▛▗▚▐▜▙▟")
    # Each size appears as soon as its columns and rows (scene + 14) are free.
    for width, rows, expected in [
        (104, 28, (104, 14)), (104, 27, (68, 12)), (84, 28, (84, 14)), (84, 27, (68, 12)),
        (68, 26, (68, 12)), (68, 25, (56, 11)), (56, 25, (56, 11)),
    ]:
        scene_width, scene = banner.welcome_art(ui, width, rows, angkor=True)
        assert (scene_width, len(scene)) == expected
        assert len(set(re.findall(r"38;2;[0-9;]+", "".join(scene)))) > 100
        assert all(len(re.sub(r"\x1b\[[0-9;]*m", "", line)) == scene_width for line in scene)
    assert banner.welcome_art(ui, 56, 24, angkor=True) == (0, ())
    assert banner.welcome_art(ui, 48, 30, angkor=True)[0] == 20
    assert banner.welcome_art(ui, 80, 24, angkor=True) == (0, ())
    assert banner.welcome_logo_lines(ui, 80, 24) == full[-1:]
    assert banner.welcome_logo_lines(ui, 12, 40) == [ui.style("APSARA", "1")]

    ui.mascot.enabled = False
    assert banner.welcome_logo_lines(ui, 104, 40) == full[-1:]
    assert banner.welcome_logo_lines(ConsoleUI(use_color=False), 104, 40) == ["APSARA AGENTIC"]


def test_activity_follows_tools_streaming_retries_and_verification():
    mascot = ApsaraMascot()
    mascot.begin_turn()
    assert mascot.state == "thinking"
    for event, state in [
        ({"type": "tool_call", "name": "read_file"}, "working"),
        ({"type": "tool_result"}, "thinking"),
        ({"type": "response_start"}, "speaking"),
        ({"type": "text_chunk", "content": "hello"}, "speaking"),
        ({"type": "response_end"}, "thinking"),
        ({"type": "retry_notice"}, "retrying"),
        ({"type": "assistant_dispatch"}, "thinking"),
        ({"type": "tool_call", "name": "verify_project"}, "verifying"),
        ({"type": "run_state", "state": "verifying"}, "verifying"),
    ]:
        mascot.observe(event)
        assert mascot.state == state
    mascot.set_state("waiting")
    assert mascot.label() == "Awaiting approval"


@pytest.mark.parametrize("outcome,expected", [
    ("completed_verified", "success"), ("completed_unverified", "unverified"),
    ("failed", "error"), ("blocked", "blocked"), ("cancelled", "cancelled"),
])
def test_final_outcome_survives_final_answer_and_next_turn_resets(outcome, expected):
    mascot = ApsaraMascot()
    mascot.begin_turn()
    mascot.observe({"type": "run_state", "state": outcome})
    mascot.observe({"type": "final_answer", "content": "Done"})
    mascot.observe({"type": "response_end"})
    mascot.finish_turn()
    assert mascot.state == expected
    mascot.begin_turn()
    assert mascot.state == "thinking"
    mascot.observe({"type": "tool_call", "name": "read_file"})
    assert mascot.state == "working"


def test_finish_and_interrupt_without_terminal_event():
    mascot = ApsaraMascot()
    mascot.begin_turn()
    mascot.finish_turn("error", "running")
    assert mascot.state == "error"
    mascot.begin_turn()
    mascot.set_state("cancelled")
    mascot.finish_turn("", "running")
    assert mascot.state == "cancelled"
    mascot.begin_turn()
    mascot.finish_turn("", "completed_unverified")
    assert mascot.label() == "Needs verification"


@pytest.mark.parametrize("width", [6, 16, 24, 32, 40, 64, 96])
@pytest.mark.parametrize("color,ascii_only", [(True, False), (False, False), (False, True)])
def test_frames_fit_the_terminal_and_keep_constant_dimensions(width, color, ascii_only):
    clock = [0.0]
    mascot = ApsaraMascot(clock=lambda: clock[0])
    for state in ("idle", "thinking", "working", "verifying", "waiting", "success", "error"):
        mascot.begin_turn()
        mascot.set_state(state)
        for elapsed in (0, .25, .5, .75, 3.75):
            clock[0] = elapsed
            lines = mascot.render(width, color=color, ascii_only=ascii_only)
            assert len(lines) == mascot.height(width)
            for line in lines:
                plain = re.sub(r"\x1b\[[0-9;]*m", "", line)
                assert get_cwidth(plain) == width
                if not color:
                    assert "\x1b" not in line
                if ascii_only:
                    assert plain.isascii()


def test_motion_can_stop_and_success_celebration_settles():
    clock = [0.0]
    mascot = ApsaraMascot(clock=lambda: clock[0])
    mascot.begin_turn()
    frame = mascot.render(40)
    clock[0] = .25
    assert mascot.render(40) != frame
    mascot.animation = False
    assert mascot.render(40) == frame
    clock[0] = 1
    assert mascot.render(40) == frame
    mascot.animation = True
    mascot.set_state("success")
    resting = mascot.render(40)
    clock[0] += .25
    assert mascot.render(40) != resting
    clock[0] += 4
    assert mascot.render(40) == resting


def test_activity_uses_one_row_and_clears_after_the_spinner(monkeypatch, capsys):
    from apsara_cli.shared.ui import ConsoleUI
    ui = ConsoleUI(use_color=False)
    ui.begin_turn()
    lines = ui.compose_activity_lines()
    assert len(lines) == 1
    assert lines[0].strip().endswith("Apsara is thinking")
    ui.set_mascot_state("waiting")
    assert "Awaiting approval" in ui.compose_activity_lines()[0]
    ui.mascot.enabled = False
    assert len(ui.compose_activity_lines()) == 1
    ui.mascot.enabled = True
    ui.spinner_stop_event.clear()
    monkeypatch.setattr(ui.spinner_stop_event, "wait", lambda timeout: True)
    ui._spinner_worker()
    assert ui._spinner_rows == 1
    ui.spinner_thread = SimpleNamespace(join=lambda timeout: None)
    ui.stop_spinner()
    emitted = capsys.readouterr().out
    assert "\x1b[1A" not in emitted
    assert "\x1b[2K" in emitted
    assert ui._spinner_rows == 0


def test_mascot_preferences_and_noninteractive_environment(tmp_path, monkeypatch):
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.setenv("TERM", "xterm-256color")
    path = tmp_path / "config.toml"
    path.write_text("[ui]\nmascot = false\nmascot_animation = false\n")
    config = load_cli_config(str(path), str(tmp_path))
    mascot = ApsaraMascot()
    mascot.configure(config.ui)
    assert not mascot.enabled and not mascot.animation
    mascot.configure(SimpleNamespace())
    assert mascot.enabled and mascot.animation
    monkeypatch.setenv("CI", "1")
    mascot.configure(SimpleNamespace(mascot_animation=True))
    assert not mascot.animation
    monkeypatch.delenv("CI")
    monkeypatch.setenv("TERM", "dumb")
    mascot.configure(SimpleNamespace())
    assert not mascot.animation
