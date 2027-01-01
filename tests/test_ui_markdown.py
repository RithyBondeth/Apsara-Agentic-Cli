from types import SimpleNamespace

import pytest
from prompt_toolkit.formatted_text import fragment_list_to_text, to_formatted_text
from rich.text import Text

from apsara_cli.cli.tui import (
    TuiConsoleUI,
    _approval_footer,
    _approval_text,
    _restore_history,
    _status_right,
    _welcome_panel_width,
    _model_needs_key,
)
from apsara_cli.shared.ui import ConsoleUI, PANEL_BACKGROUND_ANSI, describe_action


@pytest.fixture(autouse=True)
def _unicode_terminal(monkeypatch):
    monkeypatch.setenv("TERM", "xterm-256color")


class _FakeApplication:
    class _Output:
        class _Size:
            def __init__(self, columns):
                self.columns = columns

        def __init__(self, columns=80):
            self.columns = columns

        def get_size(self):
            return self._Size(self.columns)

    def __init__(self, columns=80):
        self.output = self._Output(columns)

    def invalidate(self):
        pass


def test_assistant_renders_markdown_in_the_filled_apsara_card(capsys):
    ui = ConsoleUI(use_color=False, typing_delay=0)

    ui.assistant(
        "# Result\n\n- first item\n- second item\n\n"
        "```python\nprint('ready')\n```"
    )

    output = capsys.readouterr().out
    assert "apsara" in output
    assert "▌" in output
    assert "╭" not in output and "╰" not in output
    assert "Result" in output
    assert "• first item" in output
    assert "print('ready')" in output
    assert "```" not in output


def test_streamed_answer_is_buffered_then_rendered_as_markdown(capsys):
    ui = ConsoleUI(use_color=False, typing_delay=0)

    ui.stream_text_start()
    ui.stream_text_chunk("## Summary\n\n")
    assert capsys.readouterr().out == ""

    ui.stream_text_chunk("**Ready.**")
    ui.stream_text_end()

    output = capsys.readouterr().out
    assert "apsara" in output
    assert "▌" in output
    assert "Summary" in output
    assert "Ready." in output
    assert "**" not in output


def test_tui_answer_sits_on_the_canvas_under_a_turn_header():
    ui = TuiConsoleUI(use_color=False, typing_delay=0)
    ui.app = _FakeApplication()
    ui.sidebar_visible = False
    ui.begin_turn()

    ui.stream_text_start()
    ui.stream_text_chunk("### TUI Ready\n\n- shared renderer")
    ui.stream_text_end()

    lines = ui.rendered_lines()
    output = "\n".join(lines)
    assert "◆  Apsara" in output
    assert "▌" not in output
    assert "TUI Ready" in output
    assert "• shared renderer" in output
    assert ui.content_width() == 80
    assert max(len(line) for line in lines) <= 77

    ui.app.output.columns = 120
    resized_lines = ui.rendered_lines()
    assert ui.content_width() == 120
    assert max(len(line) for line in resized_lines) <= 117


def test_responsive_answer_is_cached_until_width_changes(monkeypatch):
    ui = TuiConsoleUI(use_color=False, typing_delay=0)
    ui.app = _FakeApplication(columns=80)
    ui.sidebar_visible = False
    calls = []
    original = ui.markdown_lines

    def counted(text, width):
        calls.append(width)
        return original(text, width)

    monkeypatch.setattr(ui, "markdown_lines", counted)
    ui.render_markdown_panel("### Cached")

    ui.rendered_lines()
    ui.rendered_lines()
    assert calls == [72]

    ui.app.output.columns = 120
    ui.rendered_lines()
    assert calls == [72, 112]


def test_tui_user_turn_sits_in_a_rounded_box():
    ui = TuiConsoleUI(use_color=False, typing_delay=0)
    ui.app = _FakeApplication()

    ui.append_user_message("Explain this code")

    output = "\n".join(ui.rendered_lines())
    assert "╭─" in output and "─╯" in output and "▌" not in output
    assert "│ ❯ Explain this code" in output
    assert "you" not in output
    assert ui.content_width() == 80
    assert max(len(line) for line in ui.rendered_lines()) <= 77


