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
        await server.handle_request(3, "models/select", {"id": "groq/llama-3.3-70b-versatile"})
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
    assert frames[2]["result"]["model"] == "groq/llama-3.3-70b-versatile"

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
