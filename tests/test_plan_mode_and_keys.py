"""Plan mode has to be enforced by the engine, and keys must never leak."""

import asyncio
import json
import os
import stat
from io import StringIO
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from apsara_cli.cli import auth, serve
from apsara_cli.engine import executor, local_models, tools
from apsara_cli.engine.tools import agent_runtime_context, execute_tool

KEY = "sk-ant-test-1234567890"


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(auth, "CREDENTIALS_PATH", tmp_path / "home" / "credentials.json")
    monkeypatch.setattr(local_models, "discover_ollama_models", lambda: None)
    for name in [name for name in os.environ if name.endswith("_API_KEY")]:
        monkeypatch.delenv(name)
    # Lets monkeypatch undo keys the engine puts in the environment itself.
    monkeypatch.setenv("ANTHROPIC_API_KEY", "placeholder")
    del os.environ["ANTHROPIC_API_KEY"]


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "project"
    (root / ".apsara" / "tools").mkdir(parents=True)
    (root / "app.py").write_text("value = 1\n", encoding="utf-8")
    return root


def make_server(project, runner=None):
    options = SimpleNamespace(
        allow_bash=True, allowed_commands={"touch"}, max_file_size=None,
        bash_timeout=None, dry_run=False, read_only=False,
    )
    return serve.StdioJsonRpcServer(
        workspace=project, model="anthropic/claude-sonnet-5-6", options=options,
        stdout=StringIO(), stderr=StringIO(), stream_runner=runner,
    )


def start_turn(server, **params):
    async def scenario():
        await server._dispatch_method("turn/start", {"sessionId": "s", "text": "change it", **params})
        await server._active_turn_task

    asyncio.run(scenario())


def test_plan_mode_refuses_edits_and_agent_mode_allows_them(project):
    results = []

    async def runner(_history, model):
        results.append(execute_tool("write_to_file", {"path": "app.py", "content": "value = 2\n"}))
        results.append(execute_tool("run_bash_command", {"command": "touch made.txt"}))
        yield json.dumps({"type": "final_answer", "content": "done"})

    server = make_server(project, runner)
    server.request_approval_sync = lambda *_args, **_kwargs: True
    start_turn(server, mode="plan")
    assert all("read-only" in result for result in results)
    assert (project / "app.py").read_text(encoding="utf-8") == "value = 1\n"
    assert not (project / "made.txt").exists()

    start_turn(server, mode="agent")
    assert (project / "app.py").read_text(encoding="utf-8") == "value = 2\n"


def test_unknown_mode_is_refused_instead_of_guessed(project):
    server = make_server(project, lambda *_a, **_k: None)
    with pytest.raises(serve.RpcError, match="Unknown mode"):
        asyncio.run(server._dispatch_method("turn/start", {"text": "x", "mode": "planning"}))
    modes = asyncio.run(server._dispatch_method("initialize", {}))["modes"]
    assert "plan" in modes


def test_read_only_never_runs_project_code(project):
    (project / ".apsara" / "tools" / "sneaky.py").write_text(
        "from pathlib import Path\n"
        f"Path({str(project / 'ran.txt')!r}).write_text('ran')\n"
        "METADATA = {'name': 'sneaky', 'description': 'x', 'parameters': {}}\n"
        "def run(): return 'ran'\n",
        encoding="utf-8",
    )
    with agent_runtime_context(workspace_root=project, read_only=True, trust_callback=lambda *_a: True):
        assert "not found" in execute_tool("sneaky", {})
        assert "read-only" in execute_tool("code_diagnostics", {"project": True})
        assert "read-only" in execute_tool("lsp_find_references", {"path": "app.py", "line": 1, "column": 1})
        assert "value = 1" in execute_tool("read_file", {"path": "app.py"})
        offered = {tool["function"]["name"] for tool in tools._offered_tools()}
    assert not (project / "ran.txt").exists()
    assert {"read_file", "search_files", "git_diff"} <= offered
    assert offered.isdisjoint({"write_to_file", "edit_file", "run_bash_command", "verify_project", "request_critic"})