def test_tool_calls_group_live_and_turn_text_before_them_becomes_narration():
    ui = TuiConsoleUI(use_color=False, typing_delay=0)
    ui.app = _FakeApplication(columns=100)
    ui.sidebar_visible = False
    ui.begin_turn()

    ui.assistant("I'll read `calc.py` first.")
    ui.on_agent_event({"type": "tool_call", "name": "read_file", "arguments": {"path": "calc.py"}})
    ui.on_agent_event({"type": "tool_call", "name": "verify_project", "arguments": {"phase": "baseline"}})
    running = "\n".join(ui.rendered_lines())
    assert "Running verify_project" in running
    assert "    I'll read calc.py first." in running

    ui.tool_result_activity("read_file", True, "2 lines read")
    ui.tool_result_activity("verify_project", False, "Error: no checks")
    ui.assistant("Done.")
    ui.last_run_state = "completed_verified"
    ui.verification_reason = "pytest passed"
    ui.finish_turn(model_label="Big Pickle")

    output = "\n".join(ui.rendered_lines())
    assert output.count("◆  Apsara") == 1
    assert "Used 2 tools · 1 failed" in output
    assert "✓ read_file" in output and "calc.py" in output and "2 lines read" in output
    assert "■ verify_project" in output and "Error: no checks" in output
    assert "✓ Verified" in output and "2 tools · Big Pickle" in output
    assert "pytest passed" in output
    assert "Done." in output


def test_turn_footer_reports_failure_and_decline():
    for outcome, label in (("error", "■ Turn failed"), ("blocked", "■ Action declined")):
        ui = TuiConsoleUI(use_color=False, typing_delay=0)
        ui.app = _FakeApplication()
        ui.sidebar_visible = False
        ui.begin_turn()
        ui.set_turn_outcome(outcome)
        ui.finish_turn()
        assert label in "\n".join(ui.rendered_lines())


def test_tui_cards_fit_a_narrow_terminal():
    ui = TuiConsoleUI(use_color=False, typing_delay=0)
    ui.app = _FakeApplication(columns=30)
    ui.sidebar_visible = False
    ui.append_user_message("Explain this fairly long request without overflowing")
    ui.render_markdown_panel("## Result\n\nA fairly long response that must wrap.")

    lines = ui.rendered_lines()

    assert ui.content_width() == 30
    assert max(len(line) for line in lines) <= 27


def test_tui_hides_sidebar_when_it_would_starve_conversation():
    ui = TuiConsoleUI(use_color=False, typing_delay=0)
    ui.app = _FakeApplication(columns=60)
    ui.sidebar_visible = True

    assert ui.sidebar_is_rendered() is False
    assert ui.content_width() == 60

    ui.app.output.columns = 80
    assert ui.sidebar_is_rendered() is False
    assert ui.content_width() == 80

    ui.app.output.columns = 100
    assert ui.sidebar_is_rendered() is True
    assert ui.content_width() == 59


def test_tui_sidebar_is_enabled_by_default_on_wide_terminals():
    ui = TuiConsoleUI(use_color=False, typing_delay=0)
    ui.app = _FakeApplication(columns=100)

    assert ui.sidebar_visible is True
    assert ui.sidebar_is_rendered() is True
    assert ui.content_width() == 59


def test_tui_detects_when_default_model_needs_inline_key(monkeypatch):
    monkeypatch.delenv("OPENCODE_API_KEY", raising=False)

    assert _model_needs_key("opencode/big-pickle") is True

    monkeypatch.setenv("OPENCODE_API_KEY", "test-key")
    assert _model_needs_key("opencode/big-pickle") is False
    assert _model_needs_key("ollama/llama3.2") is False


def test_welcome_panel_never_exceeds_terminal_width():
    assert _welcome_panel_width(120) == 104
    assert _welcome_panel_width(300) == 104  # the widest scene
    assert _welcome_panel_width(80) == 64
    assert 1 <= _welcome_panel_width(30) < 30
    assert _welcome_panel_width(1) == 1


def test_colored_answer_card_keeps_the_requested_width_on_dumb_terminals(monkeypatch):
    monkeypatch.setenv("TERM", "dumb")
    ui = ConsoleUI(use_color=True, typing_delay=0)

    lines = ui._markdown_card_lines("hello", width=36)

    assert max(Text.from_ansi(line).cell_len for line in lines) == 36
    assert all(PANEL_BACKGROUND_ANSI in line for line in lines)


def test_answer_card_timestamp_is_compact_and_faint():
    ui = ConsoleUI(use_color=True, typing_delay=0)

    lines = ui._markdown_card_lines("hello", width=36, timestamp="1:19")
    footer = next(line for line in lines if "apsara" in line)

    assert "apsara  1:19" in Text.from_ansi(footer).plain
    assert "\033[2;" in footer


