import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from io import StringIO
from types import SimpleNamespace

import pytest

from apsara_cli.cli import serve
from apsara_cli.engine import llm, local_models, models
from apsara_cli.engine.budget import TurnBudget
from apsara_cli.engine.model_capabilities import model_capabilities


@pytest.fixture(autouse=True)
def forget_local_models():
    yield
    models.register_local_models([])


@pytest.fixture
def ollama(monkeypatch):
    """A stand-in Ollama server with chat, tool-less, embedding and cloud models."""
    installed = {
        "qwen3.8:27b": (["completion", "tools", "thinking"], 262_144),
        "tiny:latest": (["completion", "tools"], 8_192),
        "chatty:1b": (["completion"], 8_192),
        "embedder:latest": (["embedding"], 2_048),
        "huge:cloud": (["completion", "tools"], 262_144),
    }

    class Handler(BaseHTTPRequestHandler):
        def _reply(self, payload):
            body = json.dumps(payload).encode()
            self.send_response(200)
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            self._reply({"models": [{"name": name} for name in installed]})

        def do_POST(self):
            name = json.loads(self.rfile.read(int(self.headers["content-length"])))["model"]
            capabilities, window = installed[name]
            self._reply({"capabilities": capabilities, "model_info": {"x.context_length": window}})

        def log_message(self, *_args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("OLLAMA_API_BASE", f"http://127.0.0.1:{server.server_port}")
    yield
    server.shutdown()
    server.server_close()


def test_every_level_has_a_usable_model():
    usable = {entry.level for entry in models.MODELS if models.model_availability(entry)[0]}
    assert usable == set(models.MODEL_LEVELS)


def test_client_list_runs_from_frontier_to_older_models(monkeypatch):
    monkeypatch.setattr(local_models, "discover_ollama_models", lambda: None)
    listed = serve.list_client_models()
    levels = [item["level"] for item in listed]
    assert levels == sorted(levels, key=models.MODEL_LEVELS.index)
    assert levels[0] == "frontier"
    assert "gemini/gemini-2.5-pro" not in {item["id"] for item in listed}
    local = next(item for item in listed if item["level"] == "local")
    assert local["available"] is False
    assert "not running" in local["note"]


def test_client_list_shows_what_is_installed(ollama):
    listed = {item["id"]: item for item in serve.list_client_models()}
    assert listed["ollama/qwen3.8:27b"]["available"] is True
    assert listed["ollama/tiny"]["available"] is True
    assert listed["ollama/tiny"]["free"] is True
    assert listed["ollama/chatty:1b"]["available"] is False
    assert "tool calling" in listed["ollama/chatty:1b"]["note"]
    assert listed["ollama/mimo-v2.6:9b"]["note"] == "Run `ollama pull mimo-v2.6:9b`"
    assert not any("embedder" in key or "cloud" in key for key in listed)


def test_stopped_ollama_is_reported_as_not_running(monkeypatch):
    monkeypatch.setenv("OLLAMA_API_BASE", "http://127.0.0.1:1")
    assert local_models.discover_ollama_models() is None


def test_local_models_use_real_tool_calls_and_enough_context(monkeypatch, ollama):
    local_models.discover_ollama_models()
    model, options = models.resolve_litellm_request("ollama/qwen3.8:27b")
    assert model == "ollama_chat/qwen3.8:27b"
    assert options["num_ctx"] == 65_536
    assert models.resolve_litellm_request("ollama/tiny")[1]["num_ctx"] == 8_192
    monkeypatch.setenv("APSARA_OLLAMA_CONTEXT", "16384")
    assert models.resolve_litellm_request("ollama/qwen3.8:27b")[1]["num_ctx"] == 16_384
    # Apsara's own budget has to match what Ollama was asked for.
    assert model_capabilities("ollama/qwen3.8:27b").context_window == 16_384


def test_provider_specific_routes():
    assert models.resolve_litellm_request("gpt-6.2-sol") == ("openai/responses/gpt-6.2-sol", {"store": False})
    assert models.resolve_litellm_request("deepseek/deepseek-flash")[1] == {"thinking": {"type": "disabled"}}
    assert models.lookup_model("sonnet").model_id == "anthropic/claude-sonnet-5-6"


def test_reasoning_models_get_more_output_within_the_turn_budget(monkeypatch):
    messages = [{"role": "user", "content": "hi"}]
    monkeypatch.setattr(llm, "current_budget", lambda: None)
    assert llm._stream_token_limit("sonnet", 4096, messages) == 16_384
    assert llm._stream_token_limit("sonnet", 128, messages) == 128
    assert llm._stream_token_limit("gpt-4o", 4096, messages) == 4096
    monkeypatch.setattr(llm, "current_budget", lambda: TurnBudget(step_limit=5, usage_limit=5_000))
    assert llm._stream_token_limit("sonnet", 4096, messages) == 4096


def test_doctor_checks_the_local_model(monkeypatch, ollama):
    from apsara_cli.cli.doctor import check_local_model

    assert check_local_model("ollama/tiny:latest").status == "pass"
    assert "ollama pull missing" in check_local_model("ollama/missing").detail
    monkeypatch.setenv("OLLAMA_API_BASE", "http://127.0.0.1:1")
    assert "not running" in check_local_model("ollama/tiny").detail


def test_retired_model_cannot_be_selected(tmp_path):
    server = serve.StdioJsonRpcServer(
        workspace=tmp_path, model="gpt-4o", options=SimpleNamespace(), stdout=StringIO(), stderr=StringIO(),
    )
    with pytest.raises(serve.RpcError, match="retired"):
        asyncio.run(server._dispatch_method("models/select", {"id": "gemini/gemini-2.5-pro"}))
    assert server.model == "gpt-4o"
