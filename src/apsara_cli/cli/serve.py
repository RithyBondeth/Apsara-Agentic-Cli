"""Bidirectional JSON-RPC 2.0 stdio bridge for Apsara Desktop (`apsara serve --stdio`).

Implements the wire contract documented in `Apsara-Agentic-Desktop/docs/ENGINE_PROTOCOL.md`:
- Newline-delimited JSON-RPC 2.0 frames on stdin/stdout.
- Diagnostics and logs strictly on stderr (never pollute stdout).
- Dedicated stdin reader thread so synchronous tool confirmation callbacks can
  send `approval/request` to Desktop and await the response without deadlocking
  the asyncio event loop.
"""

from __future__ import annotations

import asyncio
from concurrent.futures import Future as ThreadFuture
import json
from pathlib import Path
import sys
import threading
import time
from typing import Any, Callable, Optional, TextIO

from apsara_cli import __version__
from apsara_cli.cli.history import trim_history_for_request, update_history_from_event
from apsara_cli.cli.options import resolve_runtime_options
from apsara_cli.engine.models import MODELS, resolve_model_id
from apsara_cli.engine.tools import agent_runtime_context
from apsara_cli.engine.turn_checkpoints import restore_turn_checkpoint
from apsara_cli.shared.events import (
    _error_suggestion,
    _tool_result_summary,
    _tool_spinner_label,
)
from apsara_cli.shared.ui import action_allows_blanket_approval, describe_action

PROTOCOL_VERSION = 0