def test_big_pickle_usage_is_zero_cost_not_an_estimate(capsys, monkeypatch):
    monkeypatch.setattr("apsara_cli.engine.pricing._promotion_is_current", lambda _verified: True)
    ui = ConsoleUI(use_color=False, typing_delay=0)
    ui.usage({
        "prompt_tokens": 800,
        "completion_tokens": 200,
        "total_tokens": 1000,
        "apsara_model": "opencode/big-pickle",
    })

    assert ui.calculate_session_cost() == 0.0
    assert ui.session_cost_label() == "$0.0000 promo"
    assert capsys.readouterr().out == ""


def test_unknown_model_usage_is_provider_billed_not_guessed(capsys):
    ui = ConsoleUI(use_color=False, typing_delay=0)
    ui.usage({
        "prompt_tokens": 800,
        "completion_tokens": 200,
        "total_tokens": 1000,
        "apsara_model": "custom/paid-model",
    })

    assert ui.calculate_session_cost() is None
    assert ui.session_cost_label() == "provider billed"
    assert capsys.readouterr().out == ""


def test_aggregated_usage_costs_each_model_without_double_counting(capsys, monkeypatch):
    monkeypatch.setattr("apsara_cli.engine.pricing._promotion_is_current", lambda _verified: True)
    ui = ConsoleUI(use_color=False, typing_delay=0)
    ui.usage({
        "prompt_tokens": 150,
        "completion_tokens": 50,
        "total_tokens": 200,
        "model_usage": {
            "opencode/big-pickle": {
                "prompt_tokens": 100,
                "completion_tokens": 50,
                "total_tokens": 150,
            },
            "ollama/llama3.2": {
                "prompt_tokens": 50,
                "completion_tokens": 0,
                "total_tokens": 50,
            },
        },
    })

    assert ui._session_total_tokens == 200
    assert ui.calculate_session_cost() == 0.0
    capsys.readouterr()


def test_detailed_usage_and_rate_limits_are_recorded_silently_and_restorable(capsys):
    ui = ConsoleUI(use_color=False, typing_delay=0)
    ui.usage({
        "prompt_tokens": 100,
        "completion_tokens": 30,
        "total_tokens": 130,
        "prompt_tokens_details": {"cached_tokens": 40},
        "completion_tokens_details": {"reasoning_tokens": 10},
        "rate_limits": {"remaining_requests": "9", "reset": "3s"},
        "apsara_model": "opencode/big-pickle",
    })
    assert capsys.readouterr().out == ""
    assert ui._session_prompt_tokens == 100
    assert ui._session_completion_tokens == 30
    assert ui.rate_limit_label() == "9 requests left · reset 3s"

    restored = ConsoleUI(use_color=False, typing_delay=0)
    restored.restore_usage(ui.usage_snapshot())
    assert restored._session_total_tokens == 130
    assert restored._session_cached_tokens == 40
    assert restored._session_reasoning_tokens == 10
    assert restored.rate_limit_label() == "9 requests left · reset 3s"


def test_unreported_usage_stays_separate_from_provider_totals(capsys):
    ui = ConsoleUI(use_color=False, typing_delay=0)
    ui.usage({
        "estimated_input_tokens": 900,
        "unreported_calls": 1,
        "apsara_model": "opencode/big-pickle",
    })

    assert ui._session_total_tokens == 0
    assert ui._session_estimated_tokens == 900
    assert ui.usage_snapshot()["unreported_calls"] == 1
    assert capsys.readouterr().out == ""


def test_successful_turn_metadata_is_recorded_without_a_footer(capsys):
    ui = ConsoleUI(use_color=False, typing_delay=0)
    ui.begin_turn()
    ui.hide_event("tool", "read_file")

    ui.finish_turn(model_label="Big Pickle", mode="Build")

    assert capsys.readouterr().out == ""
    assert [event.title for event in ui.latest_hidden_events] == ["read_file"]


def test_non_successful_turn_still_surfaces_its_status(capsys):
    ui = ConsoleUI(use_color=False, typing_delay=0)
    ui.begin_turn()
    ui.set_turn_outcome("blocked")

    ui.finish_turn(model_label="Big Pickle", mode="Build")

    output = capsys.readouterr().out
    assert "Build" in output
    assert "blocked" in output


