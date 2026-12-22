import json
import time
from email.utils import formatdate
from pathlib import Path

import httpx
import pytest

from trot.providers.base import ProviderError, Usage
from trot.providers.chat import ChatProvider
from trot.providers.select import make_provider
from trot.session import Config, harness_message, tool_message, user_message
from trot.tools.bash import SCHEMA

SAMPLES = Path(__file__).parent / "samples"
SSE = {"content-type": "text/event-stream"}


class Pieces(httpx.SyncByteStream):
    def __init__(self, data, size, error=None):
        self.data, self.size, self.error = data, size, error

    def __iter__(self):
        for start in range(0, len(self.data), self.size):
            yield self.data[start : start + self.size]
        if self.error:
            raise self.error


def ask(answer, heard=None, messages=(), **options):
    """Send one request; answer is a response or a function from request to response."""
    handler = answer if callable(answer) else lambda request: answer
    options = {"base_url": "https://api.test/v1/", "api_key": "k", "model": "m"} | options
    provider = ChatProvider(**options, transport=httpx.MockTransport(handler))
    on_text = (heard if heard is not None else []).append
    return provider.complete("sys", list(messages), [SCHEMA], on_text)


def stream(*events, done=True):
    lines = [f"data: {json.dumps(e, ensure_ascii=False)}\n\n" for e in events]
    body = "".join(lines) + ("data: [DONE]\n\n" if done else "")
    return httpx.Response(200, headers=SSE, content=body.encode())


def delta(finish=None, **fields):
    return {"choices": [{"index": 0, "delta": fields, "finish_reason": finish}]}


def error_of(answer):
    with pytest.raises(ProviderError) as caught:
        ask(answer)
    return caught.value


def test_request_format_has_not_changed():
    """If this fails on purpose, update the sample: the model sees what is in it."""
    sent = []

    def handler(request):
        sent.append(request)
        return stream(delta("stop", content="ok"))

    messages = [
        user_message("修好测试"),
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "call_a",
                    "type": "function",
                    "function": {"name": "bash", "arguments": '{"command": "ls"}'},
                }
            ],
        },
        tool_message("call_a", "f\n[exit code 0 · 0.0s]"),
        harness_message("turn 1 · context 100 tokens"),
    ]
    ask(handler, messages=messages, max_output_tokens=4096, extra_body={"provider": {"sort": "x"}})
    assert str(sent[0].url) == "https://api.test/v1/chat/completions"
    assert sent[0].headers["authorization"] == "Bearer k"
    expected = json.loads((SAMPLES / "chat_request.json").read_text())
    assert json.loads(sent[0].content) == expected


@pytest.mark.parametrize("size", [1, 7, 100_000])
def test_reads_the_sample_however_it_is_split(size):
    heard = []
    data = (SAMPLES / "chat_response.sse").read_bytes()
    reply = ask(httpx.Response(200, headers=SSE, stream=Pieces(data, size)), heard)
    assert reply.text == "".join(heard) == "先看一下 😀 files."
    assert [(c["id"], c["function"]["arguments"]) for c in reply.tool_calls] == [
        ("call_a", '{"command": "ls"}'),
        ("call_b", '{"command": "pwd"}'),
    ]
    assert reply.finish_reason == "tool_calls"
    assert reply.usage == Usage(1200, 80, 1000, 50)
    assert reply.message["reasoning_details"] == [
        {"type": "reasoning.text", "index": 0, "text": "Look first.", "signature": "c2ln"}
    ]


@pytest.mark.skipif(not (SAMPLES / "live_response.sse").exists(), reason="no recorded sample")
def test_reads_the_recorded_reply():
    data = (SAMPLES / "live_response.sse").read_bytes()
    sent = json.loads((SAMPLES / "live_request.json").read_text())
    config = Config(model="m", api="responses" if "input" in sent else "chat")
    answer = httpx.Response(200, headers=SSE, stream=Pieces(data, 50))
    provider = make_provider(config, httpx.MockTransport(lambda request: answer))
    reply = provider.complete("", [], [], lambda text: None)
    assert reply.tool_calls and reply.usage.input_tokens > 0
    json.loads(reply.tool_calls[0]["function"]["arguments"])


def test_samples_hold_no_keys():
    for path in SAMPLES.iterdir():
        text = path.read_text().lower()
        assert "sk-" not in text and "bearer" not in text


def test_line_separators_inside_json_do_not_split_events():
    assert ask(stream(delta("stop", content="a\u2028b\x85c"))).text == "a\u2028b\x85c"


def test_crlf_streams():
    body = (
        'data: {"choices":[{"delta":{"content":"x"},"finish_reason":"stop"}]}\r\n\r\ndata: [DONE]'
    )
    assert ask(httpx.Response(200, headers=SSE, content=body.encode())).text == "x"


