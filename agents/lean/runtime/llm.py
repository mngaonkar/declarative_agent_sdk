"""OpenAI-compatible chat completions client for the lean runtime."""

from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional

from declarative_agent_sdk.core.agent_logging import get_logger

logger = get_logger(__name__)


class LLMError(Exception):
    pass


class MalformedToolCall(LLMError):
    """
    The model's tool call could not be parsed back by the server.

    Its own type so the loop can recover — nothing ran and nothing was added
    to the conversation, so the model can simply be asked to redo it in
    smaller pieces. ``chars`` is roughly where the JSON broke, when known.
    """

    def __init__(self, message: str, chars: Optional[int] = None) -> None:
        super().__init__(message)
        self.chars = chars


# One model call, not one turn: a turn may make several. 120s was too short for
# a local server asked for anything long — a 27B model writing a document hits
# it every time, and the loop surfaces that as "the agent could not complete
# this request" with the real cause only in the log.
DEFAULT_REQUEST_TIMEOUT = 300.0

# llama.cpp parses tool calls out of the model's own text. When the model is
# asked for a whole document as one escaped JSON string and loses track of the
# escaping part-way, the server cannot read the call back and answers 500.
# Nothing is misconfigured when this happens: the generation ran to length and
# the model simply fumbled a quote.
_MALFORMED_TOOL_CALL = (
    "failed to parse tool call arguments",
    "parse error at line",
)


# A name lookup or connection that fails is retried after these pauses before
# the turn is given up (LEAN-LLM-8). The failures seen were a resolver that
# stopped answering for 10-15 s; a single blip ended the whole turn.
NETWORK_RETRY_DELAYS = (2.0, 5.0)
_sleep = time.sleep                     # replaced in tests


# Asking the server its context size happens once, before the first request;
# it must not hold that request up for long when the server does not answer.
CONTEXT_PROBE_TIMEOUT = 5.0


def _positive_int(value: Any) -> Optional[int]:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def _is_malformed_tool_call(detail: str) -> bool:
    lowered = (detail or "").lower()
    return all(marker in lowered for marker in _MALFORMED_TOOL_CALL)


def _malformed_tool_call_chars(detail: str) -> Optional[int]:
    column = re.search(r"column (\d+)", detail or "")
    return int(column.group(1)) if column else None


def _malformed_tool_call_message(detail: str) -> str:
    """Say what broke and what to do, rather than forwarding server JSON."""
    chars = _malformed_tool_call_chars(detail)
    where = f"after about {chars:,} characters" if chars else "part-way through"
    return (
        f"the model's tool call was malformed: it broke the JSON string {where}, "
        f"so the server could not read the call back. A quantized model asked "
        f"for a whole document in one tool call commonly loses track of the "
        f"escaping — have the agent write smaller sections (a few KB per "
        f"write_file call, the rest with append=true), revise files with "
        f"edit_file, and save shared files with write_link rather than "
        f"retyping them. Set retry_malformed_tool_calls to try again on this "
        f"error, bearing in mind a retry costs another full generation."
    )


