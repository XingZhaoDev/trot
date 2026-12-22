"""OpenAI's Responses API, which its newer models need to reason and use tools together.

Written from the public API documentation:
https://developers.openai.com/api/docs/guides/migrate-to-responses
https://developers.openai.com/api/docs/guides/reasoning
https://developers.openai.com/api/docs/guides/conversation-state
https://developers.openai.com/api/reference/resources/responses/streaming-events

The transcript stays in the Chat Completions format. What that format has no place for, such
as encrypted reasoning and the order of the parts, is kept in the message's response_items.
Text and tool calls are only pointed to from there, so an edit has one place to change.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from typing import Any

import httpx

from trot.providers.base import Message, ProviderError, Reply, Usage
from trot.providers.http import error_from_body, make_client, post_stream

Item = dict[str, Any]


class ResponsesProvider:
    def __init__(
        self,
        base_url: str,
        api_key: str | None,
        model: str,
        max_output_tokens: int | None = None,
        extra_body: dict[str, Any] | None = None,
        transport: httpx.BaseTransport | None = None,
    ):
        self.url = base_url.rstrip("/") + "/responses"
        self.model = model
        self.max_output_tokens = max_output_tokens
        self.extra_body = extra_body or {}
        self.client = make_client(api_key, transport)

    def request_body(
        self, system: str, messages: list[Message], tools: list[dict[str, Any]]
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "model": self.model,
            "instructions": system,
            "input": [item for message in messages for item in input_items(message)],
            "tools": [{"type": "function", **tool["function"], "strict": False} for tool in tools],
            "stream": True,
            # The transcript on this computer is the only copy trot relies on.
            "store": False,
        }
        if self.max_output_tokens:
            body["max_output_tokens"] = self.max_output_tokens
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


# --- transcript → request -------------------------------------------------------------


def input_items(message: Message) -> list[Item]:
    content = message.get("content")
    if message["role"] == "tool":
        call_id = message.get("tool_call_id")
        return [{"type": "function_call_output", "call_id": call_id, "output": content}]
    if message["role"] == "user":
        return [{"role": "user", "content": content}]
    return assistant_items(message)


def assistant_items(message: Message) -> list[Item]:
    text = message.get("content") or ""
    calls = {call["id"]: call for call in message.get("tool_calls") or []}
    parts = message.get("response_items") or []
    lengths = [part["length"] for part in parts if part["type"] == "message"]
    edited = sum(lengths) != len(text)

    items: list[Item] = []
    if edited and text:
        items.append({"role": "assistant", "content": text})
    for part in parts:
        if part["type"] == "message":
            if not edited:
                piece, text = text[: part["length"]], text[part["length"] :]
                items.append(output_message(part, piece))
        elif part["type"] == "function_call":
            if part["call_id"] in calls:
                items.append(call_item(calls.pop(part["call_id"]), part.get("id")))
        else:
            items.append(part)
    items += [call_item(call) for call in calls.values()]
    return without_loose_reasoning(items)


def output_message(part: Item, text: str) -> Item:
    item = {
        "type": "message",
        "role": "assistant",
        "status": "completed",
        "content": [{"type": "output_text", "text": text, "annotations": []}],
    }
    return item | {key: part[key] for key in ("id", "phase") if part.get(key)}


def call_item(call: dict[str, Any], item_id: str | None = None) -> Item:
    function = call["function"]
    item = {
        "type": "function_call",
        "call_id": call["id"],
        "name": function["name"],
        "arguments": function["arguments"],
    }
    return item | ({"id": item_id} if item_id else {})


def without_loose_reasoning(items: list[Item]) -> list[Item]:
    """Reasoning has to come before what it led to; drop it if that has been removed."""
    while items and items[-1].get("type") == "reasoning":
        items = items[:-1]
    return items


# --- stream → reply -------------------------------------------------------------------


def read_reply(events: Iterable[dict[str, Any] | None], on_text: Callable[[str], None]) -> Reply:
    output: list[Item] = []
    for event in events:
        if event is None:
            break
        kind = event.get("type")
        if kind in ("response.output_text.delta", "response.refusal.delta"):
            on_text(event.get("delta") or "")
        elif kind == "response.output_item.done":
            output.append(event["item"])
        elif kind == "error":
            raise error_from_body({"error": event.get("error") or event}, None)
        elif kind == "response.failed":
            raise error_from_body({"error": (event.get("response") or {}).get("error")}, None)
        elif kind in ("response.completed", "response.incomplete"):
            response = event["response"]
            return build_reply(response.get("output") or output, response)
    raise ProviderError("retry", "the reply ended early")


def build_reply(output: list[Item], response: dict[str, Any]) -> Reply:
    text = ""
    calls: list[dict[str, Any]] = []
    parts: list[Item] = []
    for item in output:
        if item["type"] == "message":
            piece = "".join(
                part.get("text") or part.get("refusal") or "" for part in item.get("content") or []
            )
            text += piece
            part = {"type": "message", "length": len(piece)}
            parts.append(part | {key: item[key] for key in ("id", "phase") if item.get(key)})
        elif item["type"] == "function_call":
            function = {"name": item["name"], "arguments": item["arguments"]}
            calls.append({"id": item["call_id"], "type": "function", "function": function})
            parts.append(
                {"type": "function_call", "id": item.get("id"), "call_id": item["call_id"]}
            )
        elif item["type"] == "reasoning" and item.get("encrypted_content"):
            # Without its encrypted content, an item that was not stored cannot be sent back.
            parts.append(item)

    message: Message = {"role": "assistant", "content": text or None}
    if calls:
        message["tool_calls"] = calls
    if parts:
        message["response_items"] = parts
    reason = (response.get("incomplete_details") or {}).get("reason")
    finish = "tool_calls" if calls else "stop"
    if reason:
        finish = "length" if reason == "max_output_tokens" else reason
    return Reply(message, finish, read_usage(response.get("usage")))


def read_usage(data: dict[str, Any] | None) -> Usage | None:
    if not data:
        return None
    details = data.get("input_tokens_details") or {}
    return Usage(
        input_tokens=data.get("input_tokens") or 0,
        output_tokens=data.get("output_tokens") or 0,
        cached_tokens=details.get("cached_tokens") or 0,
        cache_write_tokens=details.get("cache_write_tokens") or 0,
    )