def test_calls_without_index_or_id():
    part = {"function": {"name": "bash", "arguments": "{}"}}
    reply = ask(stream(delta(tool_calls=[part]), delta("tool_calls")))
    assert reply.tool_calls[0]["id"].startswith("call_")
    assert reply.message["content"] is None
    parts = [{"id": "a", **part}, {"id": "b", **part}]
    reply = ask(stream(delta(tool_calls=parts), delta("tool_calls")))
    assert [c["id"] for c in reply.tool_calls] == ["a", "b"]


def test_plain_reasoning_is_kept_under_its_own_name():
    reply = ask(
        stream(delta(reasoning_content="a"), delta("stop", reasoning_content="b", content="x"))
    )
    assert reply.message["reasoning_content"] == "ab"
    assert reply.usage is None


def test_no_key_means_no_header():
    def handler(request):
        assert "authorization" not in request.headers
        return stream(delta("stop", content="ok"))

    ask(handler, api_key=None)


@pytest.mark.parametrize(
    ("status", "error", "kind"),
    [
        (400, {"message": "bad role"}, "rejected"),
        (422, {"message": "bad"}, "rejected"),
        (400, {"message": "x", "code": "context_length_exceeded"}, "context_full"),
        (400, {"message": "x", "metadata": {"error_type": "context_length_exceeded"}}, "context_full"),
        (400, {"message": "This endpoint's maximum context length is 9 tokens"}, "context_full"),
        (400, {"message": "Provider returned error", "metadata": {"raw": "prompt is too long: 9"}}, "context_full"),
        (413, {"message": "x"}, "context_full"),
        (401, {"message": "bad key"}, "fatal"),
        (402, {"message": "no credit"}, "fatal"),
        (403, {"message": "x"}, "fatal"),
        (404, {"message": "no model"}, "fatal"),
        (408, {"message": "x"}, "retry"),
        (429, {"message": "slow down"}, "retry"),
        (502, {"message": "x"}, "retry"),
        (429, {"message": "x", "code": "rate_limit_exceeded"}, "retry"),
        (429, {"message": "x", "type": "insufficient_quota"}, "fatal"),
        (429, {"message": "x", "code": "credit_balance_exhausted"}, "fatal"),
        (429, {"message": "x", "code": "project_spend_limit_exceeded"}, "fatal"),
    ],
)  # fmt: skip
def test_http_errors(status, error, kind):
    caught = error_of(httpx.Response(status, json={"error": error}))
    assert caught.kind == kind
    assert str(caught).startswith(f"HTTP {status}: ")


def test_odd_error_bodies():
    assert str(error_of(httpx.Response(500, text="<html>"))) == "HTTP 500: <html>"
    assert "oops" in str(error_of(httpx.Response(400, json={"error": "oops"})))
    assert "HTTP 503" in str(error_of(httpx.Response(503, json=["?"])))
    assert len(str(error_of(httpx.Response(500, text="x" * 9999)))) < 700


def test_retry_after():
    def wait(value, status=429):
        return error_of(httpx.Response(status, headers={"retry-after": value}, json={}))

    assert wait("12").retry_after == 12
    assert 50 < wait(formatdate(time.time() + 60)).retry_after <= 60
    assert wait("soon").retry_after is None
    assert wait("3", status=402).kind == "retry"


def test_errors_inside_a_200():
    broken = {"error": {"code": 502, "message": "lost"}, "choices": []}
    assert error_of(stream(delta(content="par"), broken)).kind == "retry"
    rejected = httpx.Response(200, json={"error": {"code": 400, "message": "no"}})
    assert error_of(rejected).kind == "rejected"
    assert error_of(httpx.Response(200, json={"choices": []})).kind == "fatal"
    assert error_of(stream(delta("error", content=""))).kind == "retry"


def test_a_cut_stream_is_retried_not_used():
    assert "ended early" in str(error_of(stream(delta(content="par"), done=False)))
    cut = Pieces(b"data: {}\n\n", 5, httpx.ReadError("reset"))
    caught = error_of(httpx.Response(200, headers=SSE, stream=cut))
    assert (caught.kind, str(caught)) == ("retry", "network error: reset")


def test_connection_errors():
    def fail(request):
        raise httpx.ConnectTimeout("")

    assert str(error_of(fail)) == "network error: ConnectTimeout"
    with pytest.raises(ProviderError) as caught:
        ChatProvider("openrouter.ai", "k", "m").complete("", [], [], print)
    assert caught.value.kind == "fatal"


def test_items_of_the_other_api_are_not_sent():
    def handler(request):
        assert "response_items" not in request.content.decode()
        return stream(delta("stop", content="ok"))

    message = {"role": "assistant", "content": "x", "response_items": [{"type": "message"}]}
    ask(handler, messages=[message])
