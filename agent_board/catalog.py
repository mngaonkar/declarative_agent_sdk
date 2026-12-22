"""
What a provider offers, for the create-agent form.

Two facts the form can fill in instead of leaving to memory: where a provider's
API lives, and which models that endpoint serves. The second is read live from
``GET {endpoint}/models`` — the OpenAI-compatible listing, which OpenAI and
vLLM both answer — so the list is never a stale copy baked into the board.

Only OpenAI-compatible endpoints are listed. The lean runtime talks
chat-completions to every provider, but adk and deepagent route google and
anthropic through their own clients, where a guessed endpoint would be wrong.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import time
from typing import Any, Dict, List

import httpx

DEFAULT_TIMEOUT = 8.0

# Where a provider's API lives when the form leaves the endpoint blank. Kept to
# the one the SDK itself defaults to (agents/lean/agent.py), so filling it in
# changes nothing about where the agent connects — it only makes it visible.
PROVIDER_ENDPOINTS: Dict[str, str] = {
    "openai": "https://api.openai.com/v1",
}

# Providers whose endpoint answers the OpenAI-compatible /models listing.
LISTABLE = frozenset({"openai", "vllm"})

# OpenAI's listing mixes in models no chat agent can use. Matched on the id,
# which is all the listing gives.
_NOT_CHAT = re.compile(
    r"embedding|whisper|tts|dall-e|davinci|babbage|moderation|transcribe|"
    r"realtime|audio|image|search|computer-use|codex-mini|sora",
    re.IGNORECASE,
)

# The key the board may hold itself, per provider, when the form has none.
_KEY_ENV = {"openai": "OPENAI_API_KEY", "vllm": "OPENAI_API_KEY"}


def defaults() -> Dict[str, Any]:
    """Static part, shipped with /api/state so the form needs no round trip."""
    return {"endpoints": dict(PROVIDER_ENDPOINTS), "listable": sorted(LISTABLE)}


async def list_models(
    provider: str,
    endpoint: str = "",
    api_key: str = "",
    timeout: float = DEFAULT_TIMEOUT,
    transport: httpx.AsyncBaseTransport | None = None,
) -> Dict[str, Any]:
    """
    Ask an endpoint which models it serves.

    Failures are results, not exceptions: the form shows the reason next to
    the field and the model can still be typed by hand.
    """
    provider = (provider or "").strip().lower()
    if provider not in LISTABLE:
        return {"ok": False, "models": [],
                "error": f"model listing is not available for {provider or 'this provider'}"}
    root = (endpoint or PROVIDER_ENDPOINTS.get(provider, "")).strip().rstrip("/")
    if not root:
        return {"ok": False, "models": [], "error": "enter the endpoint to list its models"}
    key = (api_key or os.environ.get(_KEY_ENV.get(provider, ""), "")).strip()
    if provider == "openai" and not key:
        return {"ok": False, "models": [], "endpoint": root,
                "error": "enter an API key to list models (or set OPENAI_API_KEY "
                         "where the board runs)"}

    headers = {"Authorization": f"Bearer {key}"} if key else {}
    try:
        async with httpx.AsyncClient(transport=transport) as client:
            response = await client.get(f"{root}/models", headers=headers, timeout=timeout)
    except Exception as exc:      # noqa: BLE001 — unreachable is a result
        return {"ok": False, "models": [], "endpoint": root,
                "error": f"could not reach {root}: {type(exc).__name__}"}
    if response.status_code in (401, 403):
        return {"ok": False, "models": [], "endpoint": root,
                "error": "the endpoint rejected the API key"}
    if response.status_code != 200:
        return {"ok": False, "models": [], "endpoint": root,
                "error": f"{root}/models answered {response.status_code}"}
    try:
        data = response.json().get("data") or []
    except Exception:             # noqa: BLE001
        return {"ok": False, "models": [], "endpoint": root,
                "error": "the endpoint's model list was not JSON"}

    ids = [str(item.get("id")) for item in data if isinstance(item, dict) and item.get("id")]
    return {"ok": True, "models": chat_models(provider, ids), "endpoint": root, "error": ""}


def chat_models(provider: str, ids: List[str]) -> List[str]:
    """Sorted, de-duplicated, and for OpenAI without the non-chat models."""
    unique = sorted({str(i) for i in ids if i})
    if (provider or "").lower() == "openai":
        unique = [i for i in unique if not _NOT_CHAT.search(i)]
    return unique


# --- model entries (AC-CATALOG-3) ------------------------------------------
#
# A model entry's Test button and model picker. With an endpoint, any provider
# is asked the OpenAI-compatible way (vLLM, OpenAI, and Google's or
# Anthropic's OpenAI-compatible URLs). Without one, Google and Anthropic are
# asked through their own model listings, with their own auth headers.

NATIVE_LISTINGS: Dict[str, Dict[str, Any]] = {
    "google": {"url": "https://generativelanguage.googleapis.com/v1beta/models?pageSize=1000",
               "header": "x-goog-api-key"},
    "anthropic": {"url": "https://api.anthropic.com/v1/models?limit=1000",
                  "header": "x-api-key", "extra": {"anthropic-version": "2023-06-01"}},
}


async def list_entry_models(
    provider: str,
    endpoint: str,
    api_key: str,
    timeout: float = DEFAULT_TIMEOUT,
    transport: httpx.AsyncBaseTransport | None = None,
) -> Dict[str, Any]:
    """The models a model entry's endpoint serves, asked from the board."""
    provider = (provider or "").strip().lower()
    if endpoint or provider not in NATIVE_LISTINGS:
        if provider in ("google", "anthropic"):
            # list_models only knows openai/vllm; the URL is OpenAI-compatible.
            return await list_models("vllm", endpoint, api_key, timeout, transport)
        return await list_models(provider, endpoint, api_key, timeout, transport)

    spec = NATIVE_LISTINGS[provider]
    if not api_key:
        return {"ok": False, "models": [], "endpoint": spec["url"],
                "error": "enter the API key to list this provider's models"}
    headers = {spec["header"]: api_key, **spec.get("extra", {})}
    try:
        async with httpx.AsyncClient(transport=transport) as client:
            response = await client.get(spec["url"], headers=headers, timeout=timeout)
    except Exception as exc:      # noqa: BLE001 — unreachable is a result
        return {"ok": False, "models": [], "endpoint": spec["url"],
                "error": f"could not reach {provider}: {type(exc).__name__}"}
    if response.status_code in (400, 401, 403):
        return {"ok": False, "models": [], "endpoint": spec["url"],
                "error": f"{provider} rejected the API key"}
    if response.status_code != 200:
        return {"ok": False, "models": [], "endpoint": spec["url"],
                "error": f"{provider}'s model list answered {response.status_code}"}
    try:
        data = response.json()
    except Exception:             # noqa: BLE001
        return {"ok": False, "models": [], "endpoint": spec["url"],
                "error": "the model list was not JSON"}
    if provider == "google":
        ids = [str(m.get("name", "")).removeprefix("models/")
               for m in data.get("models") or []
               if "generateContent" in (m.get("supportedGenerationMethods") or [])]
    else:
        ids = [str(m.get("id")) for m in data.get("data") or [] if m.get("id")]
    return {"ok": True, "models": chat_models(provider, ids), "endpoint": spec["url"],
            "error": ""}


