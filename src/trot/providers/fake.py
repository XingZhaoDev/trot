"""A provider that plays back a script, for tests."""

from __future__ import annotations

import copy
import json
from collections.abc import Callable
from typing import Any

from trot.providers.base import Message, Reply, Usage

Step = Reply | Exception | Callable[[list[Message]], Reply]


def say(text: str, finish_reason: str = "stop", usage: Usage | None = None) -> Reply:
    return Reply({"role": "assistant", "content": text}, finish_reason, usage or Usage(100, 10))


def run(
    *commands: str | dict[str, Any], text: str = "", ids: str = "call", usage: Usage | None = None
) -> Reply:
    """A reply with one bash call per command. A dict gives the raw arguments."""
    calls = []
    for number, command in enumerate(commands, 1):
        arguments = {"command": command} if isinstance(command, str) else command
        calls.append(
            {
                "id": f"{ids}_{number}",
                "type": "function",
                "function": {"name": "bash", "arguments": json.dumps(arguments)},
            }
        )
    message = {"role": "assistant", "content": text, "tool_calls": calls}
    return Reply(message, "tool_calls", usage or Usage(100, 10))


class FakeProvider:
    """Each call takes the next step: a reply, an error to raise, or a function."""

    def __init__(self, *script: Step):
        self.script = list(script)
        self.requests: list[list[Message]] = []
        self.systems: list[str] = []
        self.tools: list[dict[str, Any]] = []

    def complete(
        self,
        system: str,
        messages: list[Message],
        tools: list[dict[str, Any]],
        on_text: Callable[[str], None],
    ) -> Reply:
        self.requests.append(copy.deepcopy(messages))
        self.systems.append(system)
        self.tools = tools
        if not self.script:
            raise AssertionError("the script has no reply left for this call")
        step = self.script.pop(0)
        if isinstance(step, Exception):
            raise step
        reply = copy.deepcopy(step) if isinstance(step, Reply) else step(messages)
        if reply.text:
            on_text(reply.text)
        return reply
