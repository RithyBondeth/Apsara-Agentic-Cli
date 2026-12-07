from rich.text import Text

from apsara_cli.shared import activity
from apsara_cli.shared.theme import KHMER_DUSK


def _mark(state: str, t: float, **kwargs) -> str:
    return activity.square_mark(
        state, t, color_hex=KHMER_DUSK.thinking, surface_hex=KHMER_DUSK.canvas, **kwargs
    )


def test_square_mark_is_two_cells_of_half_blocks():
    mark = _mark("thinking", 0.0)
    assert Text.from_ansi(mark).plain == "▀▀"
    assert activity.mark_width() == 2


def test_the_lit_square_walks_around_and_comes_back():
    frames = [_mark("thinking", k / 6) for k in range(4)]
    assert len(set(frames)) == 4
    assert _mark("thinking", 4 / 6) == frames[0]
    assert [activity.step("thinking", k / 6) for k in range(5)] == [0, 1, 2, 3, 0]


def test_still_mark_does_not_move():
    assert {_mark("working", t / 10, animate=False) for t in range(20)} == {_mark("working", 0.0, animate=False)}


def test_plain_and_ascii_fallbacks():
    assert [_mark("thinking", k / 6, use_color=False) for k in range(4)] == ["▘ ", "▝ ", "▗ ", "▖ "]
    assert _mark("thinking", 0.0, ascii_only=True) == "| "


def test_verbs_follow_the_running_tool_and_rotate():
    assert activity.verb_for("thinking", elapsed=0) == "Thinking"
    assert activity.verb_for("thinking", elapsed=5) == "Pondering"
    assert activity.verb_for("working", "read_file") == "Reading"
    assert activity.verb_for("working", "edit_file") == "Carving"
    assert activity.verb_for("working", "run_bash_command") == "Running"
    assert activity.verb_for("working", "mcp_tool_call") == "Cooking"
    assert activity.verb_for("speaking") == "Writing"