def test_session_save_is_silent_during_normal_turns(tmp_path, capsys):
    ui = ConsoleUI(use_color=False, typing_delay=0)

    ui.session_saved(tmp_path / ".apsara-cli" / "sessions" / "default.json")

    assert capsys.readouterr().out == ""


def test_inline_approval_card_renders_diff_and_shortcuts():
    ui = TuiConsoleUI(use_color=False, typing_delay=0)
    ui.sidebar_visible = False
    approval = {
        "action": "edit file",
        "title": "Edit src/app.py",
        "preview": "-old\n+new",
        "full": "@@ -1 +1 @@\n-old\n+new",
        "show_full": False,
        "is_trust": False,
    }

    body = fragment_list_to_text(to_formatted_text(_approval_text(ui, approval)))
    footer = fragment_list_to_text(to_formatted_text(_approval_footer(ui, approval)))

    assert "Allow Apsara to edit file?" in body
    assert "Edit src/app.py" in body
    assert "-old" in body and "+new" in body
    assert "Allow once  ↵" in footer
    assert "Deny  esc" in footer
    assert "Allow for this chat  a" in footer
    assert "v full diff" in footer


def test_command_approval_card_does_not_offer_always_allow():
    ui = TuiConsoleUI(use_color=False, typing_delay=0)
    ui.sidebar_visible = False
    approval = {
        "title": "Run command",
        "preview": "$ pytest -q",
        "full": "$ pytest -q",
        "is_trust": False,
        "allow_always": False,
    }

    footer = fragment_list_to_text(to_formatted_text(_approval_footer(ui, approval)))

    assert "Allow once" in footer
    assert "Allow for this chat" not in footer


def test_narrow_approval_footer_keeps_allow_and_deny_visible():
    ui = TuiConsoleUI(use_color=False, typing_delay=0)
    ui.app = _FakeApplication(columns=30)
    ui.sidebar_visible = False
    approval = {
        "preview": "-old\n+new",
        "full": "@@ -1 +1 @@\n-old\n+new",
        "allow_always": True,
    }

    footer = fragment_list_to_text(to_formatted_text(_approval_footer(ui, approval)))

    assert "allow" in footer
    assert "n deny" in footer
    assert len(footer) <= ui.content_width() - 12


def test_status_bar_handles_unpriced_model_usage():
    ui = TuiConsoleUI(use_color=False, typing_delay=0)
    ui.app = _FakeApplication(columns=100)
    ui.sidebar_visible = False
    ui.usage({
        "prompt_tokens": 8,
        "completion_tokens": 2,
        "total_tokens": 10,
        "apsara_model": "custom/unpriced-model",
    })
    options = SimpleNamespace(dry_run=False, read_only=False)

    status = fragment_list_to_text(
        to_formatted_text(_status_right(ui, options, "custom/unpriced-model"))
    )

    assert "provider billed" in status


def test_bash_approval_includes_command_and_working_directory():
    title, preview, *_ = describe_action(
        "run_bash_command",
        {"command": "pytest -q", "cwd": "/workspace"},
    )

    assert title == "Run command"
    assert preview == "$ pytest -q\n  in /workspace"


def test_restored_history_shows_conversation_but_hides_tool_internals():
    ui = TuiConsoleUI(use_color=False, typing_delay=0)
    ui.app = _FakeApplication()
    ui.sidebar_visible = False
    history = [
        {"role": "user", "content": "Fix the bug"},
        {
            "role": "assistant",
            "content": "I will inspect it",
            "tool_calls": [{"function": {"name": "read_file"}}],
        },
        {"role": "tool", "content": "secret tool output"},
        {"role": "assistant", "content": "## Fixed\n\nThe bug is resolved."},
    ]

    _restore_history(ui, history)

    output = "\n".join(ui.rendered_lines())
    assert "Resumed 1 prior turn" in output
    assert "❯ Fix the bug" in output and "◆  Apsara" in output
    assert "Fixed" in output and "The bug is resolved." in output
    assert "I will inspect it" not in output
    assert "secret tool output" not in output

def test_expired_promotion_usage_is_not_reported_as_free(monkeypatch):
    monkeypatch.setattr("apsara_cli.engine.pricing._promotion_is_current", lambda _verified: False)
    monkeypatch.setattr("apsara_cli.engine.pricing._model_map", lambda: ({}, "bundled LiteLLM pricing"))
    ui = ConsoleUI(use_color=False, typing_delay=0)
    ui.usage({
        "prompt_tokens": 100,
        "completion_tokens": 50,
        "total_tokens": 150,
        "apsara_model": "opencode/big-pickle",
    })

    assert ui.calculate_session_cost() is None
    assert ui.session_cost_label() == "provider billed"
    assert ui._session_total_tokens == 150