class RpcError(Exception):
    def __init__(self, code: int, message: str, data: Any = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data


class StdioJsonRpcServer:
    """Newline-delimited bidirectional JSON-RPC 2.0 server over stdio."""

    def __init__(
        self,
        *,
        workspace: Path,
        model: str,
        options: Any,
        stdin: Optional[TextIO] = None,
        stdout: Optional[TextIO] = None,
        stderr: Optional[TextIO] = None,
        stream_runner: Optional[Callable[..., Any]] = None,
    ) -> None:
        self.workspace = workspace.resolve()
        self.model = resolve_model_id(model)
        self.options = options
        self._stdin = stdin or sys.stdin
        self._stdout = stdout or sys.stdout
        self._stderr = stderr or sys.stderr
        self._stream_runner = stream_runner

        self._write_lock = threading.Lock()
        self._pending_lock = threading.Lock()
        self._pending_outbound: dict[int, ThreadFuture[Any]] = {}
        self._next_rpc_id = 1

        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._shutdown_event = asyncio.Event()
        self._inflight: set[asyncio.Task[None]] = set()
        self._sessions: dict[str, list[dict[str, Any]]] = {}
        self._always_approved_sessions: set[str] = set()

        self._turn_counter = 0
        self._active_turn_id: Optional[str] = None
        self._active_turn_session: Optional[str] = None
        self._active_turn_task: Optional[asyncio.Task[None]] = None
        self._turn_to_run_id: dict[str, str] = {}
        # Turn ids whose cancellation arrived from Desktop. Read by the
        # approval bridge, which may be blocking the event loop, so it is
        # guarded by `_pending_lock` rather than relying on loop scheduling.
        self._cancelled_turns: set[str] = set()

    def _log(self, message: str) -> None:
        try:
            self._stderr.write(f"[apsara-serve] {message}\n")
            self._stderr.flush()
        except OSError:
            pass

    def _write_frame(self, payload: dict[str, Any]) -> None:
        line = json.dumps(payload, ensure_ascii=False)
        with self._write_lock:
            self._stdout.write(line + "\n")
            self._stdout.flush()

    def send_notification(self, method: str, params: dict[str, Any]) -> None:
        self._write_frame({"jsonrpc": "2.0", "method": method, "params": params})

    def send_result(self, req_id: Any, result: Any) -> None:
        self._write_frame({"jsonrpc": "2.0", "id": req_id, "result": result})

    def send_error(self, req_id: Any, code: int, message: str, data: Any = None) -> None:
        err: dict[str, Any] = {"code": code, "message": message}
        if data is not None:
            err["data"] = data
        self._write_frame({"jsonrpc": "2.0", "id": req_id, "error": err})

    def request_approval_sync(
        self,
        action: str,
        payload: Optional[dict[str, Any]] = None,
        *,
        timeout: float = 300.0,
    ) -> bool:
        """Bridge synchronous tool confirmation callbacks to Desktop `approval/request`."""
        data = payload if isinstance(payload, dict) else {}
        session_id = self._active_turn_session or "default"
        turn_id = self._active_turn_id or "turn-0"
        allow_always = action_allows_blanket_approval(action)

        title, preview, *_ = describe_action(action, data)
        detail = preview or ""
        if not detail and data:
            detail = json.dumps(data, ensure_ascii=False, indent=2)

        with self._pending_lock:
            # A cancelled turn must not prompt again or keep applying
            # blanket approvals while its task unwinds.
            if turn_id in self._cancelled_turns:
                return False
            if allow_always and session_id in self._always_approved_sessions:
                return True
            rpc_id = self._next_rpc_id
            self._next_rpc_id += 1
            future: ThreadFuture[Any] = ThreadFuture()
            self._pending_outbound[rpc_id] = future

        self._write_frame({
            "jsonrpc": "2.0",
            "id": rpc_id,
            "method": "approval/request",
            "params": {
                "turnId": turn_id,
                "action": action,
                "title": title,
                "detail": detail,
                "allowAlways": allow_always,
            },
        })

        try:
            response = future.result(timeout=timeout)
        except Exception as exc:
            self._log(f"approval/request timed out or failed: {exc}")
            with self._pending_lock:
                self._pending_outbound.pop(rpc_id, None)
            return False

        with self._pending_lock:
            if turn_id in self._cancelled_turns:
                return False

        decision = ""
        if isinstance(response, dict):
            decision = str(response.get("decision", "")).strip()
        if decision == "approve_always" and allow_always:
            self._always_approved_sessions.add(session_id)
            return True
        return decision == "approve"

    def _require_provider_key(self) -> None:
        """Fail `turn/start` up front (-32001) when the model's key is missing."""
        from apsara_cli.cli.auth import credentials_present_for_model
        from apsara_cli.cli.options import detect_model_credentials

        if credentials_present_for_model(self.model):
            return
        provider, env_vars, _note = detect_model_credentials(self.model)
        env_vars = list(env_vars or [])
        raise RpcError(
            -32001,
            f"No API key found for {self.model}. Set {' or '.join(env_vars) or 'the provider key'} "
            "or run `apsara login`.",
            {"provider": provider, "model": self.model, "envVars": env_vars},
        )

    def _emit_turn_event(self, turn_id: str, event: dict[str, Any]) -> None:
        self.send_notification("turn/event", {"turnId": turn_id, "event": event})

    async def handle_request(self, req_id: Any, method: str, params: dict[str, Any]) -> None:
        try:
            result = await self._dispatch_method(method, params)
            if req_id is not None:
                self.send_result(req_id, result)
        except RpcError as exc:
            if req_id is not None:
                self.send_error(req_id, exc.code, exc.message, exc.data)
        except Exception as exc:
            self._log(f"Unhandled error in {method}: {exc}")
            if req_id is not None:
                self.send_error(req_id, -32603, str(exc))

    async def _dispatch_method(self, method: str, params: dict[str, Any]) -> Any:
        if method == "initialize":
            return {
                "protocolVersion": PROTOCOL_VERSION,
                "engine": {"name": "apsara", "version": __version__},
                "workspace": str(self.workspace),
                "model": self.model,
            }

        if method == "models/list":
            return {
                "models": [
                    {
                        "id": entry.model_id,
                        "label": entry.display_name,
                        "provider": entry.provider,
                        "free": entry.tier in {"free", "local"},
                    }
                    for entry in MODELS
                    if entry.lifecycle != "retired"
                ]
            }

        if method == "models/select":
            raw_id = str(params.get("id") or "").strip()
            if not raw_id:
                raise RpcError(-32602, "Missing required parameter 'id'.")
            self.model = resolve_model_id(raw_id)
            self._log(f"Selected model: {self.model}")
            return {"model": self.model}

        if method == "turn/start":
            if self._active_turn_task is not None and not self._active_turn_task.done():
                raise RpcError(-32002, "A turn is already running.")
            session_id = str(params.get("sessionId") or "default").strip() or "default"
            text = str(params.get("text") or "").strip()
            if not text:
                raise RpcError(-32602, "Missing required parameter 'text'.")
            if self._stream_runner is None:
                self._require_provider_key()

            self._turn_counter += 1
            turn_id = f"turn-{self._turn_counter}"
            self._active_turn_id = turn_id
            self._active_turn_session = session_id
            self._active_turn_task = asyncio.create_task(
                self._run_turn(turn_id=turn_id, session_id=session_id, text=text)
            )
            return {"turnId": turn_id}

        if method == "turn/cancel":
            turn_id = str(params.get("turnId") or "")
            if not turn_id or turn_id != self._active_turn_id or self._active_turn_task is None:
                return {"cancelled": False}
            if not self._active_turn_task.done():
                self._abort_pending_approvals(turn_id)
                self._active_turn_task.cancel()
                return {"cancelled": True}
            return {"cancelled": False}

        if method == "turn/undo":
            turn_id = str(params.get("turnId") or "").strip() or None
            resolved_run_id = self._turn_to_run_id.get(turn_id or "", turn_id)
            try:
                res = restore_turn_checkpoint(self.workspace, resolved_run_id)
                rollback = res.get("rollback") or {}
                return {
                    "restored": list(rollback.get("restored") or []),
                    "conflicts": list(rollback.get("conflicts") or []),
                }
            except FileNotFoundError as exc:
                raise RpcError(-32003, str(exc)) from exc

        if method == "shutdown":
            if self._active_turn_task is not None and not self._active_turn_task.done():
                self._active_turn_task.cancel()
            self._shutdown_event.set()
            return {}

        raise RpcError(-32601, f"Method not found: {method}")

    async def _run_turn(self, *, turn_id: str, session_id: str, text: str) -> None:
        from apsara_cli.engine.executor import run_agent_stream

        runner = self._stream_runner or run_agent_stream
        history = self._sessions.setdefault(session_id, [])
        next_history = [*history, {"role": "user", "content": text}]

        outcome = "completed"
        streamed_any_text = False
        think_started = time.monotonic()
        tool_call_seq = 0
        pending_call_ids: dict[str, list[str]] = {}

        self._emit_turn_event(turn_id, {"type": "state", "state": "planning"})

        try:
            with agent_runtime_context(
                workspace_root=self.workspace,
                enable_bash=getattr(self.options, "allow_bash", True),
                allowed_commands=getattr(self.options, "allowed_commands", None),
                max_file_size_bytes=getattr(self.options, "max_file_size", None),
                bash_timeout_seconds=getattr(self.options, "bash_timeout", None),
                confirmation_callback=self.request_approval_sync,
                trust_callback=self.request_approval_sync,
                dry_run=getattr(self.options, "dry_run", False),
                read_only=getattr(self.options, "read_only", False),
                model=self.model,
            ):
                if self._stream_runner is None:
                    trim_result = await trim_history_for_request(next_history, model=self.model)
                    if trim_result.dropped_turns:
                        next_history = list(trim_result.request_history)

                async for chunk_str in runner(next_history, model=self.model):
                    raw = json.loads(chunk_str) if isinstance(chunk_str, str) else chunk_str
                    if not isinstance(raw, dict):
                        continue
                    if raw.get("run_id"):
                        self._turn_to_run_id[turn_id] = str(raw["run_id"])

                    etype = raw.get("type")
                    if etype == "run_state":
                        state = str(raw.get("state") or "")
                        if state in {"planning", "executing", "verifying"}:
                            self._emit_turn_event(turn_id, {"type": "state", "state": state})
                        elif state in {
                            "completed_verified",
                            "completed_unverified",
                            "completed",
                            "blocked",
                            "failed",
                            "cancelled",
                        }:
                            outcome = state

                    elif etype == "assistant_dispatch":
                        thought = str(raw.get("content") or "").strip()
                        if thought:
                            elapsed = max(1, int(round(time.monotonic() - think_started)))
                            self._emit_turn_event(
                                turn_id,
                                {
                                    "type": "thinking_delta",
                                    "text": thought + "\n",
                                    "durationSeconds": elapsed,
                                },
                            )
                        if raw.get("tool_calls"):
                            self._emit_turn_event(turn_id, {"type": "state", "state": "executing"})

                    elif etype == "tool_call":
                        tool_name = str(raw.get("name") or "tool")
                        args = raw.get("arguments")
                        args_dict = args if isinstance(args, dict) else {}
                        tool_call_seq += 1
                        call_id = str(
                            raw.get("tool_call_id")
                            or raw.get("call_id")
                            or f"{turn_id}-c{tool_call_seq}"
                        )
                        pending_call_ids.setdefault(tool_name, []).append(call_id)
                        summary = _tool_spinner_label(tool_name, args_dict) or tool_name
                        self._emit_turn_event(
                            turn_id,
                            {
                                "type": "tool_call",
                                "callId": call_id,
                                "name": tool_name,
                                "summary": summary,
                            },
                        )

                    elif etype == "tool_result":
                        tool_name = str(raw.get("name") or "tool")
                        result_text = str(raw.get("result") or "")
                        ok, summary = _tool_result_summary(tool_name, result_text)
                        ids = pending_call_ids.get(tool_name) or []
                        explicit_id = raw.get("tool_call_id") or raw.get("call_id")
                        if explicit_id:
                            call_id = str(explicit_id)
                            if call_id in ids:
                                ids.remove(call_id)
                        else:
                            call_id = ids.pop(0) if ids else f"{turn_id}-c{tool_call_seq}"
                        self._emit_turn_event(
                            turn_id,
                            {
                                "type": "tool_result",
                                "callId": call_id,
                                "ok": ok,
                                "summary": summary,
                            },
                        )

                    elif etype == "text_chunk":
                        chunk = str(raw.get("content") or "")
                        if chunk:
                            streamed_any_text = True
                            self._emit_turn_event(turn_id, {"type": "text_delta", "text": chunk})

                    elif etype == "final_answer":
                        content = str(raw.get("content") or "")
                        if content and not streamed_any_text:
                            streamed_any_text = True
                            self._emit_turn_event(turn_id, {"type": "text_delta", "text": content})

                    elif etype == "blocked":
                        outcome = "blocked"
                        msg = str(raw.get("message") or "Action blocked by policy or user.")
                        self._emit_turn_event(turn_id, {"type": "error", "message": msg})

                    elif etype == "error":
                        outcome = "failed"
                        msg = str(raw.get("message") or "Engine error")
                        hint = _error_suggestion(msg)
                        err_event: dict[str, Any] = {"type": "error", "message": msg}
                        if hint:
                            err_event["hint"] = hint
                        self._emit_turn_event(turn_id, err_event)

                    update_history_from_event(next_history, raw)

            self._sessions[session_id] = next_history
        except asyncio.CancelledError:
            outcome = "cancelled"
        except Exception as exc:
            outcome = "failed"
            self._log(f"Turn {turn_id} failed: {exc}")
            self._emit_turn_event(
                turn_id,
                {"type": "error", "message": str(exc), "hint": _error_suggestion(str(exc))},
            )
        finally:
            self._emit_turn_event(turn_id, {"type": "done", "outcome": outcome})
            with self._pending_lock:
                self._cancelled_turns.discard(turn_id)
                if self._active_turn_id == turn_id:
                    self._active_turn_id = None
                    self._active_turn_session = None

    def _on_raw_line(self, raw_line: str) -> None:
        line = raw_line.strip()
        if not line:
            return
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            self._log(f"Ignoring non-JSON stdin line: {line[:120]}")
            return
        if not isinstance(msg, dict):
            return

        # Inbound response to an outbound engine->desktop request (e.g. approval/request)
        if "method" not in msg and "id" in msg:
            rpc_id = msg.get("id")
            with self._pending_lock:
                future = self._pending_outbound.pop(rpc_id, None)
            if future is not None and not future.done():
                if "error" in msg and msg["error"] is not None:
                    err = msg["error"]
                    future.set_exception(RuntimeError(str(err)))
                else:
                    future.set_result(msg.get("result"))
            return

        method = msg.get("method")
        if not isinstance(method, str):
            return
        req_id = msg.get("id")
        params = msg.get("params")
        params_dict = params if isinstance(params, dict) else {}

        if method in {"turn/cancel", "shutdown"}:
            # Built-in tools run on the event loop thread, so a pending
            # approval blocks the loop. Deny it here, on the reader thread,
            # so the cancel request scheduled below can actually run.
            self._abort_pending_approvals(
                str(params_dict.get("turnId") or "") if method == "turn/cancel" else None
            )

        loop = self._loop
        if loop is not None and not loop.is_closed():
            def _schedule() -> None:
                task = asyncio.create_task(self.handle_request(req_id, method, params_dict))
                self._inflight.add(task)
                task.add_done_callback(self._inflight.discard)

            loop.call_soon_threadsafe(_schedule)

    def _abort_pending_approvals(self, turn_id: Optional[str]) -> None:
        """Deny outstanding approvals for the active turn (or any turn when None).

        Only one turn runs at a time, so every pending outbound request belongs
        to it. A cancel for a stale or unknown turn id is ignored.
        """
        with self._pending_lock:
            active = self._active_turn_id
            if turn_id is not None and (not turn_id or turn_id != active):
                return
            if active:
                self._cancelled_turns.add(active)
            pending = list(self._pending_outbound.values())
            self._pending_outbound.clear()
        for future in pending:
            if not future.done():
                future.set_result({"decision": "deny"})

    def _reader_loop(self) -> None:
        try:
            for line in self._stdin:
                self._on_raw_line(line)
        except Exception as exc:
            self._log(f"stdin reader stopped: {exc}")
        finally:
            # Fail any pending approvals so worker calls don't hang on EOF
            with self._pending_lock:
                for fut in self._pending_outbound.values():
                    if not fut.done():
                        fut.set_result({"decision": "deny"})
                self._pending_outbound.clear()
            loop = self._loop
            if loop is not None and not loop.is_closed():
                loop.call_soon_threadsafe(self._shutdown_event.set)

    async def run_forever(self) -> int:
        self._loop = asyncio.get_running_loop()
        self._log(f"Started apsara serve --stdio (workspace={self.workspace}, model={self.model})")
        reader = threading.Thread(target=self._reader_loop, name="apsara-rpc-stdin", daemon=True)
        reader.start()
        await self._shutdown_event.wait()
        # Drain any in-flight request handlers queued right before EOF/shutdown
        if self._inflight:
            await asyncio.gather(*list(self._inflight), return_exceptions=True)
        if self._active_turn_task is not None and not self._active_turn_task.done():
            self._active_turn_task.cancel()
            try:
                await self._active_turn_task
            except asyncio.CancelledError:
                pass
        return 0


async def serve_stdio(args: Any, config: Any) -> int:
    """Entrypoint for `apsara serve --stdio`."""
    defaults = getattr(config, "defaults", config)
    options = resolve_runtime_options(args, defaults)
    server = StdioJsonRpcServer(
        workspace=options.workspace_root,
        model=options.model,
        options=options,
    )
    return await server.run_forever()