INFER_PROMPT = "Reply with one short sentence: which model are you?"
NATIVE_INFERENCE: Dict[str, str] = {
    "google": ("https://generativelanguage.googleapis.com/v1beta/models/{model}"
               ":streamGenerateContent?alt=sse"),
    "anthropic": "https://api.anthropic.com/v1/messages",
}


def _error_text(response: httpx.Response) -> str:
    """The provider's own reason, short enough for a form note."""
    try:
        data = response.json()
        error = data.get("error") if isinstance(data, dict) else None
        if isinstance(error, dict):
            text = error.get("message") or json.dumps(error)
        elif isinstance(data, list) and data and isinstance(data[0], dict):
            text = str((data[0].get("error") or {}).get("message") or data[0])
        else:
            text = str(error or data.get("detail") or data.get("message") or data)
    except Exception:             # noqa: BLE001
        text = response.text
    text = " ".join(str(text).split())
    return text[:300] + ("…" if len(text) > 300 else "")


MAX_TURNS = 100
TEST_TIMEOUT = 120.0     # seconds a test conversation waits for a reply
MAX_CHARS = 200_000


def chat_messages(raw: Any) -> List[Dict[str, str]]:
    """
    A test conversation from the page: user/assistant turns of text, ending
    with the user's. Nothing given is the one default prompt. Raises
    ValueError with a message for the page.
    """
    if not raw:
        return [{"role": "user", "content": INFER_PROMPT}]
    if not isinstance(raw, list) or len(raw) > MAX_TURNS:
        raise ValueError(f"the conversation must be a list of at most {MAX_TURNS} messages")
    messages: List[Dict[str, str]] = []
    for item in raw:
        role = str((item or {}).get("role") or "") if isinstance(item, dict) else ""
        content = str(item.get("content") or "") if isinstance(item, dict) else ""
        if role not in ("user", "assistant") or not content.strip():
            raise ValueError("each message needs a role (user or assistant) and text")
        messages.append({"role": role, "content": content})
    if messages[-1]["role"] != "user":
        raise ValueError("the conversation must end with your message")
    if sum(len(m["content"]) for m in messages) > MAX_CHARS:
        raise ValueError("the conversation is too long — start a new one")
    return messages


