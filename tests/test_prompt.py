import re

from trot.ctx import build_parser
from trot.meter import Meter
from trot.prompt import system_prompt
from trot.session import Config, Prices


def test_prompt_describes_this_session(session):
    text = system_prompt(session, interactive=True)
    assert session.config.cwd in text and str(session.transcript) in text
    assert "$cwd" not in text and "$$" not in text
    assert "send messages while you work" in text
    assert "nobody can answer" in system_prompt(session, interactive=False)


def test_the_archive_is_not_mentioned(session):
    assert str(session.archive) not in system_prompt(session, interactive=True)


def test_documented_commands_exist(session):
    commands = re.findall(r"`trot ctx (\w+[^`]*)`", system_prompt(session, True))
    assert [c.split()[0] for c in commands] == ["ls", "show", "drop", "replace", "undo"]
    for command in commands:
        build_parser().parse_args(command.split())


def test_the_example_is_a_real_meter_line(session):
    meter = Meter(12, 310_000, 220_000, 18_000, 0.84, 372, 48_210)
    config = Config(context_window=200_000, max_cost_usd=5, prices=Prices(1, 1))
    assert f"[trot] {meter.line(config)}\n" in system_prompt(session, True)