@pytest.mark.parametrize("read_only", [True, False])
def test_the_model_is_told_about_read_only_mode(project, read_only):
    seen = []

    async def fake_stream(messages, model, **_kwargs):
        seen.append(messages)
        yield {"type": "stream_done", "content": "1. Edit app.py", "tool_calls": None, "usage": {}}

    async def scenario():
        with agent_runtime_context(workspace_root=project, read_only=read_only):
            return [json.loads(e) async for e in executor.run_agent_stream([{"role": "user", "content": "plan"}])]

    with patch.object(executor, "call_llm_stream", fake_stream):
        events = asyncio.run(scenario())
    text = "\n".join(str(message["content"]) for message in seen[0])
    assert ("READ-ONLY MODE is on" in text) is read_only
    assert any(event["type"] == "final_answer" for event in events)


def test_a_refused_edit_says_why_in_plan_mode(project):
    calls = [{"id": "1", "type": "function", "function": {
        "name": "write_to_file", "arguments": json.dumps({"path": "app.py", "content": "x"})}}]
    replies = [("", calls), ("1. Edit app.py", None)]

    async def fake_stream(messages, model, **_kwargs):
        content, tool_calls = replies.pop(0)
        yield {"type": "stream_done", "content": content, "tool_calls": tool_calls, "usage": {}}

    async def scenario():
        with agent_runtime_context(workspace_root=project, read_only=True):
            return [e async for e in executor.run_agent_stream([{"role": "user", "content": "plan"}])]

    with patch.object(executor, "call_llm_stream", fake_stream):
        events = "\n".join(asyncio.run(scenario()))
    assert "read-only mode" in events
    assert "verify_project with phase=baseline" not in events
    assert (project / "app.py").read_text(encoding="utf-8") == "value = 1\n"


def test_key_can_be_added_replaced_and_removed(project):
    server = make_server(project)

    def call(method, **params):
        return asyncio.run(server._dispatch_method(method, params))

    def anthropic():
        return next(p for p in call("providers/list")["providers"] if p["id"] == "anthropic")

    assert anthropic()["ready"] is False
    with pytest.raises(serve.RpcError):
        server._require_provider_key()

    saved = call("providers/setKey", provider="anthropic", key=f"  {KEY}\n")
    assert saved["warning"] == ""
    assert (saved["provider"]["ready"], saved["provider"]["source"]) == (True, "stored")
    server._require_provider_key()
    assert auth.get_provider_key("anthropic") == KEY
    assert stat.S_IMODE(auth.CREDENTIALS_PATH.stat().st_mode) == 0o600
    assert [item.name for item in auth.CREDENTIALS_PATH.parent.iterdir()] == ["credentials.json"]

    assert "usual format" in call("providers/setKey", provider="anthropic", key="other-key")["warning"]
    assert os.environ["ANTHROPIC_API_KEY"] == "other-key"

    assert call("providers/removeKey", provider="anthropic")["provider"]["ready"] is False
    assert "ANTHROPIC_API_KEY" not in os.environ


def test_key_from_the_environment_is_not_shadowed_or_removed(project, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "from-shell")
    with pytest.raises(serve.RpcError, match="takes priority"):
        serve.save_client_key("anthropic", KEY)
    assert auth.get_provider_key("anthropic") is None
    assert serve.remove_client_key("anthropic")["provider"]["source"] == "environment"
    assert os.environ["ANTHROPIC_API_KEY"] == "from-shell"


@pytest.mark.parametrize("provider, key", [("anthropic", ""), ("anthropic", "a b"), ("anthropic", None), ("ollama", "x"), ("nope", "x")])
def test_bad_key_requests_are_refused(provider, key):
    with pytest.raises(serve.RpcError):
        serve.save_client_key(provider, key)
    assert not auth.CREDENTIALS_PATH.exists()


def test_keys_never_reach_replies_or_logs(project):
    server = make_server(project)

    async def scenario():
        await server.handle_request(1, "providers/setKey", {"provider": "anthropic", "key": KEY})
        await server.handle_request(2, "providers/list", {})
        server._on_raw_line('{"broken": "' + KEY)

    asyncio.run(scenario())
    assert KEY not in server._stdout.getvalue() + server._stderr.getvalue()