def _stream_piece(provider: str, native: bool, event: Dict[str, Any], usage: Dict[str, Any]
                  ) -> tuple[str, bool]:
    """
    One streamed event: the reply text it adds, and whether it carried any
    output at all (text or thinking, for the time to the first token). Token
    counts it reports are recorded in ``usage``.
    """
    text, produced = "", False
    if native and provider == "google":
        for candidate in event.get("candidates") or []:
            for part in (candidate.get("content") or {}).get("parts") or []:
                if part.get("text"):
                    produced = True
                    if not part.get("thought"):
                        text += part["text"]
        meta = event.get("usageMetadata") or {}
        if meta.get("promptTokenCount") is not None:
            usage["in"] = meta["promptTokenCount"]
        if meta.get("candidatesTokenCount") is not None:
            usage["out"] = meta["candidatesTokenCount"] + (meta.get("thoughtsTokenCount") or 0)
    elif native:
        kind = event.get("type")
        if kind == "message_start":
            usage["in"] = ((event.get("message") or {}).get("usage") or {}).get("input_tokens")
        elif kind == "content_block_delta":
            delta = event.get("delta") or {}
            if delta.get("type") == "text_delta":
                text = delta.get("text") or ""
            produced = bool(text or delta.get("thinking"))
        elif kind == "message_delta":
            out = (event.get("usage") or {}).get("output_tokens")
            if out is not None:
                usage["out"] = out
        elif kind == "error":
            raise RuntimeError((event.get("error") or {}).get("message") or "stream error")
    else:
        if isinstance(event.get("error"), dict):
            raise RuntimeError(event["error"].get("message") or "stream error")
        for choice in event.get("choices") or []:
            delta = choice.get("delta") or {}
            content = delta.get("content")
            if isinstance(content, list):
                content = "".join(p.get("text", "") for p in content if isinstance(p, dict))
            text += content or ""
            produced = produced or bool(content or delta.get("reasoning_content")
                                        or delta.get("reasoning"))
        counts = event.get("usage") or {}
        if counts.get("prompt_tokens") is not None:
            usage["in"] = counts["prompt_tokens"]
        if counts.get("completion_tokens") is not None:
            usage["out"] = counts["completion_tokens"]
    return text, produced


