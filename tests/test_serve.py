"""Tests for the bidirectional JSON-RPC 2.0 stdio bridge (`apsara serve --stdio`)."""

from __future__ import annotations

import asyncio
from io import StringIO
import json
from pathlib import Path
from types import SimpleNamespace
import threading

import pytest

from apsara_cli.cli.parser import build_parser
from apsara_cli.cli.serve import PROTOCOL_VERSION, StdioJsonRpcServer


def _make_options(workspace: Path) -> SimpleNamespace:
    return SimpleNamespace(
        workspace_root=workspace,
        model="opencode/space-bunny-free",
        allow_bash=True,
        allowed_commands=None,
        max_file_size=None,
        bash_timeout=None,
        dry_run=False,
        read_only=False,
    )


def test_parser_accepts_serve_stdio(tmp_path: Path) -> None:
    parser = build_parser()
    args = parser.parse_args(["serve", "--stdio", "--workspace", str(tmp_path)])
    assert args.command == "serve"
    assert args.stdio is True
    assert args.workspace == str(tmp_path)


def test_initialize_models_and_unknown_method(tmp_path: Path) -> None:
    out = StringIO()
    err = StringIO()
    server = StdioJsonRpcServer(
        workspace=tmp_path,
        model="opencode/space-bunny-free",
        options=_make_options(tmp_path),
        stdout=out,
        stderr=err,
    )

    async def scenario() -> None:
        await server.handle_request(1, "initialize", {"protocolVersion": 0})
        await server.handle_request(2, "models/list", {})
        await server.handle_request(3, "models/select", {"id": "groq/openai/gpt-oss-120b"})
        await server.handle_request(4, "does/not/exist", {})

    asyncio.run(scenario())
    frames = [json.loads(line) for line in out.getvalue().splitlines() if line.strip()]
    assert len(frames) == 4

    assert frames[0]["id"] == 1
    assert frames[0]["result"]["protocolVersion"] == PROTOCOL_VERSION
    assert frames[0]["result"]["workspace"] == str(tmp_path.resolve())
    assert frames[0]["result"]["engine"]["name"] == "apsara"

    assert frames[1]["id"] == 2
    models = frames[1]["result"]["models"]
    assert len(models) > 0
    assert {"id", "label", "provider", "free"} <= set(models[0].keys())

    assert frames[2]["id"] == 3
    assert frames[2]["result"]["model"] == "groq/openai/gpt-oss-120b"

    assert frames[3]["id"] == 4
    assert frames[3]["error"]["code"] == -32601


def test_turn_start_streams_protocol_events_and_done(tmp_path: Path) -> None:
    out = StringIO()
    err = StringIO()

    async def fake_stream(history, *, model):
        yield json.dumps({"type": "run_state", "state": "planning", "run_id": "run-42"})
        yield json.dumps({"type": "assistant_dispatch", "content": "Inspecting project.", "tool_calls": [{"function": {"name": "read_file"}}]})
        yield json.dumps({"type": "tool_call", "call_id": "c1", "name": "read_file", "arguments": {"path": "README.md"}})
        yield json.dumps({"type": "tool_result", "call_id": "c1", "name": "read_file", "result": "hello\nworld"})
        yield json.dumps({"type": "run_state", "state": "verifying"})
        yield json.dumps({"type": "text_chunk", "content": "All set!"})
        yield json.dumps({"type": "run_state", "state": "completed_verified"})

    server = StdioJsonRpcServer(
        workspace=tmp_path,
        model="opencode/space-bunny-free",
        options=_make_options(tmp_path),
        stdout=out,
        stderr=err,
        stream_runner=fake_stream,
    )

    async def scenario() -> None:
        await server.handle_request(10, "turn/start", {"sessionId": "s1", "text": "Inspect README"})
        assert server._active_turn_task is not None
        await server._active_turn_task

    asyncio.run(scenario())
    frames = [json.loads(line) for line in out.getvalue().splitlines() if line.strip()]
    reply = next(f for f in frames if f.get("id") == 10)
    turn_id = reply["result"]["turnId"]

    events = [f["params"]["event"] for f in frames if f.get("method") == "turn/event" and f["params"]["turnId"] == turn_id]
    types = [e["type"] for e in events]
    assert "thinking_delta" in types
    assert "tool_call" in types
    assert "tool_result" in types
    assert "text_delta" in types
    assert events[-1] == {"type": "done", "outcome": "completed_verified"}


