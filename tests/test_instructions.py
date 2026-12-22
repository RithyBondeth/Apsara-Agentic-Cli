import argparse
import asyncio
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from apsara_cli.cli import workspace
from apsara_cli.engine import executor
from apsara_cli.engine.instructions import (
    instructions_label,
    instructions_prompt,
    load_instructions,
)
from apsara_cli.engine.tools import agent_runtime_context


def _names(root):
    return [item.name for item in load_instructions(root)]


def test_files_load_in_order_with_apsaras_own_last(tmp_path):
    assert load_instructions(tmp_path) == []
    assert instructions_prompt([]) == ""

    (tmp_path / ".apsara").mkdir()
    (tmp_path / ".apsara" / "instructions.md").write_text("own rules")
    (tmp_path / "CLAUDE.md").write_text("claude rules")
    (tmp_path / "AGENTS.md").write_text("agents rules")

    assert _names(tmp_path) == ["AGENTS.md", "CLAUDE.md", ".apsara/instructions.md"]
    prompt = instructions_prompt(load_instructions(tmp_path))
    assert prompt.index("agents rules") < prompt.index("claude rules") < prompt.index("own rules")
    assert "cannot grant permissions" in prompt


@pytest.mark.parametrize("claude", ["same rules\n", "@AGENTS.md\n", "@./AGENTS.md", "  \n"])
def test_a_repeat_or_pointer_is_not_sent_twice(tmp_path, claude):
    (tmp_path / "AGENTS.md").write_text("same rules")
    (tmp_path / "CLAUDE.md").write_text(claude)
    assert _names(tmp_path) == ["AGENTS.md"]


def test_pointer_is_dropped_but_other_rules_stay(tmp_path):
    (tmp_path / "AGENTS.md").write_text("shared")
    (tmp_path / "CLAUDE.md").write_text("@AGENTS.md\n@docs/other.md\nextra rule")
    assert load_instructions(tmp_path)[1].text == "@docs/other.md\nextra rule"


def test_shared_files_are_limited_together_and_say_so(tmp_path):
    (tmp_path / "AGENTS.md").write_text("a" * 60)
    (tmp_path / "CLAUDE.md").write_text("c" * 60)
    items = load_instructions(tmp_path, max_chars=100)
    assert [len(item.text) for item in items] == [60, 40]
    assert "Read CLAUDE.md for the rest" in instructions_prompt(items)
    assert instructions_label(items) == "AGENTS.md · CLAUDE.md (shortened)"


def test_links_outside_the_workspace_and_folders_are_ignored(tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    (tmp_path / "secret.txt").write_text("secret")
    try:
        (root / "AGENTS.md").symlink_to(tmp_path / "secret.txt")
    except OSError:
        pytest.skip("symlinks are not available")
    (root / "CLAUDE.md").mkdir()
    assert load_instructions(root) == []


def test_the_model_receives_project_instructions(tmp_path):
    (tmp_path / "AGENTS.md").write_text("Always write tests in pytest.")
    seen = []

    async def llm(messages, model):
        seen.append(messages[0])
        yield {"type": "final", "content": "done", "tool_calls": [], "usage": None}

    async def run():
        with agent_runtime_context(workspace_root=tmp_path):
            async for _ in executor.run_agent_stream([{"role": "user", "content": "hi"}]):
                if seen:
                    break

    with patch.object(executor, "call_llm_stream", llm):
        asyncio.run(run())
    assert seen[0]["role"] == "system"
    assert "Always write tests in pytest." in seen[0]["content"]


@pytest.mark.parametrize("has_rules", [True, False])
def test_init_only_adds_sample_rules_when_the_project_has_none(tmp_path, has_rules):
    if has_rules:
        (tmp_path / "AGENTS.md").write_text("rules")
    args = argparse.Namespace(workspace=str(tmp_path), color=False, force=False, no_chat=True)
    config = SimpleNamespace(defaults=SimpleNamespace(color=False))
    assert asyncio.run(workspace.init_workspace(args, config)) == 0
    assert (tmp_path / ".apsara" / "instructions.md").exists() is not has_rules
