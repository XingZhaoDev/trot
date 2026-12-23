import json
import os
import signal
import threading

import pytest

from trot.loop import Agent, Events
from trot.providers.base import ProviderError, Reply, Usage
from trot.providers.fake import FakeProvider, run, say
from trot.session import Prices, Session, user_message


class Recorder(Events):
    def __init__(self):
        self.notices = []
        self.users = []

    def notice(self, text):
        self.notices.append(text)

    def user(self, text):
        self.users.append(text)


@pytest.fixture
def make(session):
    def build(*script, **options):
        provider = FakeProvider(*script)
        slept = []
        agent = Agent(session, provider, events=Recorder(), sleep=slept.append, **options)
        agent.slept = slept
        return agent, provider

    return build


def results(messages):
    return [m["content"] for m in messages if m["role"] == "tool"]


def test_a_full_run(make, session, project):
    agent, provider = make(run("echo hello > f; cat f", text="Looking"), say("All done"))
    outcome = agent.run("go")
    assert (outcome.status, outcome.text) == ("done", "All done")
    assert (project / "f").read_text() == "hello\n"
    assert provider.requests[0] == [user_message("go")]
    assert results(provider.requests[1])[0].startswith("hello\n[exit code 0")
    assert session.read()[-2]["content"] == "All done"
    assert not session.is_edited()


def test_several_calls_run_in_order(make):
    agent, provider = make(run("echo a > f", "cat f"), say("ok"))
    agent.run("go")
    assert results(provider.requests[1])[1].startswith("a\n")


def test_mistaken_calls_are_explained_not_run(make):
    broken = run("x")
    broken.tool_calls[0]["function"]["arguments"] = '{"command": "ec'
    other = run("x")
    other.tool_calls[0]["function"]["name"] = "read_file"
    agent, provider = make(
        broken, other, run({"cmd": "x"}, {"command": "x", "timeout": -1}), say("ok")
    )
    agent.run("go")
    told = results(provider.requests[3])
    assert "not valid JSON" in told[0]
    assert "no tool named read_file" in told[1]
    assert "need a command" in told[2]
    assert "timeout must be" in told[3]
    for message in provider.requests[3]:
        for call in message.get("tool_calls", []):
            json.loads(call["function"]["arguments"])


def test_typed_messages_join_at_the_next_turn(make):
    typed = [[], ["also do this"], []]
    agent, provider = make(run("true"), say("ok"), inbox=lambda: typed.pop(0))
    agent.run("go")
    assert user_message("also do this") in provider.requests[1]
    assert agent.events.users == ["go", "also do this"]


def test_retries_with_growing_waits(make):
    busy = ProviderError("retry", "busy")
    agent, _ = make(busy, busy, ProviderError("retry", "limit", retry_after=30), say("ok"))
    assert agent.run("go").status == "done"
    assert agent.slept[0] < agent.slept[1] < agent.slept[2] == 30


def test_gives_up_after_max_retries(make, session):
    session.config.max_retries = 2
    agent, provider = make(*[ProviderError("retry", "busy")] * 3)
    outcome = agent.run("go")
    assert (outcome.status, outcome.detail) == ("error", "busy")
    assert len(provider.requests) == 3


def test_does_not_wait_for_hours(make):
    agent, _ = make(ProviderError("retry", "quota", retry_after=7200))
    assert agent.run("go").status == "error"
    assert agent.slept == []


def test_fatal_errors_stop_at_once(make):
    agent, provider = make(ProviderError("fatal", "bad key"))
    assert agent.run("go").detail == "bad key"
    assert len(provider.requests) == 1


def test_context_full_stops_and_says_what_to_do(make, session):
    agent, _ = make(ProviderError("context_full", "too long"))
    outcome = agent.run("go")
    assert outcome.status == "context_full"
    assert f"trot ctx --session {session.id} drop" in outcome.detail


def test_empty_replies_are_retried_twice(make, session):
    agent, _ = make(say(""), say(" \n"), say("ok"))
    assert agent.run("go").status == "done"
    assert [m["role"] for m in session.read()].count("assistant") == 1

    agent, _ = make(say(""), say(""), say("", "length"))
    outcome = agent.run("go")
    assert outcome.status == "error"
    assert "3 empty replies" in outcome.detail and "max_output_tokens" in outcome.detail


def test_a_cut_off_reply_continues(make):
    agent, provider = make(say("first ha", "length"), say("lf"))
    assert agent.run("go").status == "done"
    assert "cut off" in str(provider.requests[1][2])
    assert provider.requests[1][3]["content"].startswith("[trot] turn 1 · ")


def test_a_rejected_edit_is_rolled_back_and_explained(make, session):
    # The command removes its own tool call from the history, orphaning its result.
    edit = (
        f"""python3 -c "import json; p='{session.transcript}'; m=json.load(open(p)); """
        """json.dump(m[:1], open(p,'w'))" """
    )

    def refuse(messages):
        assert [m["role"] for m in messages] == ["user", "tool", "user"]
        raise ProviderError("rejected", "HTTP 400: orphan tool result")

    agent, provider = make(run(edit), refuse, say("ok"))
    assert agent.run("go").status == "done"
    retried = provider.requests[2]
    assert [m["role"] for m in retried] == ["user", "assistant", "tool", "user", "user"]
    assert "orphan tool result" in retried[-1]["content"]


def test_a_corrupted_file_is_rolled_back_without_asking_the_api(make, session):
    agent, provider = make(run(f"echo oops > {session.transcript}; echo ran"), say("ok"))
    assert agent.run("go").status == "done"
    assert len(provider.requests) == 2
    assert results(provider.requests[1])[0].startswith("ran")
    assert "not valid JSON" in provider.requests[1][-1]["content"]


