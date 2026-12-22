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
import os
from pathlib import Path
import sys
import threading
import time
from typing import Any, Callable, Optional, TextIO

from apsara_cli import __version__
from apsara_cli.cli.history import (
    recover_interrupted_history,
    trim_history_for_request,
    update_history_from_event,
)
from apsara_cli.cli.options import resolve_runtime_options
from apsara_cli.engine.models import (
    MODEL_LEVELS,
    ModelEntry,
    lookup_model,
    model_availability,
    PROVIDER_NAMES,
    default_model_for_provider,
    model_price_label,
    provider_env_var,
    providers_in_order,
    resolve_model_id,
    selectable_models,
    validate_key_format,
)
from apsara_cli.engine.tools import agent_runtime_context
from apsara_cli.engine.turn_checkpoints import list_turn_checkpoints, restore_turn_checkpoint
from apsara_cli.shared.events import (
    _error_suggestion,
    _tool_result_summary,
    _tool_spinner_label,
)
from apsara_cli.shared.ui import action_allows_blanket_approval, describe_action

PROTOCOL_VERSION = 0
# "plan" is read-only. "chat" and "agent" both ask before changing anything.
TURN_MODES = ("chat", "plan", "agent")
MAX_APPROVAL_DETAIL_CHARS = 400_000
MAX_LISTED_CHECKPOINTS = 30
# Tools shorten these previews before asking for approval.
_PREVIEW_LIMITS = {"content_preview": 800, "source_preview": 1200}


def approval_detail(action: str, data: dict[str, Any]) -> tuple[str, str]:
    """Return the approval title and everything the user is being asked to allow.

    File changes show their complete diff. Anything shortened says so, so a
    partial preview can never be mistaken for the whole change.
    """
    title, preview, _diff_preview, diff_full, diff_editor, _path = describe_action(action, data)
    detail = diff_editor or diff_full
    if not detail and preview:
        detail = preview
        if any(
            data.get(key) == preview and len(preview) >= limit
            for key, limit in _PREVIEW_LIMITS.items()
        ):
            detail += "\n... [preview shortened; there is more content than shown here]"
    if not detail and data:
        detail = json.dumps(data, ensure_ascii=False, indent=2)
    detail = detail or ""
    if len(detail) > MAX_APPROVAL_DETAIL_CHARS:
        hidden = len(detail) - MAX_APPROVAL_DETAIL_CHARS
        detail = (
            f"[WARNING: {hidden} characters of this change are not shown]\n"
            + detail[:MAX_APPROVAL_DETAIL_CHARS]
        )
    return title, detail


def parse_client_history(raw: Any) -> list[dict[str, Any]]:
    """Validate the conversation text a client supplies to seed a session."""
    if not isinstance(raw, list):
        raise RpcError(-32602, "'history' must be a list of messages.")
    history: list[dict[str, Any]] = []
    for item in raw:
        if (
            not isinstance(item, dict)
            or item.get("role") not in {"user", "assistant"}
            or not isinstance(item.get("content"), str)
        ):
            raise RpcError(-32602, "'history' items need a user/assistant role and text content.")
        history.append({"role": item["role"], "content": item["content"]})
    return history


def list_client_models() -> list[dict[str, Any]]:
    """Usable models from most capable to local, with what each one still needs."""
    from apsara_cli.cli.auth import credentials_present_for_model
    from apsara_cli.engine.local_models import discover_ollama_models

    installed = discover_ollama_models()
    installed_ids = {entry.model_id for entry in installed or []}

    def describe(entry: ModelEntry) -> dict[str, Any]:
        available, note = model_availability(entry)
        if entry.tier == "local" and entry.model_id not in installed_ids:
            available = False
            pull = f"ollama pull {entry.model_id.split('/', 1)[1]}"
            note = f"Run `{pull}`" if installed is not None else "Ollama is not running on this computer"
        return {
            "id": entry.model_id,
            "label": entry.display_name,
            "provider": entry.provider,
            "free": entry.tier in {"free", "local"},
            "level": entry.level,
            "price": model_price_label(entry.model_id),
            "contextWindow": entry.context_window,
            "description": entry.notes,
            "keyReady": credentials_present_for_model(entry.model_id),
            "available": available,
            "note": note,
        }

    usable = [
        entry for entry in selectable_models()
        if entry.tier == "local" or model_availability(entry)[0]
    ]
    usable.sort(key=lambda entry: MODEL_LEVELS.index(entry.level))
    return [describe(entry) for entry in usable]


def describe_provider(provider: str) -> dict[str, Any]:
    """A provider's setup state. Never includes the key itself."""
    from apsara_cli.cli.auth import provider_key_source
    from apsara_cli.engine.local_models import discover_ollama_models

    env_var = provider_env_var(provider)
    source = provider_key_source(provider)
    return {
        "id": provider,
        "name": PROVIDER_NAMES.get(provider, provider),
        "envVar": env_var or "",
        "local": env_var is None,
        "ready": source is not None if env_var else discover_ollama_models() is not None,
        "source": source or "",
        "defaultModel": default_model_for_provider(provider) or "",
    }