def test_turn_footer_lists_changed_files_and_the_undo_checkpoint():
    ui = TuiConsoleUI(use_color=False, typing_delay=0)
    ui.app = _FakeApplication()
    ui.sidebar_visible = False
    ui.begin_turn()
    ui.last_run_state = "completed_unverified"
    ui.verification_reason = "No usable verifier was available"
    ui.report_turn_changes("abc123", [
        {"action": "modified", "path": "calc.py"},
        {"action": "created", "path": "test_calc.py"},
    ])
    ui.finish_turn()

    output = "\n".join(ui.rendered_lines())
    assert "● Changes applied · not verified" in output
    assert "No usable verifier was available" in output
    assert "~ calc.py" in output and "+ test_calc.py" in output
    assert "/undo-turn abc123" in output


def test_error_card_lists_next_steps_as_command_rows(capsys):
    from apsara_cli.shared.events import print_event

    ui = ConsoleUI(use_color=False)
    print_event({"type": "error", "message": "litellm.RateLimitError: GroqException - 429 Too Many Requests"}, ui)
    output = capsys.readouterr().out
    lines = [line for line in output.splitlines() if line.strip()]
    assert "Tip" not in output and "✗" not in output
    assert not any(ch in output for ch in "▎│|")
    assert any("Wait a moment" in line for line in lines)
    assert any("→ /models" in line and "Switch to another model" in line for line in lines)


def test_tui_error_card_is_a_solid_panel():
    ui = TuiConsoleUI(use_color=True)
    ui.app = SimpleNamespace(invalidate=lambda: None)
    ui.error_panel("Your API key has expired", "Create a new key.", "", [("/key set opencode", "Paste a new key"), ("/models", "Switch to another model")])
    card = [line for line in ui.rendered_lines() if line]
    plain = [Text.from_ansi(line).plain for line in card]
    assert plain[0].strip() == "Error"
    assert all("\x1b[48;2;" in line for line in card)
    assert len({Text.from_ansi(line).cell_len for line in card}) == 1  # every row padded to the same width
    assert any("Your API key has expired" in row for row in plain)
    assert any("→ /key set opencode" in row and "Paste a new key" in row for row in plain)
    assert "✗" not in "".join(plain) and "Tip" not in "".join(plain)


def _sidebar_plain(ui: TuiConsoleUI, model: str = "opencode/big-pickle") -> str:
    from apsara_cli.cli.tui import _sidebar_text

    text = _sidebar_text(ui, SimpleNamespace(), model, "s", [], "now")
    return fragment_list_to_text(to_formatted_text(text))


def test_sidebar_shows_only_live_sections_and_points_to_commands():
    ui = TuiConsoleUI(use_color=False)
    plain = _sidebar_plain(ui)
    for section in ("Context", "Changes"):
        assert section in plain
    for gone in ("THIS TURN", "MODEL ", "SESSION", "WORKSPACE", "KEYS", "in/out", "cost"):
        assert gone not in plain
    assert "No files changed yet" in plain
    assert "/status" in plain and "/model" in plain and "/session" in plain


def test_sidebar_lists_files_changed_this_session():
    ui = TuiConsoleUI(use_color=False)
    ui.note_session_changes([{"path": "calc.py", "action": "modified"}, {"path": "test_calc.py", "action": "created"}])
    ui.note_session_changes([{"path": "test_calc.py", "action": "modified"}, {"path": "old.py", "action": "deleted"}])
    plain = _sidebar_plain(ui)
    assert "~ calc.py" in plain and "+ test_calc.py" in plain and "- old.py" in plain
    assert "/diff to review" in plain
    ui.note_session_changes([{"path": "test_calc.py", "action": "deleted"}])
    assert "test_calc.py" not in _sidebar_plain(ui)


def test_sidebar_raises_attention_only_when_needed():
    ui = TuiConsoleUI(use_color=False)
    assert "Attention" not in _sidebar_plain(ui)
    ui._run_budget = {
        "steps_used": 22, "step_limit": 25, "tool_calls_used": 1, "tool_call_limit": 50,
        "reported_usage": 0, "estimated_usage": 0, "usage_limit": 100_000, "phase": "implement",
    }
    ui.mascot.begin_turn()
    plain = _sidebar_plain(ui)
    assert "Attention" in plain and "88% of steps used" in plain and "/details" in plain
    assert "Plan" in plain and "✓ Explore" in plain and "● Implement" in plain and "○ Verify" in plain