def test_the_meter_line_ends_every_turn(make, session):
    session.config.prices = Prices(input=3, output=15)
    agent, provider = make(run("true", usage=Usage(2000, 500)), say("ok", usage=Usage(3000, 100)))
    agent.run("go")
    lines = [m["content"] for m in session.read() if m["content"].startswith("[trot] turn")]
    assert provider.requests[1][-1]["content"] == lines[0]
    assert "in 2.0k (cached 0) · out 500 · $0.01 · " in lines[0]
    assert "turn 2 · " in lines[1] and "in 5.0k (cached 0) · out 600 · $0.02" in lines[1]


def test_context_in_the_meter_follows_what_changed(make, session):
    session.append(user_message("x" * 40_000))
    shrink = f"sed -i.bak 's/x//g' {session.transcript}"
    agent, _ = make(
        run("seq 1 3000", usage=Usage(11_000, 10)), run(shrink, usage=Usage(15_000, 10)), say("ok")
    )
    seen = []
    agent.events.meter = lambda line: seen.append(agent.meter.context_tokens)
    agent.run("go")
    assert 14_000 < seen[0] < 16_500  # the output of seq counts before the API has seen it
    assert 4_500 < seen[1] < 5_500  # and so does what was just removed


def test_limits_stop_before_the_next_call_and_last_across_runs(make, session):
    session.config.max_turns = 2
    agent, provider = make(run("true", text="one"), run("true", text="two"))
    outcome = agent.run("go")
    assert (outcome.status, outcome.text) == ("max_turns", "two")
    assert len(provider.requests) == 2
    again, provider = make()
    assert again.run("more").status == "max_turns"
    session.config.max_turns = 3
    again, _ = make(say("three"))
    assert again.run("more").status == "done"


def test_cost_limit(make, session):
    session.config.max_cost_usd = 0.01
    agent, provider = make()
    assert "needs prices" in agent.run("go").detail
    session.config.prices = Prices(input=10, output=10)
    agent, provider = make(run("true", usage=Usage(900, 0)), run("true", usage=Usage(200, 0)))
    outcome = agent.run("go")
    assert outcome.status == "max_cost" and "$0.01" in outcome.detail


def test_cost_limit_holds_without_reported_usage(make, session):
    session.config.prices = Prices(input=1000, output=1000)
    session.config.max_cost_usd = 0.01
    reply = run("true")
    reply.usage = None
    agent, _ = make(reply)
    assert agent.run("a question of some length, to be counted").status == "max_cost"


def test_empty_replies_cost_money_too(make):
    agent, _ = make(say("", usage=Usage(500, 1)), say("ok", usage=Usage(500, 1)))
    agent.run("go")
    assert (agent.meter.input_tokens, agent.meter.turns) == (1000, 1)


def test_an_accepted_edit_stays(make, session):
    session.append(user_message("old"), {"role": "assistant", "content": "noise"})
    edit = f"sed -i.bak 's/noise/brief/' {session.transcript}"
    agent, provider = make(run(edit), say("ok"))
    agent.run("go")
    assert provider.requests[1][1]["content"] == "brief"
    assert not session.is_edited()


def test_a_rejection_without_an_edit_is_an_error(make):
    agent, provider = make(ProviderError("rejected", "HTTP 400: bad"))
    assert agent.run("go").status == "error"
    assert len(provider.requests) == 1


def test_a_second_rejection_after_rollback_stops(make, session):
    no = ProviderError("rejected", "no")
    agent, provider = make(run(f"sed -i.bak s/go/went/ {session.transcript}"), no, no)
    assert agent.run("go").status == "error"
    assert len(provider.requests) == 3


def test_interrupting_a_command_keeps_the_history_valid(make):
    agent, provider = make(run("echo part; sleep 60", "echo never"), say("ok"))
    timer = threading.Timer(0.5, os.kill, (os.getpid(), signal.SIGINT))
    timer.start()
    assert agent.run("go").status == "interrupted"
    agent.run("continue")
    told = results(provider.requests[1])
    assert told[0].startswith("part\n[interrupted")
    assert "Not executed: the user interrupted" in told[1]


def test_interrupting_the_model_keeps_the_question(make, session):
    def interrupt(messages):
        raise KeyboardInterrupt

    agent, _ = make(interrupt)
    assert agent.run("go").status == "interrupted"
    assert session.read() == [user_message("go")]


def test_resuming_after_a_crash_fills_the_missing_result(session):
    session.append(user_message("go"), run("make").message)
    session.close()
    again = Session.open(session.id)
    provider = FakeProvider(say("ok"))
    assert Agent(again, provider).run("continue").status == "done"
    assert [m["role"] for m in provider.requests[0]] == ["user", "assistant", "tool", "user"]


def test_commands_get_the_session_but_no_secrets(make, session, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-hidden")
    agent, provider = make(run("echo $TROT_SESSION; which trot; env"), say("ok"))
    agent.run("go")
    output = results(provider.requests[1])[0].splitlines()
    assert output[:2] == [session.id, str(session.bin_dir / "trot")]
    assert "sk-hidden" not in "\n".join(output)


def test_partial_text_is_not_stored_when_the_stream_breaks(make, session):
    agent, _ = make(
        ProviderError("retry", "stream ended"), Reply({"role": "assistant", "content": "whole"})
    )
    agent.run("go")
    assert [m["content"] for m in session.read()][:-1] == ["go", "whole"]
