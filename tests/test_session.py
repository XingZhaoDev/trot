import json

import pytest

from trot.session import (
    Config,
    Session,
    SessionError,
    TranscriptError,
    fill_missing_results,
    load_user_config,
    tool_message,
    user_message,
)


def assistant(*ids, text=""):
    calls = [
        {"id": i, "type": "function", "function": {"name": "bash", "arguments": "{}"}} for i in ids
    ]
    return {"role": "assistant", "content": text, **({"tool_calls": calls} if calls else {})}


def edit(session, change):
    messages = json.loads(session.transcript.read_text())
    change(messages)
    session.transcript.write_text(json.dumps(messages))


def test_create_makes_the_documented_layout(session, home):
    assert session.transcript.is_file()
    assert session.log_dir.is_dir()
    assert json.loads((session.dir / "config.json").read_text())["model"] == "fake"
    assert not session.archive.is_relative_to(session.dir)
    assert home.stat().st_mode & 0o077 == 0


def test_messages_survive_reopening(session):
    session.append(user_message("你好 👋"), assistant(text="hi"))
    session.state["x"] = 1
    session.save_state()
    session.close()
    again = Session.open(session.id)
    assert again.load() == [user_message("你好 👋"), assistant(text="hi")]
    assert again.state == {"x": 1}
    assert again.config == session.config
    assert not again.is_edited()


def test_surrogates_are_joined_or_replaced(session):
    session.append(user_message("\ud83d\ude00 and \ud83d alone"))
    assert session.load()[0]["content"] == "😀 and \ufffd alone"
    assert not session.is_edited()


def test_a_session_opens_only_once(session):
    with pytest.raises(SessionError, match="another trot"):
        Session.open(session.id)


def test_open_rejects_unknown_and_unsafe_names(session):
    for name in ("nope", "../sessions"):
        with pytest.raises(SessionError, match="no session"):
            Session.open(name)


def test_latest_is_per_directory(session, project):
    assert Session.latest(str(project)) == session.id
    with pytest.raises(SessionError):
        Session.latest("/elsewhere")


def test_reformatting_is_not_an_edit_but_a_change_is(session):
    session.append(user_message("a"))
    session.transcript.write_text(json.dumps(session.read(), indent=8))
    assert not session.is_edited()
    edit(session, lambda m: m[0].update(content="b"))
    assert session.is_edited()


def test_append_keeps_an_edit_made_meanwhile(session):
    session.append(user_message("a"), assistant(text="long"), user_message("b"))
    edit(session, lambda m: m.pop(1))
    session.append(user_message("c"))
    assert [m["content"] for m in session.load()] == ["a", "b", "c"]
    assert session.is_edited()


def test_accepting_an_edit_makes_it_the_baseline(session):
    session.append(user_message("a"), user_message("b"))
    edit(session, lambda m: m.pop(0))
    session.accept(session.load())
    assert not session.is_edited()
    assert session.baseline == [user_message("b")]


def test_rollback_restores_and_explains_without_losing_later_messages(session):
    session.append(user_message("a"), assistant("c1"))
    edit(session, lambda m: m.pop(0))
    session.append(tool_message("c1", "ran fine"))
    session.rollback("HTTP 400: no")
    messages = session.load()
    assert messages[:3] == [user_message("a"), assistant("c1"), tool_message("c1", "ran fine")]
    assert "HTTP 400: no" in messages[3]["content"]
    assert not session.is_edited()
    assert session.state["rollbacks"] == 1


@pytest.mark.parametrize(
    "broken", ["{oops", '{"a": 1}', "[1]", '[{"role": "wizard"}]', "[" * 100_000, "\udcff"]
)
def test_broken_file_is_reported_then_rolled_back(session, broken):
    session.append(user_message("a"))
    session.transcript.write_bytes(broken.encode("utf-8", "surrogateescape"))
    session.append(user_message("b"))
    with pytest.raises(TranscriptError) as error:
        session.load()
    session.rollback(str(error.value))
    assert [m["content"] for m in session.load()][:2] == ["a", "b"]


def test_deleted_file_is_rolled_back(session):
    session.append(user_message("a"))
    session.transcript.unlink()
    assert session.is_edited()
    session.rollback("gone")
    assert session.load()[0] == user_message("a")


def test_missing_results_are_filled_next_to_their_call():
    messages = [
        user_message("a"),
        assistant("c1", "c2"),
        tool_message("c1", "ok"),
        user_message("b"),
    ]
    filled = fill_missing_results(messages)
    assert [m["role"] for m in filled] == ["user", "assistant", "tool", "tool", "user"]
    assert filled[3]["tool_call_id"] == "c2"
    assert "Not executed" in filled[3]["content"]
    assert fill_missing_results(filled) == filled


def test_filling_results_is_not_an_edit(session):
    session.append(user_message("a"), assistant("c1"))
    session.close()
    again = Session.open(session.id)
    assert len(again.load()) == 3
    assert not again.is_edited()


def test_user_config_mistakes_name_the_file(home):
    assert load_user_config() == {}
    home.mkdir()
    path = home / "config.json"
    path.write_text('{"modle": "x"}')
    with pytest.raises(SessionError, match="config.json: unknown setting: modle"):
        load_user_config()
    path.write_text('{"prices": {"input": 1}}')
    with pytest.raises(SessionError, match="prices needs input and output"):
        load_user_config()
    path.write_text('{"max_turns": "10"}')
    with pytest.raises(SessionError, match="max_turns must be a number"):
        load_user_config()


def test_config_round_trip():
    config = Config.from_dict({"model": "m", "prices": {"input": 1, "output": 2}})
    assert Config.from_dict(config.to_dict()) == config
