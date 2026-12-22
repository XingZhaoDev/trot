import json

import pytest

from trot.providers.base import ProviderError
from trot.providers.fake import FakeProvider, run, say


def test_plays_the_script_in_order_and_records_requests():
    provider = FakeProvider(run("ls", "pwd"), ProviderError("retry", "busy"), say("done"))
    messages = [{"role": "user", "content": "hi"}]
    heard = []

    first = provider.complete("sys", messages, [], heard.append)
    messages[0]["content"] = "changed later"
    with pytest.raises(ProviderError, match="busy"):
        provider.complete("sys", messages, [], heard.append)
    last = provider.complete("sys", messages, [], heard.append)

    assert [json.loads(c["function"]["arguments"])["command"] for c in first.tool_calls] == [
        "ls",
        "pwd",
    ]
    assert len({c["id"] for c in first.tool_calls}) == 2
    assert last.text == "done" and not last.tool_calls
    assert heard == ["done"]
    assert provider.requests[0][0]["content"] == "hi"


def test_a_step_can_look_at_the_messages():
    provider = FakeProvider(lambda messages: say(str(len(messages))))
    assert provider.complete("", [{}, {}], [], lambda _: None).text == "2"


def test_running_past_the_script_fails_loudly():
    with pytest.raises(AssertionError, match="no reply left"):
        FakeProvider().complete("", [], [], lambda _: None)
