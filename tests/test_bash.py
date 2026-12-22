import os
import re
import signal
import threading
import time

import pytest

from trot.tools import bash
from trot.tools.bash import command_env, run_bash


@pytest.fixture
def sh(tmp_path):
    logs = tmp_path / "log"
    logs.mkdir()

    def call(command, timeout=10, **options):
        return run_bash(command, timeout, tmp_path, logs, dict(os.environ), **options)

    return call


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    # A killed process can stay a zombie when nothing reaps it, as in some containers.
    stat = f"/proc/{pid}/stat"
    return not (os.path.exists(stat) and open(stat).read().rsplit(")", 1)[1].split()[0] == "Z")


def test_output_and_exit_code(sh, tmp_path):
    assert re.fullmatch(
        r"out\nerr\n\[exit code 3 · 0\.\ds\]", sh("echo out; echo err >&2; exit 3").text
    )
    assert sh("pwd").text.startswith(str(tmp_path))
    assert sh("printf x").text.startswith("x\n[exit code 0")
    assert sh("true").text.startswith("(no output)\n[exit code 0")


def test_no_stdin(sh):
    assert "exit code 0" in sh("cat", timeout=5).text


def test_timeout_kills_children_too(sh, tmp_path):
    started = time.monotonic()
    result = sh("echo before; sleep 60 & echo $! > pid; wait", timeout=0.5)
    assert time.monotonic() - started < 5
    assert "before" in result.text and "timed out after 0.5s and was killed" in result.text
    assert not alive(int((tmp_path / "pid").read_text()))


def test_timeout_kills_a_command_that_ignores_sigterm(sh, monkeypatch):
    monkeypatch.setattr(bash, "KILL_GRACE", 0.2)
    assert "timed out" in sh("trap '' TERM; while :; do sleep 0.05; done", timeout=0.3).text


def test_background_process_does_not_block_and_survives(sh, tmp_path):
    started = time.monotonic()
    assert "exit code 0" in sh("sleep 30 & echo $! > pid").text
    assert time.monotonic() - started < 5
    pid = int((tmp_path / "pid").read_text())
    assert alive(pid)
    os.kill(pid, signal.SIGKILL)


def test_long_output_is_cut_and_saved(sh):
    text = sh("seq 1 100000", max_output_bytes=1000).text
    assert text.startswith("1\n2\n") and "\n100000\n[exit code 0" in text
    assert len(text) < 1300
    path = re.search(r"full output: (\S+) \.\.\.", text).group(1)
    assert open(path).read().split() == [str(n) for n in range(1, 100001)]
    omitted = int(re.search(r"([\d,]+) bytes left out", text).group(1).replace(",", ""))
    assert omitted == os.path.getsize(path) - 1000


@pytest.mark.parametrize("limit", range(100, 112))
def test_cutting_never_splits_a_character(sh, limit):
    assert "\ufffd" not in sh("printf '沙箱😀é%.0s' {1..200}", max_output_bytes=limit).text


def test_binary_output_is_readable(sh):
    assert "\ufffd" in sh(r"printf '\xff\xfe'").text


def test_runaway_output_is_stopped(sh, monkeypatch):
    monkeypatch.setattr(bash, "MAX_LOG_BYTES", 1_000_000)
    assert "killed: more than 1 MB" in sh("yes").text


def test_signal_and_unstartable_commands_are_reported(sh):
    assert "killed by SIGKILL" in sh("kill -9 $$").text
    assert "could not start" in sh("echo \0").text


def test_interrupt_returns_what_there_is(sh):
    timer = threading.Timer(0.5, os.kill, (os.getpid(), signal.SIGINT))
    timer.start()
    result = sh("echo partial; sleep 60", timeout=30)
    assert result.interrupted
    assert "partial" in result.text and "interrupted by the user" in result.text


def test_each_command_has_its_own_log(sh, tmp_path):
    sh("echo 1"), sh("echo 2")
    assert sorted(p.name for p in (tmp_path / "log").iterdir()) == ["00001.log", "00002.log"]


def test_secrets_are_withheld_unless_allowed(monkeypatch):
    monkeypatch.setenv("MY_API_KEY", "a")
    monkeypatch.setenv("gh_token", "b")
    monkeypatch.setenv("CLIENT_SECRET", "c")
    monkeypatch.setenv("PLAIN", "d")
    env = command_env(["gh_token"])
    assert "MY_API_KEY" not in env and "CLIENT_SECRET" not in env
    assert env["gh_token"] == "b" and env["PLAIN"] == "d"
