"""What the agent loop needs from a model API.

Messages use the Chat Completions format everywhere in trot. A provider for another API
translates on its own side of this interface.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal, Protocol

Message = dict[str, Any]

ErrorKind = Literal[
    "retry",  # network trouble, rate limits, server errors: the same request may work later
    "rejected",  # the API understood the request and refused its content
    "context_full",  # the messages do not fit in the model's window
    "fatal",  # keys, credit, permissions, unknown model: a person has to act
]


class ProviderError(Exception):
    def __init__(self, kind: ErrorKind, message: str, retry_after: float | None = None):
        super().__init__(message)
        self.kind: ErrorKind = kind
        self.retry_after = retry_after


@dataclass
class Usage:
    """Token counts for one call. input_tokens includes the cached and cache-write ones."""

    input_tokens: int = 0
    output_tokens: int = 0
    cached_tokens: int = 0
    cache_write_tokens: int = 0


@dataclass
class Reply:
    message: Message
    """The assistant message, ready to go into the transcript."""
    finish_reason: str = "stop"
    """stop, tool_calls, length, or whatever else the API reports."""
    usage: Usage | None = None

    @property
    def text(self) -> str:
        return self.message.get("content") or ""

    @property
    def tool_calls(self) -> list[dict[str, Any]]:
        return self.message.get("tool_calls") or []


class Provider(Protocol):
    def complete(
        self,
        system: str,
        messages: list[Message],
        tools: list[dict[str, Any]],
        on_text: Callable[[str], None],
    ) -> Reply:
        """Call the model once, passing text to on_text as it arrives.

        Raises ProviderError. Does not retry: that is the loop's job.
        """
        ...