class LeanLLMClient:
    """Minimal chat-completions client (no streaming required for tool loop)."""

    def __init__(
        self,
        *,
        model: str,
        api_key: Optional[str] = None,
        base_url: str = "https://api.openai.com/v1",
        temperature: Optional[float] = 0.7,
        max_tokens: Optional[int] = 4096,
        timeout: float = DEFAULT_REQUEST_TIMEOUT,
        retry_malformed_tool_calls: int = 0,
    ) -> None:
        self.model = model
        self.api_key = api_key or os.environ.get("OPENAI_API_KEY", "")
        self.base_url = base_url.rstrip("/")
        self.temperature = temperature
        self.max_tokens = max_tokens
        self.timeout = timeout
        # Off by default: a retry is another full-length generation, which on a
        # local model is minutes. Opt in where losing the turn costs more.
        self.retry_malformed_tool_calls = retry_malformed_tool_calls
        self._token_key = "max_tokens"
        self._send_temperature = temperature is not None
        # Gemini's OpenAI-compatible API leaves its thoughts out unless asked;
        # asked, it returns them in <thought> tags, which the loop shows and
        # keeps out of the history (THINK-1).
        self._ask_thoughts = "generativelanguage.googleapis.com" in self.base_url
        # The server's own count of the last request's prompt, from `usage`.
        # The loop divides what it sent by this to learn how many characters
        # a token is for this model and this chat template (LEAN-LOOP-15).
        self.last_prompt_tokens: Optional[int] = None

    def _payload(
        self, messages: List[Dict[str, Any]], tools: Optional[List[Dict[str, Any]]]
    ) -> Dict[str, Any]:
        payload: Dict[str, Any] = {"model": self.model, "messages": messages}
        if self.max_tokens is not None:
            payload[self._token_key] = self.max_tokens
        if self._send_temperature and self.temperature is not None:
            payload["temperature"] = self.temperature
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"
        if self._ask_thoughts:
            payload["extra_body"] = {"google": {"thinking_config": {"include_thoughts": True}}}
        return payload

    def discover_context_window(self) -> Optional[int]:
        """
        The context size the server was started with, in tokens, or None.

        Asked of the server rather than configured, because it is a property
        of how the server was launched (`--ctx-size`, `--max-model-len`), and
        a copy in agent.yaml goes stale the day someone restarts the server
        with a different one.

        - vLLM: `GET <base>/models` lists the model with `max_model_len`.
        - llama.cpp: `GET <root>/props` has
          `default_generation_settings.n_ctx`, the size of one slot. Its
          `/v1/models` reports only the size the model was *trained* with,
          which is not the limit a request is refused at.

        Hosted APIs answer neither; they get None, and only `history_limit`
        bounds their history unless `context_window` is set.
        """
        headers = {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}

        def get(url: str) -> Optional[Dict[str, Any]]:
            req = urllib.request.Request(url, headers=headers, method="GET")
            try:
                with urllib.request.urlopen(req, timeout=CONTEXT_PROBE_TIMEOUT) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
            except Exception as exc:     # any failure only means "not known"
                logger.debug(f"[llm] context probe {url}: {exc}")
                return None
            return data if isinstance(data, dict) else None

        models = get(f"{self.base_url}/models") or {}
        entries = [m for m in models.get("data") or [] if isinstance(m, dict)]
        named = [m for m in entries if m.get("id") == self.model] or entries
        for entry in named:
            size = _positive_int(entry.get("max_model_len"))
            if size:
                return size

        root = re.sub(r"/v1$", "", self.base_url)
        props = get(f"{root}/props") or {}
        settings = props.get("default_generation_settings") or {}
        return _positive_int(settings.get("n_ctx")) or _positive_int(props.get("n_ctx"))

    def _network_pause(self, delays: List[float], exc: BaseException) -> None:
        delay = delays.pop(0)
        logger.warning(
            f"[llm] {self.base_url} unreachable ({exc}); retrying in {delay:g}s "
            f"({len(delays)} more after this)")
        _sleep(delay)

    def _adapt(self, detail: str) -> bool:
        if "max_completion_tokens" in detail and self._token_key == "max_tokens":
            self._token_key = "max_completion_tokens"
            logger.info(f"[llm] switching to max_completion_tokens for {self.model}")
            return True
        if self._ask_thoughts and ("extra_body" in detail or "thinking" in detail
                                   or "include_thoughts" in detail):
            self._ask_thoughts = False
            logger.info(f"[llm] {self.model} rejects include_thoughts; not asking for them")
            return True
        if "'temperature'" in detail and self._send_temperature:
            self._send_temperature = False
            logger.info(f"[llm] {self.model} rejects custom temperature; using default")
            return True
        return False

    def chat(
        self,
        messages: List[Dict[str, Any]],
        tools: Optional[List[Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        """One completion round. Returns the assistant message dict."""
        self.last_prompt_tokens = None      # a failed call must not leave a stale count
        if not self.api_key:
            raise LLMError(
                "no API key configured — set OPENAI_API_KEY or pass api_key="
            )

        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        url = f"{self.base_url}/chat/completions"

        last_detail = ""
        tool_call_retries = int(self.retry_malformed_tool_calls or 0)
        network_retries = list(NETWORK_RETRY_DELAYS)
        for _ in range(3 + tool_call_retries + len(network_retries)):
            body = json.dumps(self._payload(messages, tools)).encode("utf-8")
            req = urllib.request.Request(url, data=body, headers=headers, method="POST")
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    raw = resp.read().decode("utf-8")
                    data = json.loads(raw)
            except urllib.error.HTTPError as exc:
                detail = exc.read().decode("utf-8", errors="replace")[:800]
                last_detail = detail
                if exc.code == 400 and self._adapt(detail):
                    continue
                if _is_malformed_tool_call(detail):
                    if tool_call_retries > 0:
                        tool_call_retries -= 1
                        logger.warning(
                            "[llm] malformed tool call from the model; retrying "
                            f"({tool_call_retries} left after this)"
                        )
                        continue
                    raise MalformedToolCall(
                        _malformed_tool_call_message(detail),
                        chars=_malformed_tool_call_chars(detail),
                    ) from exc
                raise LLMError(f"HTTP {exc.code} from API: {detail}") from exc
            except TimeoutError as exc:
                # Deliberately not retried: a timeout has already cost the full
                # budget, and three attempts would spend it three times before
                # the caller hears anything.
                #
                # Raised as LLMError so the loop ends the turn with a readable
                # error event. A bare TimeoutError escaped the generator and
                # killed the whole turn, losing both the reason and whatever
                # the agent had already produced.
                raise LLMError(
                    f"the model call timed out after {self.timeout:g}s. A local "
                    f"server that unloads the model between requests pays that "
                    f"reload on every call — raise request_timeout (or "
                    f"endpoint.timeout) in agent.yaml, or keep the model "
                    f"resident."
                ) from exc
            except urllib.error.URLError as exc:
                reason = getattr(exc, "reason", exc)
                if isinstance(reason, TimeoutError):
                    # Not retried, like a read timeout: it already cost the wait.
                    raise LLMError(
                        f"could not reach {self.base_url} within "
                        f"{self.timeout:g}s (connection timed out)"
                    ) from exc
                last_detail = f"network error talking to {self.base_url}: {exc}"
                if network_retries:
                    self._network_pause(network_retries, exc)
                    continue
                raise LLMError(last_detail) from exc
            except ConnectionError as exc:
                # A dropped connection (reset, closed without a reply) arrives
                # as itself rather than as URLError, and used to escape the
                # loop as a bare exception.
                last_detail = f"connection to {self.base_url} dropped: {exc}"
                if network_retries:
                    self._network_pause(network_retries, exc)
                    continue
                raise LLMError(last_detail) from exc
            except json.JSONDecodeError as exc:
                raise LLMError(f"could not parse API response: {exc}") from exc
            break
        else:
            raise LLMError(f"API kept rejecting the request: {last_detail}")

        if "error" in data:
            err = data["error"]
            raise LLMError(str(err.get("message", err) if isinstance(err, dict) else err))

        choices = data.get("choices") or []
        if not choices:
            raise LLMError("API returned no choices")

        usage = data.get("usage") or {}
        self.last_prompt_tokens = _positive_int(usage.get("prompt_tokens"))
        if usage:
            logger.debug(
                "[llm] tokens prompt=%s completion=%s",
                usage.get("prompt_tokens"),
                usage.get("completion_tokens"),
            )
        return choices[0].get("message") or {}
