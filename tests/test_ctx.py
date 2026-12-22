import json

import pytest

from trot import ctx
from trot.loop import Agent
from trot.meter import estimate_messages
from trot.providers.fake import FakeProvider, run, say
from trot.session import tool_message, user_message


def u(text):
    return user_message(text)


def a(text="", *ids):
    return run(*ids, text=text).message if ids else say(text).message


def call(*ids, text=""):
    message = run(*(f"cmd {i}" for i in ids), text=text).message
    for each, call_id in zip(message["tool_calls"], ids, strict=True):
        each["id"] = call_id
    return message


@pytest.fixture
def history():
    return [
        u("task"),  # 1
        call("c1"),  # 2
        tool_message("c1", "long output"),  # 3
        call("c2", "c3", text="two at once"),  # 4
        tool_message("c2", "two"),  # 5
        tool_message("c3", "three"),  # 6
        u("[trot] turn 2"),  # 7
        a("done"),  # 8
    ]


@pytest.fixture
def trot_ctx(session, capsys):
    def command(*argv, ok=True):
        code = ctx.main(["--session", session.id, *argv])
        captured = capsys.readouterr()
        assert (code == 0) == ok, captured
        return captured.out if ok else captured.err

    return command


def contents(messages):
    return [m["content"] for m in messages]


def test_ls_and_show(session, history, trot_ctx):
    session.append(*history)
    lines = trot_ctx("ls").splitlines()
    assert lines[1].split() == ["1", "user", "8", "task"]
    assert "$ cmd c1" in lines[2]
    assert "two at once $ cmd c2 $ cmd c3" in lines[4]
    assert lines[-1].startswith("8 messages, ~")
    assert trot_ctx("show", "3") == "long output\n"
    assert trot_ctx("show", "4") == "two at once\n$ cmd c2\n$ cmd c3\n"
    assert "no message 9; there are 8" in trot_ctx("show", "9", ok=False)


def test_a_long_summary_is_one_short_line():
    assert ctx.summary(u("a\nb " * 100)) == ("a b " * 100)[:79] + "…"


def test_dropping_a_call_drops_its_results(history):
    after, report = ctx.drop(history, ["4"])
    assert after == history[:3] + history[6:]
    assert "dropped 4-6 (including 5-6" in report


def test_dropping_a_result_drops_only_its_own_call(history):
    after, report = ctx.drop(history, ["3", "5"])
    assert after == [history[0], call("c3", text="two at once"), *history[5:]]
    assert "including 2," in report and "from 4" in report


def test_text_stays_when_its_last_call_goes(history):
    history[3]["reasoning_details"] = [{"type": "reasoning.text", "text": "hm"}]
    after, _ = ctx.drop(history, ["5-6"])
    assert after[3] == {"role": "assistant", "content": "two at once"}


def test_reasoning_tied_to_a_dropped_call_goes_with_it(history):
    history[3]["reasoning_details"] = [{"id": "c2", "data": "x"}, {"id": "c3", "data": "y"}]
    after, _ = ctx.drop(history, ["5"])
    assert after[3]["reasoning_details"] == [{"id": "c3", "data": "y"}]


def test_ids_used_twice_are_paired_by_position():
    history = [u("t"), call("x"), tool_message("x", "1"), call("x"), tool_message("x", "2")]
    after, _ = ctx.drop(history, ["3"])
    assert after == [history[0], *history[3:]]


@pytest.mark.parametrize(
    ("specs", "message"),
    [
        (["0"], "no message 0"),
        (["7-9"], "no message 9"),
        (["5-3"], "ends before"),
        (["x"], "not a message number"),
        (["-3"], "not a message number"),
        (["1"], "would not be a user message"),
        (["1-8"], "would not be a user message"),
    ],
)
def test_bad_drops_are_refused(history, specs, message):
    with pytest.raises(ctx.CtxError, match=message):
        ctx.drop(history, specs)


def test_the_running_call_cannot_be_changed(history):
    running = [*history, call("c4", "c5"), tool_message("c4", "x")]
    for number in ("9", "10"):
        with pytest.raises(ctx.CtxError, match="running now"):
            ctx.drop(running, [number])
    with pytest.raises(ctx.CtxError, match="running now"):
        ctx.replace(running, 9, "x")
    assert len(ctx.drop(running, ["2-8"])[0]) == 3


def test_every_possible_drop_leaves_valid_pairs(history):
    for first in range(1, 9):
        for last in range(first, 9):
            try:
                after, _ = ctx.drop(history, [f"{first}-{last}"])
            except ctx.CtxError:
                continue
            calls = [i for m in after for i in ctx.call_ids(m)]
            assert calls == [m["tool_call_id"] for m in after if m["role"] == "tool"]


def test_replace(session, history, trot_ctx, tmp_path):
    session.append(*history)
    note = tmp_path / "note.md"
    note.write_text("总结")
    assert "replaced message 3." in trot_ctx("replace", "3", "--file", str(note))
    assert session.read()[2] == tool_message("c1", "总结")
    assert "2 tool call(s) are unchanged" in trot_ctx("replace", "4", "--file", str(note))
    note.write_text(" \n")
    assert "use drop" in trot_ctx("replace", "3", "--file", str(note), ok=False)
    assert "cannot read" in trot_ctx("replace", "3", "--file", "/nope", ok=False)


def test_undo_takes_back_one_edit_and_keeps_newer_messages(session, history, trot_ctx):
    session.append(*history)
    trot_ctx("drop", "2")
    trot_ctx("drop", "2")
    session.append(u("later"))
    trot_ctx("undo")
    assert session.read() == [history[0], *history[3:], u("later")]
    assert "no edit to undo" in trot_ctx("undo", ok=False)


def test_undo_refuses_when_the_context_changed_otherwise(session, history, trot_ctx):
    session.append(*history)
    assert "no edit to undo" in trot_ctx("undo", ok=False)
    trot_ctx("drop", "2")
    messages = session.read()
    messages[0]["content"] = "other"
    session.transcript.write_text(json.dumps(messages))
    assert "changed in another way" in trot_ctx("undo", ok=False)


def test_originals_are_archived_outside_the_session(session, history, trot_ctx):
    session.append(*history)
    trot_ctx("drop", "2-3")
    (record,) = session.edit_records()
    assert json.loads(record.read_text())["before"] == history
    assert not record.is_relative_to(session.dir)


def test_problems_with_the_session_are_explained(session, trot_ctx, capsys):
    assert ctx.main(["ls"]) == 1
    assert ctx.main(["--session", "nope", "ls"]) == 1
    session.transcript.write_text("oops")
    assert "not valid JSON" in trot_ctx("ls", ok=False)


def test_the_model_shrinks_its_own_context_mid_run(session):
    """v0 criterion: after trot ctx removes old content, the next request is smaller."""
    provider = FakeProvider(
        run("seq 1 2000"),
        run("trot ctx ls && trot ctx drop 3"),
        run("trot ctx undo"),
        say("ok"),
    )
    assert Agent(session, provider).run("go").status == "done"
    sizes = [estimate_messages(request) for request in provider.requests]
    assert sizes[2] < sizes[1] / 3
    assert sizes[3] > sizes[1]
    assert "exit code 0" in provider.requests[2][-2]["content"]
    assert not session.is_edited()
    assert "rollbacks" not in session.state