def test_bidirectional_approval_request_and_allow_always(tmp_path: Path) -> None:
    out = StringIO()
    err = StringIO()
    server = StdioJsonRpcServer(
        workspace=tmp_path,
        model="opencode/space-bunny-free",
        options=_make_options(tmp_path),
        stdout=out,
        stderr=err,
    )
    server._active_turn_id = "turn-7"
    server._active_turn_session = "sess-a"

    def respond_when_written() -> None:
        while True:
            lines = [ln for ln in out.getvalue().splitlines() if ln.strip()]
            if lines:
                req = json.loads(lines[-1])
                if req.get("method") == "approval/request":
                    server._on_raw_line(json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": {"decision": "approve_always"}}))
                    return

    responder = threading.Thread(target=respond_when_written, daemon=True)
    responder.start()

    approved_first = server.request_approval_sync("write_to_file", {"path": "demo.py", "content": "print(1)"}, timeout=5.0)
    responder.join(timeout=2.0)
    assert approved_first is True

    # Second reversible write in the same session should be auto-approved without emitting another prompt
    before_count = len([ln for ln in out.getvalue().splitlines() if ln.strip()])
    approved_second = server.request_approval_sync("edit_file", {"path": "demo.py"}, timeout=1.0)
    after_count = len([ln for ln in out.getvalue().splitlines() if ln.strip()])
    assert approved_second is True
    assert after_count == before_count


def _frames(out: StringIO) -> list[dict]:
    return [json.loads(line) for line in out.getvalue().splitlines() if line.strip()]


def _wait_for_approval_frame(out: StringIO, timeout: float = 5.0) -> dict:
    import time

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        for frame in _frames(out):
            if frame.get("method") == "approval/request":
                return frame
        time.sleep(0.01)
    raise AssertionError("approval/request was never written")


def test_turn_cancel_denies_pending_approval_from_reader_thread(tmp_path: Path) -> None:
    out = StringIO()
    server = StdioJsonRpcServer(
        workspace=tmp_path,
        model="opencode/space-bunny-free",
        options=_make_options(tmp_path),
        stdout=out,
        stderr=StringIO(),
    )
    server._active_turn_id = "turn-3"
    server._active_turn_session = "sess-b"
    server._always_approved_sessions.add("sess-b")

    result: dict[str, bool] = {}

    def ask() -> None:
        # External MCP calls are never covered by blanket approval, so this prompts.
        result["approved"] = server.request_approval_sync("mcp_tool_call", {"tool": "mcp__gh__create_issue"}, timeout=30.0)

    worker = threading.Thread(target=ask, daemon=True)
    worker.start()
    _wait_for_approval_frame(out)

    # Simulates the stdin reader thread receiving a cancel while the event
    # loop is blocked inside the synchronous approval wait.
    server._on_raw_line(json.dumps({"jsonrpc": "2.0", "id": 99, "method": "turn/cancel", "params": {"turnId": "turn-3"}}))
    worker.join(timeout=2.0)
    assert not worker.is_alive()
    assert result["approved"] is False
    assert server._pending_outbound == {}

    # The cancelled turn neither prompts again nor uses blanket approval.
    before = len(_frames(out))
    assert server.request_approval_sync("edit_file", {"path": "a.py"}, timeout=1.0) is False
    assert len(_frames(out)) == before


def test_turn_cancel_for_stale_turn_keeps_pending_approval(tmp_path: Path) -> None:
    out = StringIO()
    server = StdioJsonRpcServer(
        workspace=tmp_path,
        model="opencode/space-bunny-free",
        options=_make_options(tmp_path),
        stdout=out,
        stderr=StringIO(),
    )
    server._active_turn_id = "turn-5"
    server._active_turn_session = "sess-c"
    result: dict[str, bool] = {}

    worker = threading.Thread(
        target=lambda: result.update(approved=server.request_approval_sync("mcp_tool_call", {"tool": "mcp__gh__create_issue"}, timeout=10.0)),
        daemon=True,
    )
    worker.start()
    request = _wait_for_approval_frame(out)

    server._on_raw_line(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "turn/cancel", "params": {"turnId": "turn-4"}}))
    worker.join(timeout=0.2)
    assert worker.is_alive()

    server._on_raw_line(json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": {"decision": "approve"}}))
    worker.join(timeout=2.0)
    assert result["approved"] is True


def test_tool_events_use_engine_tool_call_ids(tmp_path: Path) -> None:
    out = StringIO()

    async def fake_stream(history, *, model):
        yield json.dumps({"type": "tool_call", "tool_call_id": "call_a", "name": "read_file", "arguments": {"path": "a.py"}})
        yield json.dumps({"type": "tool_call", "tool_call_id": "call_b", "name": "read_file", "arguments": {"path": "b.py"}})
        yield json.dumps({"type": "tool_result", "tool_call_id": "call_b", "name": "read_file", "result": "b"})
        yield json.dumps({"type": "tool_result", "tool_call_id": "call_a", "name": "read_file", "result": "a"})
        yield json.dumps({"type": "run_state", "state": "completed"})

    server = StdioJsonRpcServer(
        workspace=tmp_path,
        model="opencode/space-bunny-free",
        options=_make_options(tmp_path),
        stdout=out,
        stderr=StringIO(),
        stream_runner=fake_stream,
    )

    async def scenario() -> None:
        await server.handle_request(1, "turn/start", {"sessionId": "s", "text": "read both"})
        await server._active_turn_task

    asyncio.run(scenario())
    events = [f["params"]["event"] for f in _frames(out) if f.get("method") == "turn/event"]
    assert [e["callId"] for e in events if e["type"] == "tool_call"] == ["call_a", "call_b"]
    assert [e["callId"] for e in events if e["type"] == "tool_result"] == ["call_b", "call_a"]


def test_turn_start_without_provider_key_returns_32001(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import apsara_cli.cli.auth as auth

    monkeypatch.setattr(auth, "credentials_present_for_model", lambda model: False)
    out = StringIO()
    server = StdioJsonRpcServer(
        workspace=tmp_path,
        model="opencode/space-bunny-free",
        options=_make_options(tmp_path),
        stdout=out,
        stderr=StringIO(),
    )

    asyncio.run(server.handle_request(7, "turn/start", {"sessionId": "s", "text": "hello"}))
    reply = _frames(out)[0]
    assert reply["id"] == 7
    assert reply["error"]["code"] == -32001
    assert reply["error"]["data"]["provider"] == "opencode"
    assert reply["error"]["data"]["envVars"] == ["OPENCODE_API_KEY"]
    assert server._active_turn_task is None


def _server(workspace: Path, out: StringIO, runner=None) -> StdioJsonRpcServer:
    return StdioJsonRpcServer(
        workspace=workspace,
        model="opencode/space-bunny-free",
        options=_make_options(workspace),
        stdout=out,
        stderr=StringIO(),
        stream_runner=runner,
    )


def test_file_approval_shows_the_complete_diff(tmp_path: Path) -> None:
    from apsara_cli.engine.tools import agent_runtime_context, write_to_file

    target = tmp_path / "a.py"
    target.write_text("".join(f"line{i} = {i}\n" for i in range(300)), encoding="utf-8")
    out = StringIO()
    server = _server(tmp_path, out)
    server._active_turn_id = "turn-1"

    with agent_runtime_context(
        workspace_root=tmp_path,
        confirmation_callback=lambda action, data: server.request_approval_sync(action, data, timeout=0.05),
    ):
        write_to_file("a.py", target.read_text(encoding="utf-8").replace("line299 = 299", "changed_tail = 1"))

    detail = _frames(out)[0]["params"]["detail"]
    assert "-line299 = 299" in detail
    assert "+changed_tail = 1" in detail


def test_shortened_approval_previews_say_so() -> None:
    from apsara_cli.cli import serve

    _, short = serve.approval_detail("delete_file", {"path": "a", "content_preview": "x" * 10})
    _, cut = serve.approval_detail("delete_file", {"path": "a", "content_preview": "x" * 800})
    assert short == "x" * 10
    assert "preview shortened" in cut

    huge = "+" * (serve.MAX_APPROVAL_DETAIL_CHARS + 7)
    _, detail = serve.approval_detail("edit_file", {"path": "a", "diff_editor": huge})
    assert detail.startswith("[WARNING: 7 characters")


@pytest.mark.parametrize("ending", ["cancel", "error"])
def test_interrupted_turn_stays_in_the_conversation(tmp_path: Path, ending: str) -> None:
    seen: list[list[dict]] = []

    async def fake_stream(history, *, model):
        seen.append([dict(message) for message in history])
        if len(seen) == 1:
            yield {"type": "assistant_dispatch", "content": "", "tool_calls": [{"id": "c1"}]}
            yield {"type": "tool_result", "name": "edit_file", "tool_call_id": "c1", "result": "edited"}
            yield {"type": "assistant_dispatch", "content": "", "tool_calls": [{"id": "c2"}]}
            if ending == "error":
                raise RuntimeError("provider failed")
            await asyncio.sleep(30)
        yield {"type": "final_answer", "content": "done"}

    server = _server(tmp_path, StringIO(), fake_stream)

    async def scenario() -> None:
        started = await server._dispatch_method("turn/start", {"sessionId": "s", "text": "first"})
        task = server._active_turn_task
        if ending == "cancel":
            await asyncio.sleep(0.05)
            await server._dispatch_method("turn/cancel", {"turnId": started["turnId"]})
        await asyncio.gather(task, return_exceptions=True)
        await server._dispatch_method("turn/start", {"sessionId": "s", "text": "continue"})
        await server._active_turn_task

    asyncio.run(scenario())
    second = seen[1]
    assert second[0] == {"role": "user", "content": "first"}
    assert any(message.get("content") == "edited" for message in second)
    assert second[-1] == {"role": "user", "content": "continue"}
    # No dangling tool call survives; providers reject those.
    calls = [call["id"] for message in second for call in message.get("tool_calls", [])]
    assert calls == ["c1"]


def test_turn_start_history_replaces_the_session(tmp_path: Path) -> None:
    seen: list[list[dict]] = []

    async def fake_stream(history, *, model):
        seen.append([dict(message) for message in history])
        yield {"type": "final_answer", "content": "ok"}

    out = StringIO()
    server = _server(tmp_path, out, fake_stream)
    restored = [{"role": "user", "content": "old"}, {"role": "assistant", "content": "answer"}]

    async def scenario() -> None:
        for params in ({"text": "a"}, {"text": "b", "history": restored}, {"text": "c", "history": []}):
            await server._dispatch_method("turn/start", {"sessionId": "s", **params})
            await server._active_turn_task
        await server.handle_request(9, "turn/start", {"text": "d", "history": [{"role": "system", "content": "x"}]})

    asyncio.run(scenario())
    assert [m["content"] for m in seen[1]] == ["old", "answer", "b"]
    assert [m["content"] for m in seen[2]] == ["c"]
    assert _frames(out)[-1]["error"]["code"] == -32602


def test_checkpoints_list_and_undo_restore_real_files(tmp_path: Path) -> None:
    from apsara_cli.engine import turn_checkpoints as checkpoints

    target = tmp_path / "a.txt"
    target.write_text("before", encoding="utf-8")
    checkpoints.begin_turn_checkpoint(tmp_path, "run1", "Change a.txt")
    token = checkpoints.activate_turn_checkpoint("run1")
    checkpoints.capture_turn_paths(tmp_path, [target])
    target.write_text("after", encoding="utf-8")
    checkpoints.deactivate_turn_checkpoint(token)

    server = _server(tmp_path, StringIO())

    async def scenario() -> None:
        assert await server._dispatch_method("checkpoints/list", {}) == {"checkpoints": []}
        checkpoints.finish_turn_checkpoint(tmp_path, "run1", "completed")
        [listed] = (await server._dispatch_method("checkpoints/list", {}))["checkpoints"]
        assert (listed["turnId"], listed["files"], listed["reverted"]) == ("run1", ["a.txt"], False)

        result = await server._dispatch_method("turn/undo", {"turnId": "run1"})
        assert result == {"restored": ["a.txt"], "removed": [], "conflicts": []}
        assert target.read_text(encoding="utf-8") == "before"

        [listed] = (await server._dispatch_method("checkpoints/list", {}))["checkpoints"]
        assert (listed["files"], listed["reverted"]) == (["a.txt"], True)

        # A missing id must not silently undo the latest turn.
        await server.handle_request(1, "turn/undo", {})

    asyncio.run(scenario())
    assert _frames(server._stdout)[-1]["error"]["code"] == -32602
