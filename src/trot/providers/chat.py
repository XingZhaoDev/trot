"""Any API that speaks Chat Completions with streaming, such as OpenRouter or Ollama.

OpenAI's own newer models refuse tools here while they reason; see responses.py.

Written from the public API documentation:
https://developers.openai.com/api/reference/resources/chat
https://openrouter.ai/docs/api/reference/overview
https://openrouter.ai/docs/api/reference/streaming
https://openrouter.ai/docs/api/reference/errors-and-debugging
https://openrouter.ai/docs/guides/best-practices/reasoning-tokens
"""

from __future__ import annotations

import secrets
from collections.abc import Callable, Iterable
from typing import Any

import httpx

from trot.providers.base import Message, ProviderError, Reply, Usage
from trot.providers.http import error_from_body, make_client, post_stream


class ChatProvider:
    def __init__(
        self,
        base_url: str,
        api_key: str | None,
        model: str,
        max_output_tokens: int | None = None,
        extra_body: dict[str, Any] | None = None,
        transport: httpx.BaseTransport | None = None,
    ):
        self.url = base_url.rstrip("/") + "/chat/completions"
        self.model = model
        self.max_output_tokens = max_output_tokens
        self.extra_body = extra_body or {}
        self.client = make_client(api_key, transport)

    def request_body(
        self, system: str, messages: list[Message], tools: list[dict[str, Any]]
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "model": self.model,
            "messages": [{"role": "system", "content": system}, *map(without_items, messages)],
            "tools": tools,
            "stream": True,
            "stream_options": {"include_usage": True},
        }
        if self.max_output_tokens:
            body["max_tokens"] = self.max_output_tokens
        return body | self.extra_body

    def complete(
        self,
        system: str,
        messages: list[Message],
        tools: list[dict[str, Any]],
        on_text: Callable[[str], None],
    ) -> Reply:
        body = self.request_body(system, messages, tools)
        return post_stream(self.client, self.url, body, lambda events: read_reply(events, on_text))


def without_items(message: Message) -> Message:
    """Leave out what only the Responses API understands, after a change of provider."""
    return {key: value for key, value in message.items() if key != "response_items"}


def read_reply(events: Iterable[dict[str, Any] | None], on_text: Callable[[str], None]) -> Reply:
    text: list[str] = []
    calls: dict[int, dict[str, Any]] = {}
    details: list[dict[str, Any]] = []
    plain_reasoning: dict[str, str] = {}
    finish_reason = None
    usage = None
    finished = False

    for chunk in events:
        if chunk is None:
            finished = True
            break
        if chunk.get("error"):
            raise error_from_body(chunk, None)
        if chunk.get("usage"):
            usage = read_usage(chunk["usage"])
        for choice in chunk.get("choices") or []:
            delta = choice.get("delta") or {}
            if delta.get("content"):
                text.append(delta["content"])
                on_text(delta["content"])
            for part in delta.get("tool_calls") or []:
                add_call_part(calls, part)
            for detail in delta.get("reasoning_details") or []:
                add_detail(details, detail)
            for key in ("reasoning", "reasoning_content"):
                if delta.get(key):
                    plain_reasoning[key] = plain_reasoning.get(key, "") + delta[key]
            finish_reason = choice.get("finish_reason") or finish_reason

    if finish_reason == "error":
        raise ProviderError("retry", "the model stopped with an error")
    if not finished and not finish_reason:
        raise ProviderError("retry", "the reply ended early")

    message: Message = {"role": "assistant", "content": "".join(text) or None}
    if calls:
        message["tool_calls"] = [calls[index] for index in sorted(calls)]
    # Reasoning goes back to the API with the message; models lose their thread without it.
    if details:
        message["reasoning_details"] = details
    else:
        message.update(plain_reasoning)
    return Reply(message, finish_reason or "stop", usage)


def add_call_part(calls: dict[int, dict[str, Any]], part: dict[str, Any]) -> None:
    """Tool calls arrive in pieces that share an index; only the first has id and name."""
    index = part.get("index")
    if index is None:  # some servers send whole calls without one
        index = len(calls) if part.get("id") or not calls else max(calls)
    if index not in calls:
        calls[index] = {
            "id": part.get("id") or f"call_{secrets.token_hex(8)}",
            "type": "function",
            "function": {"name": "", "arguments": ""},
        }
    function = part.get("function") or {}
    call = calls[index]["function"]
    call["name"] = call["name"] or function.get("name") or ""
    call["arguments"] += function.get("arguments") or ""


def add_detail(details: list[dict[str, Any]], detail: dict[str, Any]) -> None:
    """Join pieces of one reasoning block: same type and index, directly after each other."""
    last = details[-1] if details else None
    if (
        last is None
        or detail.get("index") is None
        or last.get("index") != detail["index"]
        or last.get("type") != detail.get("type")
    ):
        details.append(dict(detail))
        return
    for key, value in detail.items():
        if key in ("text", "summary", "data") and isinstance(value, str):
            last[key] = (last.get(key) or "") + value
        elif value is not None:
            last[key] = value


def read_usage(data: dict[str, Any]) -> Usage:
    details = data.get("prompt_tokens_details") or {}
    return Usage(
        input_tokens=data.get("prompt_tokens") or 0,
        output_tokens=data.get("completion_tokens") or 0,
        cached_tokens=details.get("cached_tokens") or 0,
        cache_write_tokens=details.get("cache_write_tokens") or 0,
    )