async def infer_entry(
    provider: str,
    endpoint: str,
    api_key: str,
    model: str,
    timeout: float = TEST_TIMEOUT,
    transport: httpx.AsyncBaseTransport | None = None,
    messages: List[Dict[str, str]] | None = None,
) -> Dict[str, Any]:
    """
    Send a conversation (one short prompt by default) to a model entry, from
    the board, the way its provider is called: Google and Anthropic natively
    unless an endpoint is set, everything else OpenAI-compatible
    (/chat/completions). The reply is streamed, to time it.

    Failures are results: {"ok": False, "error": ...}. On success the reply
    text and how it went: total time, the time to the first token (thinking
    counts), output tokens per second after it, and the token counts the
    provider reported — estimated from the stream when it reports none
    (``tokens_estimated``).
    """
    provider = (provider or "").strip().lower()
    model = (model or "").strip()
    if not model:
        return {"ok": False, "error": "enter the model ID first"}
    messages = messages or chat_messages(None)
    key = (api_key or "").strip()
    native = provider in NATIVE_INFERENCE and not endpoint
    if native:
        url = NATIVE_INFERENCE[provider].format(model=model)
        if not key:
            return {"ok": False, "endpoint": url, "error": f"enter the API key to call {provider}"}
        if provider == "google":
            headers = {"x-goog-api-key": key}
            body: Dict[str, Any] = {"contents": [
                {"role": "model" if m["role"] == "assistant" else "user",
                 "parts": [{"text": m["content"]}]} for m in messages]}
        else:
            headers = {"x-api-key": key, "anthropic-version": "2023-06-01"}
            body = {"model": model, "max_tokens": 4096, "messages": messages, "stream": True}
    else:
        root = (endpoint or PROVIDER_ENDPOINTS.get(provider, "")).strip().rstrip("/")
        if not root:
            return {"ok": False, "error": "enter the endpoint to call the model"}
        url = f"{root}/chat/completions"
        key = key or os.environ.get(_KEY_ENV.get(provider, ""), "").strip()
        if provider == "openai" and not endpoint and not key:
            return {"ok": False, "endpoint": url, "error": "enter the API key to call openai"}
        headers = {"Authorization": f"Bearer {key}"} if key else {}
        body = {"model": model, "messages": messages, "stream": True,
                "stream_options": {"include_usage": True}}
    shown = url.split("?")[0]

    started = time.monotonic()
    first: float | None = None
    pieces: List[str] = []
    chunks = 0
    usage: Dict[str, Any] = {}
    since = lambda: int((time.monotonic() - started) * 1000)  # noqa: E731

    async def run() -> Dict[str, Any] | None:
        nonlocal first, chunks
        async with httpx.AsyncClient(transport=transport) as client:
            response = await client.send(
                client.build_request("POST", url, headers=headers, json=body, timeout=timeout),
                stream=True)
            if response.status_code in (400, 422) and "stream_options" in body:
                # An older OpenAI-compatible server that does not know it: ask
                # again without; token counts are then estimated.
                await response.aread()
                await response.aclose()
                body.pop("stream_options")
                response = await client.send(
                    client.build_request("POST", url, headers=headers, json=body,
                                         timeout=timeout), stream=True)
            try:
                if response.status_code != 200:
                    await response.aread()
                    return {"ok": False, "endpoint": shown, "elapsed_ms": since(),
                            "error": f"HTTP {response.status_code}: {_error_text(response)}"}
                async for line in response.aiter_lines():
                    line = line.strip()
                    if not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if not data or data == "[DONE]":
                        continue
                    try:
                        event = json.loads(data)
                    except ValueError:
                        continue
                    if not isinstance(event, dict):
                        continue
                    text, produced = _stream_piece(provider, native, event, usage)
                    if produced:
                        chunks += 1
                        if first is None:
                            first = time.monotonic()
                    pieces.append(text)
            finally:
                await response.aclose()
        return None

    try:
        failed = await asyncio.wait_for(run(), timeout=timeout)
    except (httpx.TimeoutException, asyncio.TimeoutError):
        return {"ok": False, "endpoint": shown, "error": f"no answer within {timeout:g}s"}
    except RuntimeError as exc:
        return {"ok": False, "endpoint": shown, "elapsed_ms": since(),
                "error": f"the model stopped: {exc}"}
    except Exception as exc:      # noqa: BLE001 — unreachable is a result
        return {"ok": False, "endpoint": shown,
                "error": f"could not reach {shown}: {type(exc).__name__}"}
    if failed:
        return failed

    elapsed = time.monotonic() - started
    reply = "".join(pieces).strip()
    tokens_out, estimated = usage.get("out"), False
    if tokens_out is None and chunks:
        # Most servers send about one token per event.
        tokens_out, estimated = chunks, True
    ttft = (first - started) if first is not None else None
    speed = None
    if ttft is not None and tokens_out and tokens_out > 1 and elapsed - ttft > 0.001:
        speed = round((tokens_out - 1) / (elapsed - ttft), 1)
    return {"ok": True, "endpoint": shown, "elapsed_ms": int(elapsed * 1000),
            "ttft_ms": int(ttft * 1000) if ttft is not None else None,
            "tokens_per_s": speed, "reply": reply,
            "tokens_in": usage.get("in"), "tokens_out": tokens_out,
            "tokens_estimated": estimated,
            "error": "" if reply else "the model answered with no text"}
