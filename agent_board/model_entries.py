"""
Model entries: a model endpoint configured once and referred to by agents
(AC-MODELS-*).

An entry is provider + model + endpoint + key + a few call settings. An agent
that uses one gets those written into its own agent.yaml and .env, so it
still runs on its own; the board rewrites them whenever the entry changes.
"""

from __future__ import annotations

import re
from typing import Any, Dict, Optional

PROVIDERS = ("openai", "google", "anthropic", "vllm")

# The agent.yaml properties an entry owns (agent_board/config.py keys). An
# agent on an entry has these from the entry and nowhere else.
MANAGED = ("provider", "model", "endpoint.url", "temperature", "max_tokens",
           "request_timeout")

OPTIONS = {
    # name: (type, minimum, maximum)
    "temperature": (float, 0.0, 2.0),
    "max_tokens": (int, 1, 1_000_000),
    "request_timeout": (float, 1.0, 86_400.0),
}

_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


def check_key(api_key: str) -> str:
    """The same rule as an agent's own key: one token, nothing a shell reads."""
    key = (api_key or "").strip()
    if key and (any(ch.isspace() for ch in key) or any(c in key for c in "'\"\\$`")):
        raise ValueError("the API key must be a single token without spaces, quotes, "
                         "'$', '`' or backslashes")
    return key


def clean(payload: Dict[str, Any]) -> Dict[str, Any]:
    """
    A checked entry from form input: name, provider, model, endpoint, options.
    Raises ValueError with a message for the form.
    """
    name = str(payload.get("name") or "").strip()
    if not _NAME.match(name):
        raise ValueError("a model entry's name is 1–64 letters, digits, '.', '-' or '_', "
                         "starting with a letter or digit")
    provider = str(payload.get("provider") or "").strip().lower()
    if provider not in PROVIDERS:
        raise ValueError(f"provider must be one of {', '.join(PROVIDERS)}")
    model = str(payload.get("model") or "").strip()
    if not model or any(ch.isspace() for ch in model):
        raise ValueError("enter the model ID, e.g. gpt-5.1 or gemini-2.5-pro")
    endpoint = str(payload.get("endpoint") or "").strip().rstrip("/")
    if endpoint and not re.match(r"^https?://[^\s]+$", endpoint):
        raise ValueError("the endpoint must be an http:// or https:// URL")
    if provider == "vllm" and not endpoint:
        raise ValueError("a vllm entry needs its endpoint URL, e.g. http://10.0.0.147:8000/v1")

    raw = payload.get("options") if isinstance(payload.get("options"), dict) else {}
    options: Dict[str, Any] = {}
    for key, (kind, low, high) in OPTIONS.items():
        value = raw.get(key)
        if value is None or str(value).strip() == "":
            continue
        try:
            number = kind(float(value)) if kind is int else kind(value)
        except (TypeError, ValueError):
            raise ValueError(f"{key} must be a number") from None
        if not low <= number <= high:
            raise ValueError(f"{key} must be between {low:g} and {high:g}")
        options[key] = number
    return {"name": name, "provider": provider, "model": model,
            "endpoint": endpoint, "options": options}


def properties(entry: Dict[str, Any]) -> Dict[str, Any]:
    """
    What the entry sets in an agent's agent.yaml, as config.merge() updates.

    Every managed key is listed: one the entry leaves empty is removed from the
    agent (merge drops an empty value), so the entry is the whole truth.
    """
    options = entry.get("options") or {}
    return {
        "provider": entry["provider"],
        "model": entry["model"],
        "endpoint.url": entry.get("endpoint") or "",
        "temperature": options.get("temperature", ""),
        "max_tokens": options.get("max_tokens", ""),
        "request_timeout": options.get("request_timeout", ""),
    }


def from_agent_yaml(data: Dict[str, Any], record: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """
    The entry an existing agent's config amounts to, for "Import from agents".
    None when it has no provider and model to import.
    """
    provider = str(data.get("provider") or record.get("provider") or "").strip().lower()
    model = str(data.get("model") or record.get("model") or "").strip()
    if provider not in PROVIDERS or not model:
        return None
    endpoint_block = data.get("endpoint") if isinstance(data.get("endpoint"), dict) else {}
    options = {}
    for key in OPTIONS:
        value = endpoint_block.get(key if key != "request_timeout" else "timeout")
        if value is None:
            value = data.get(key)
        if value is not None and str(value).strip() != "":
            options[key] = value
    return {
        "provider": provider,
        "model": model,
        "endpoint": str(endpoint_block.get("url") or "").strip().rstrip("/"),
        "options": options,
    }


def import_name(entry: Dict[str, Any], taken: set) -> str:
    """A readable unused name: the model ID, then -2, -3… if taken."""
    base = re.sub(r"[^A-Za-z0-9._-]+", "-", entry["model"]).strip("-._")[:56] or "model"
    if not base[0].isalnum():
        base = "m" + base
    name, n = base, 2
    while name in taken:
        name, n = f"{base}-{n}", n + 1
    return name