def test_boxes_stay_aligned_with_khmer_cjk_and_emoji():
    from prompt_toolkit.utils import get_cwidth

    message = "សូមពន្យល់កូដនេះ 日本語のとても長いテキストです 🎉 " * 4 + "end"
    for columns in (30, 60, 120):
        ui = TuiConsoleUI(use_color=False, typing_delay=0)
        ui.app = _FakeApplication(columns=columns)
        ui.sidebar_visible = False
        ui.append_user_message(message)
        card = [line for line in ui.rendered_lines() if line]
        assert len({get_cwidth(line) for line in card}) == 1
        shown = "".join(line[6:-2] for line in card[1:-1])
        assert "".join(shown.split()) == "".join(message.split())  # wrapped, never cut


def test_clip_cells_keeps_colour_codes_whole():
    from apsara_cli.shared.theme import cell_width, clip_cells

    clipped = clip_cells("\x1b[31mabcdefgh\x1b[0m", 5)
    assert clipped == "\x1b[31mabcd…\x1b[0m"
    assert cell_width(clipped) == 5
    assert clip_cells("abc", 5) == "abc"


def test_box_falls_back_to_ascii():
    from apsara_cli.shared.theme import box_lines

    assert box_lines(["hi"], 12, border_hex="#ffffff", title="T", use_color=False, ascii_only=True) == [
        "+- T ------+",
        "| hi       |",
        "+----------+",
    ]


def test_solid_panel_fills_every_cell_without_line_characters():
    from apsara_cli.shared.theme import KHMER_DUSK, bg_ansi, box_lines, cell_width, fg_ansi, sgr

    p = KHMER_DUSK
    body = [f"{sgr('ok', fg_ansi(p.success), use_color=True)} done", "ខ្មែរ 日本語 🎉", "x" * 80]
    lines = box_lines(body, 30, border_hex=p.warning, title="T", right="now", palette=p)
    assert len(lines) == 4  # title row and body only
    assert {cell_width(line) for line in lines} == {30}
    assert not any(char in "".join(lines) for char in "╭╮╰╯│─")
    # The state bar leads each row, and the fill resumes after styled text.
    assert all(line.startswith(f"\x1b[{bg_ansi(p.warning)}m ") for line in lines)
    assert f"\x1b[0m\x1b[{bg_ansi(p.card)}m done" in lines[1]
    assert "now" in box_lines(["hi"], 30, border_hex=p.border_strong, right="now", palette=p)[0]


def test_wrap_styled_keeps_words_colour_and_columns():
    from apsara_cli.shared.theme import cell_width, wrap_styled

    row = "  \x1b[1m/turns\x1b[0m    \x1b[2mList atomic checkpoints grouped by agent turn\x1b[0m"
    lines = wrap_styled(row, 34)
    plain = [Text.from_ansi(line).plain for line in lines]
    assert " ".join(" ".join(plain).split()) == "/turns List atomic checkpoints grouped by agent turn"
    assert all(cell_width(line) <= 34 for line in lines)
    assert all(line.startswith(" " * 12) and line[12] != " " for line in plain[1:])  # under the text
    assert all("\x1b[2m" in line for line in lines)
    assert "".join(part.strip() for part in wrap_styled("x" * 50, 20)) == "x" * 50  # no space to break at
    assert wrap_styled("short", 20) == ("short",)
    # When the last column has no room, it drops below instead of squeezing in.
    assert [r.rstrip() for r in wrap_styled("  /theme [dark|light]    Switch the colours now", 28)] == [
        "  /theme [dark|light]", "    Switch the colours now",
    ]


def test_panels_leave_room_around_their_text():
    from apsara_cli.shared.theme import KHMER_DUSK as p, box_lines

    def panel(**kwargs):
        lines = box_lines(["hello"], 30, border_hex=p.border_strong, palette=p, **kwargs)
        return [Text.from_ansi(line).plain for line in lines]

    blank = " " * 30
    text = "   hello".ljust(30)
    assert panel(title="Title", pad=True) == ["   Title".ljust(30), blank, text, blank]
    assert panel(pad=True) == [blank, text, blank]
    assert panel() == [text]  # tight windows keep the rows for content
