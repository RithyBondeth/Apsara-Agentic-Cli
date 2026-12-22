"""Models installed in Ollama on the user's own machine."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from typing import Any, Optional

import httpx

from apsara_cli.engine.models import ModelEntry, ollama_api_base, register_local_models

MAX_LOCAL_MODELS = 30


def installed_name(name: str) -> str:
    """Ollama treats `llama3.2` and `llama3.2:latest` as the same model."""
    return name.removesuffix(":latest")


def _describe(client: httpx.Client, name: str) -> Optional[ModelEntry]:
    details: dict[str, Any] = {}
    try:
        response = client.post("/api/show", json={"model": name})
        response.raise_for_status()
        payload = response.json()
        details = payload if isinstance(payload, dict) else {}
    except (httpx.HTTPError, ValueError):
        pass
    capabilities = details.get("capabilities")
    if isinstance(capabilities, list) and "completion" not in capabilities:
        return None  # Embedding-only models cannot chat.
    window = next(
        (
            value
            for key, value in (details.get("model_info") or {}).items()
            if key.endswith(".context_length") and isinstance(value, int) and value > 0
        ),
        32_768,
    )
    short = installed_name(name)
    return ModelEntry(
        model_id=f"ollama/{short}",
        display_name=short,
        provider="ollama",
        tier="local",
        context_window=window,
        env_var=None,
        notes="Installed on this computer",
        supports_tools="tools" in capabilities if isinstance(capabilities, list) else True,
        level="local",
        thinks="thinking" in capabilities if isinstance(capabilities, list) else False,
    )


def discover_ollama_models(timeout: float = 1.5) -> Optional[list[ModelEntry]]:
    """Return installed models, or None when Ollama is not running."""
    try:
        with httpx.Client(base_url=ollama_api_base(), timeout=timeout, trust_env=False) as client:
            response = client.get("/api/tags")
            response.raise_for_status()
            tags = response.json().get("models") or []
            # Cloud models are listed too, but they leave the machine and may be billed.
            names = [
                str(tag["name"])
                for tag in tags
                if tag.get("name")
                and not tag.get("remote_host")
                and not str(tag["name"]).endswith("cloud")
            ][:MAX_LOCAL_MODELS]
            with ThreadPoolExecutor(max_workers=6) as pool:
                entries = [entry for entry in pool.map(lambda name: _describe(client, name), names) if entry]
    except (httpx.HTTPError, httpx.InvalidURL, ValueError, AttributeError, TypeError, KeyError):
        return None
    register_local_models(entries)
    return entries