def save_client_key(provider: str, raw_key: Any) -> dict[str, Any]:
    from apsara_cli.cli.auth import provider_key_source, save_provider_key

    env_var = _keyed_provider(provider)
    key = raw_key.strip() if isinstance(raw_key, str) else ""
    if not key or any(char.isspace() or not char.isprintable() for char in key):
        raise RpcError(-32602, "Enter the API key as one line without spaces.")
    if provider_key_source(provider) == "environment":
        raise RpcError(
            -32004,
            f"{PROVIDER_NAMES.get(provider, provider)} already gets its key from your shell or this project's .env "
            "file, which takes priority over a saved key. Change or remove it there first.",
        )
    looks_valid, hint = validate_key_format(env_var, key)
    save_provider_key(provider, api_key=key, default_model=default_model_for_provider(provider))
    os.environ[env_var] = key
    return {
        "provider": describe_provider(provider),
        "warning": "" if looks_valid else f"Saved, but it doesn't look like the usual format. {hint}",
    }


def remove_client_key(provider: str) -> dict[str, Any]:
    from apsara_cli.cli.auth import get_provider_key, remove_provider_key

    env_var = _keyed_provider(provider)
    stored = get_provider_key(provider)
    remove_provider_key(provider)
    if stored and os.environ.get(env_var) == stored:
        del os.environ[env_var]
    return {"provider": describe_provider(provider)}


def _keyed_provider(provider: str) -> str:
    env_var = provider_env_var(provider) if provider in providers_in_order() else None
    if env_var is None:
        raise RpcError(-32602, "Unknown provider, or one that needs no key.")
    return env_var


def describe_checkpoint(manifest: dict[str, Any]) -> dict[str, Any]:
    rollback = manifest.get("rollback") or {}
    changes = [str(item.get("path")) for item in manifest.get("changes") or []]
    undone = [*(rollback.get("restored") or []), *(rollback.get("removed") or [])]
    return {
        "turnId": str(manifest.get("id") or ""),
        "title": str(manifest.get("objective") or ""),
        "createdAt": str(manifest.get("created_at") or ""),
        "files": sorted(set([*changes, *undone])),
        "reverted": manifest.get("status") == "rolled_back",
    }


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

        title, detail = approval_detail(action, data)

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
                "modes": list(TURN_MODES),
            }

        if method == "providers/list":
            def describe_all() -> list[dict[str, Any]]:
                return [describe_provider(provider) for provider in providers_in_order()]

            return {"providers": await asyncio.to_thread(describe_all)}

        if method == "providers/setKey":
            return save_client_key(str(params.get("provider") or ""), params.get("key"))

        if method == "providers/removeKey":
            return remove_client_key(str(params.get("provider") or ""))

        if method == "models/list":
            return {"models": await asyncio.to_thread(list_client_models)}

        if method == "models/select":
            raw_id = str(params.get("id") or "").strip()
            if not raw_id:
                raise RpcError(-32602, "Missing required parameter 'id'.")
            entry = lookup_model(raw_id)
            if entry is not None:
                available, reason = model_availability(entry)
                if not available:
                    raise RpcError(-32602, reason)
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
            mode = params.get("mode") or "chat"
            if mode not in TURN_MODES:
                # Never guess: an unknown mode might have meant "don't edit".
                raise RpcError(-32602, f"Unknown mode. Use one of: {', '.join(TURN_MODES)}.")
            client_history = (
                parse_client_history(params["history"]) if params.get("history") is not None else None
            )
            if self._stream_runner is None:
                self._require_provider_key()
            if client_history is not None:
                self._sessions[session_id] = client_history

            self._turn_counter += 1
            turn_id = f"turn-{self._turn_counter}"
            self._active_turn_id = turn_id
            self._active_turn_session = session_id
            self._active_turn_task = asyncio.create_task(
                self._run_turn(
                    turn_id=turn_id, session_id=session_id, text=text, read_only=mode == "plan"
                )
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
            turn_id = str(params.get("turnId") or "").strip()
            if not turn_id:
                raise RpcError(-32602, "Missing required parameter 'turnId'.")
            if self._active_turn_task is not None and not self._active_turn_task.done():
                raise RpcError(-32002, "Stop the running turn before undoing one.")
            resolved_run_id = self._turn_to_run_id.get(turn_id, turn_id)
            try:
                res = restore_turn_checkpoint(self.workspace, resolved_run_id)
                rollback = res.get("rollback") or {}
                return {
                    "restored": list(rollback.get("restored") or []),
                    "removed": list(rollback.get("removed") or []),
                    "conflicts": list(rollback.get("conflicts") or []),
                }
            except FileNotFoundError as exc:
                raise RpcError(-32003, str(exc)) from exc

        if method == "checkpoints/list":
            manifests = await asyncio.to_thread(list_turn_checkpoints, self.workspace)
            described = [describe_checkpoint(m) for m in manifests if m.get("status") != "active"]
            return {
                "checkpoints": [item for item in described if item["files"]][:MAX_LISTED_CHECKPOINTS]
            }

        if method == "shutdown":
            if self._active_turn_task is not None and not self._active_turn_task.done():
                self._active_turn_task.cancel()
            self._shutdown_event.set()
            return {}

        raise RpcError(-32601, f"Method not found: {method}")

    async def _run_turn(
        self, *, turn_id: str, session_id: str, text: str, read_only: bool = False
    ) -> None:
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
                read_only=read_only or getattr(self.options, "read_only", False),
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
            # Keep the turn even when it was stopped or failed, so "continue"
            # works. Unanswered tool calls are removed: providers reject them.
            self._sessions[session_id] = recover_interrupted_history(next_history)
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
            self._log("Ignoring a non-JSON stdin line.")  # It could contain an API key.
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
