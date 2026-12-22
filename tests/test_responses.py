import json
from pathlib import Path

import httpx
import pytest

from trot import ctx
from trot.loop import Agent
from trot.providers.base import ProviderError, Usage
from trot.providers.chat import ChatProvider
from trot.providers.responses import ResponsesProvider, assistant_items
from trot.providers.select import make_provider
from trot.session import Config, harness_message, tool_message, user_message
from trot.tools.bash import SCHEMA

SAMPLES = Path(__file__).parent / "samples"

REASONING = {"type": "reasoning", "id": "rs_1", "summary": [], "encrypted_content": "gAAA"}


def text_item(text, item_id="msg_1", phase="commentary"):
    content = [{"type": "output_text", "text": text, "annotations": []}]
    return {
        "type": "message",
        "id": item_id,
        "role": "assistant",
        "status": "completed",
        "phase": phase,
        "content": content,
    }


def call(call_id="call_1", command="ls"):
    return {
        "type": "function_call",
        "id": f"fc_{call_id}",
        "call_id": call_id,
        "name": "bash",
        "arguments": json.dumps({"command": command}),
    }


def done(*output, status="completed", **fields):
    usage = {
        "input_tokens": 1200,
        "input_tokens_details": {"cached_tokens": 1000, "cache_write_tokens": 50},
        "output_tokens": 80,
        "output_tokens_details": {"reasoning_tokens": 64},
        "total_tokens": 1280,
    }
    response = {"status": status, "output": list(output), "usage": usage, **fields}
    return {"type": f"response.{status}", "response": response}


def stream(*events):
    body = "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events)
    return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=body.encode())


def provider(*answers, sent=None, **options):
    answers = list(answers)

    def handler(request):
        if sent is not None:
            sent.append(json.loads(request.content))
        return answers.pop(0)

    options = {"base_url": "https://api.test/v1", "api_key": "k", "model": "m"} | options
    return ResponsesProvider(**options, transport=httpx.MockTransport(handler))


def ask(answer, heard=None):
    on_text = (heard if heard is not None else []).append
    return provider(answer).complete("sys", [user_message("hi")], [SCHEMA], on_text)


def error_of(answer):
    with pytest.raises(ProviderError) as caught:
        ask(answer)
    return caught.value


def test_request_format_has_not_changed():
    messages = [
        user_message("修好测试"),
        ask(stream(done(REASONING, text_item("看一下"), call()))).message,
        tool_message("call_1", "f\n[exit code 0 · 0.0s]"),
        harness_message("turn 1 · context 100 tokens"),
    ]
    made = provider(max_output_tokens=4096, extra_body={"reasoning": {"effort": "high"}})
    body = made.request_body("sys", messages, [SCHEMA])
    assert body == json.loads((SAMPLES / "responses_request.json").read_text())


def test_reads_text_calls_and_usage():
    heard = []
    reply = ask(
        stream(
            {"type": "response.created", "response": {}},
            {"type": "response.output_text.delta", "delta": "Look"},
            {"type": "response.output_text.delta", "delta": "ing"},
            done(REASONING, text_item("Looking"), call("a", "ls"), call("b", "pwd")),
        ),
        heard,
    )
    assert "".join(heard) == reply.text == "Looking"
    assert [c["id"] for c in reply.tool_calls] == ["a", "b"]
    assert reply.finish_reason == "tool_calls"
    assert reply.usage == Usage(1200, 80, 1000, 50)


def test_items_from_the_stream_are_used_when_the_end_has_none():
    item = {"type": "response.output_item.done", "item": text_item("hi")}
    assert ask(stream(item, done())).text == "hi"


def test_every_item_is_replayed_as_it_came_and_in_order():
    second = {**REASONING, "id": "rs_2"}
    output = [
        REASONING,
        text_item("one", "m1"),
        call("a"),
        second,
        text_item("two", "m2"),
        call("b"),
    ]
    assert assistant_items(ask(stream(done(*output))).message) == output


def test_reasoning_that_cannot_be_replayed_is_left_out():
    message = ask(stream(done({**REASONING, "encrypted_content": None}, call()))).message
    assert [i["type"] for i in assistant_items(message)] == ["function_call"]


def test_messages_from_another_provider_are_understood():
    function = {"name": "bash", "arguments": "{}"}
    message = {
        "role": "assistant",
        "content": "x",
        "tool_calls": [{"id": "c", "type": "function", "function": function}],
        "reasoning_details": [{}],
    }
    assert assistant_items(message) == [
        {"role": "assistant", "content": "x"},
        {"type": "function_call", "call_id": "c", **function},
    ]


def test_context_edits_reach_the_request():
    def history():
        reply = ask(stream(done(REASONING, text_item("long text"), call("a"), call("b"))))
        return [user_message("t"), reply.message, tool_message("a", "1"), tool_message("b", "2")]

    replaced, _ = ctx.replace(history(), 2, "short")
    items = assistant_items(replaced[1])
    assert items[0] == {"role": "assistant", "content": "short"}
    assert [i["type"] for i in items[1:]] == ["reasoning", "function_call", "function_call"]

    one_left, _ = ctx.drop(history(), ["3"])
    assert [i.get("call_id") for i in assistant_items(one_left[1])] == [None, None, "b"]

    text_left, _ = ctx.drop(history(), ["3-4"])
    assert assistant_items(text_left[1]) == [{"role": "assistant", "content": "long text"}]


def test_reasoning_never_ends_a_message():
    message = ask(stream(done(call("a"), {**REASONING}, call("b")))).message
    message["tool_calls"].pop()
    assert [i["type"] for i in assistant_items(message)] == ["function_call"]


def test_incomplete_replies():
    cut = done(
        text_item("ha"), status="incomplete", incomplete_details={"reason": "max_output_tokens"}
    )
    assert ask(stream(cut)).finish_reason == "length"
    filtered = done(status="incomplete", incomplete_details={"reason": "content_filter"})
    assert ask(stream(filtered)).finish_reason == "content_filter"


@pytest.mark.parametrize(
    ("code", "kind"),
    [
        ("server_error", "retry"),
        ("rate_limit_exceeded", "retry"),
        ("context_length_exceeded", "context_full"),
        ("invalid_prompt", "rejected"),
        ("insufficient_quota", "fatal"),
    ],
)
def test_errors_in_the_stream(code, kind):
    error = {"code": code, "message": "x"}
    assert error_of(stream({"type": "response.failed", "response": {"error": error}})).kind == kind
    assert error_of(stream({"type": "error", **error})).kind == kind
    assert error_of(stream({"type": "error", "error": error})).kind == kind


def test_a_cut_stream_is_retried():
    assert "ended early" in str(error_of(stream({"type": "response.created"})))


def test_the_loop_runs_on_it(session):
    sent = []
    script = [stream(done(REASONING, call("a", "echo hello"))), stream(done(text_item("Done")))]
    outcome = Agent(session, provider(*script, sent=sent), "sys").run("go")
    assert (outcome.status, outcome.text) == ("done", "Done")
    kinds = [item.get("type", item.get("role")) for item in sent[1]["input"]]
    assert kinds == ["user", "reasoning", "function_call", "function_call_output", "user"]
    assert sent[1]["input"][3]["output"].startswith("hello\n")
    assert sent[0]["store"] is False


def test_the_address_picks_the_api():
    assert isinstance(make_provider(Config(model="m")), ResponsesProvider)
    router = Config(model="m", base_url="https://openrouter.ai/api/v1")
    assert isinstance(make_provider(router), ChatProvider)
    router.api = "responses"
    assert isinstance(make_provider(router), ResponsesProvider)
