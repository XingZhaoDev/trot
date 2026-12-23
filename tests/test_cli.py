"""Runs trot as a real process against a small API server on this machine."""

import json
import os
import pty
import re
import select
import signal
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from trot.cli import clean
from trot.providers.base import Reply
from trot.providers.fake import run, say
from trot.session import Session

TROT = [sys.executable, "-P", "-m", "trot"]


class Server:
    """Streams scripted replies the way Chat Completions does."""

    def __init__(self):
        self.script = []
        self.requests = []
        self.keys = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["content-length"])))
                outer.requests.append(body["messages"])
                outer.keys.append(self.headers["authorization"])
                step = outer.script.pop(0)
                if callable(step):
                    step = step(body["messages"])
                if isinstance(step, tuple):
                    status, error = step
                    data, kind = json.dumps({"error": error}).encode(), "application/json"
                else:
                    status, data, kind = 200, encode(step), "text/event-stream"
                self.send_response(status)
                self.send_header("content-type", kind)
                self.send_header("content-length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):
                pass

        self.http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.http.server_port}/v1"
        threading.Thread(target=self.http.serve_forever, daemon=True).start()


def encode(reply: Reply) -> bytes:
    calls = [{"index": i, **call} for i, call in enumerate(reply.tool_calls)]
    usage = {
        "prompt_tokens": reply.usage.input_tokens,
        "completion_tokens": reply.usage.output_tokens,
    }
    events = [
        {"choices": [{"index": 0, "delta": {"content": reply.text}, "finish_reason": None}]},
        {
            "choices": [
                {"index": 0, "delta": {"tool_calls": calls}, "finish_reason": reply.finish_reason}
            ]
        },
        {"choices": [], "usage": usage},
    ]
    return b"".join(f"data: {json.dumps(e)}\n\n".encode() for e in events) + b"data: [DONE]\n\n"


@pytest.fixture
def server(home, monkeypatch):
    server = Server()
    home.mkdir()
    config = {"model": "test/model", "base_url": server.url, "prices": {"input": 1, "output": 1}}
    (home / "config.json").write_text(json.dumps(config))
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    yield server
    server.http.shutdown()
    server.http.server_close()


@pytest.fixture
def trot(project):
    def call(*args, **options):
        options = {"cwd": project, "capture_output": True, "text": True, "timeout": 30} | options
        return subprocess.run([*TROT, *args], **options)

    return call


def test_headless_fixes_a_failing_test(server, trot, project):
    """v0 criterion: `trot -p` fixes the test and prints a summary on stdout."""
    (project / "calc.py").write_text("def add(a, b):\n    return a - b\n")
    (project / "test_calc.py").write_text(
        "from calc import add\n\n\ndef test_add():\n    assert add(2, 3) == 5\n"
    )
    pytest_command = f"{sys.executable} -B -m pytest -q -p no:cacheprovider"
    server.script = [
        run(pytest_command, text="Running the tests."),
        run("sed -i.bak 's/a - b/a + b/' calc.py", pytest_command),
        say("修好了：add 用了减号。"),
    ]
    result = trot("-p", "修复失败的测试")
    assert result.returncode == 0, result.stderr
    assert result.stdout == "修好了：add 用了减号。\n"
    assert "1 failed" in server.requests[1][3]["content"]
    assert "1 passed" in server.requests[2][-2]["content"]
    assert "turn 3 · " in result.stderr and "$0.00 · " in result.stderr
    assert server.keys[0] == "Bearer sk-test"
    assert server.requests[0][0]["role"] == "system"
    assert "sk-test" not in result.stderr + json.dumps(server.requests)


def test_model_drops_old_content(server, trot):
    """v0 criterion: the request after `trot ctx drop` is smaller."""
    server.script = [run("seq 1 3000"), run("trot ctx drop 3"), say("ok")]
    assert trot("-p", "go").returncode == 0
    sizes = [len(json.dumps(request)) for request in server.requests]
    assert sizes[2] < sizes[1] - 10_000


def test_broken_transcript_is_rolled_back(server, trot):
    """v0 criterion: a broken transcript is rolled back and the model hears about it."""
    drop_first = (
        "import json,os; p=os.environ['T']; m=json.load(open(p)); json.dump(m[2:],open(p,'w'))"
    )
    server.script = [
        run("echo '[{' > $TROT_HOME/sessions/$TROT_SESSION/transcript.json"),
        run(f'T=$TROT_HOME/sessions/$TROT_SESSION/transcript.json python3 -c "{drop_first}"'),
        (400, {"message": "tool result without a call"}),
        say("ok"),
    ]
    result = trot("-p", "go")
    assert result.returncode == 0, result.stderr
    assert "not valid JSON" in server.requests[1][-1]["content"]
    assert "tool result without a call" in server.requests[3][-1]["content"]
    assert server.requests[3][1]["content"] == "go"
    assert result.stderr.count("rejected and undone") == 2


def test_limits_and_errors_have_exit_codes(server, trot):
    server.script = [run("true", text="so far")]
    result = trot("-p", "go", "--max-turns", "1")
    assert (result.returncode, result.stdout) == (3, "so far\n")
    assert "reached max_turns (1)" in result.stderr
    server.script = [(401, {"message": "bad key"})]
    result = trot("-p", "go")
    assert (result.returncode, result.stdout) == (1, "")
    assert "HTTP 401: bad key" in result.stderr


def test_resume(server, trot, home):
    server.script = [say("one"), say("two"), say("three")]
    first = trot("-p", "-", input="from stdin")
    session_id = re.search(r"session (\S+)", first.stderr).group(1)
    trot("--resume", "-p", "again")
    trot("--resume", session_id, "-p", "and again", "--model", "other")
    said = [m["content"] for m in server.requests[2] if not m["content"].startswith("[trot]")]
    assert said[1:] == ["from stdin", "one", "again", "two", "and again"]
    assert len(list((home / "sessions").iterdir())) == 1


def test_setup_mistakes(server, trot, home, monkeypatch):
    assert "prompt is empty" in trot("-p", " ").stderr
    assert "no session named nope" in trot("--resume", "nope", "-p", "x").stderr
    monkeypatch.delenv("OPENAI_API_KEY")
    assert "OPENAI_API_KEY is not set" in trot("-p", "x").stderr
    (home / "config.json").unlink()
    result = trot("-p", "x")
    assert "no model" in result.stderr and result.returncode == 2
    assert 'needs "prices"' in trot("-p", "x", "--model", "m", "--max-cost", "1").stderr


def test_terminate_kills_the_running_command(server, project):
    server.script = [run("echo $$ > pid; sleep 60")]
    process = subprocess.Popen([*TROT, "-p", "go"], cwd=project, stderr=subprocess.DEVNULL)
    pid = project / "pid"
    deadline = time.monotonic() + 10
    while not (pid.exists() and pid.read_text().strip()) and time.monotonic() < deadline:
        time.sleep(0.05)
    process.terminate()
    assert process.wait(10) == 130
    deadline = time.monotonic() + 5
    while running := living_processes(pid.read_text().strip()):
        assert time.monotonic() < deadline, running
        time.sleep(0.05)


def living_processes(group):
    """Members of a process group, without zombies that only wait to be cleaned up."""
    listing = subprocess.run(
        ["ps", "-A", "-o", "pgid=,stat=,comm="], capture_output=True, text=True
    )
    rows = [line.split(None, 2) for line in listing.stdout.splitlines()]
    return [row for row in rows if row[0] == group and not row[1].startswith("Z")]


class Terminal:
    """trot in a pseudo-terminal, as a person would use it."""

    def __init__(self, project, *args):
        self.master, slave = pty.openpty()
        self.process = subprocess.Popen(
            [*TROT, *args],
            cwd=project,
            stdin=slave,
            stdout=slave,
            stderr=slave,
            start_new_session=True,
        )
        os.close(slave)
        self.output = ""

    def expect(self, text, timeout=10):
        deadline = time.monotonic() + timeout
        while text not in self.output:
            assert time.monotonic() < deadline, f"no {text!r} in {self.output!r}"
            if select.select([self.master], [], [], 0.1)[0]:
                try:
                    self.output += os.read(self.master, 65536).decode()
                except OSError:
                    break
        assert text in self.output, self.output
        self.output = self.output.split(text, 1)[1]

    def type(self, text):
        os.write(self.master, text.encode())


def test_interactive(server, project):
    server.script = [
        say("Hello!"),
        run("sleep 1.5"),
        say("Saw it."),
        run("echo started; sleep 60"),
        say("Back."),
    ]
    terminal = Terminal(project)
    terminal.expect("> ")
    terminal.type("你好\nsecond line\n")
    terminal.expect("Hello!")
    terminal.expect("> ")
    assert server.requests[0][1]["content"] == "你好\nsecond line"

    terminal.type("wait\n")
    terminal.expect("$ sleep 1.5")
    terminal.type("typed meanwhile\n")
    terminal.expect("Saw it.")
    assert {"role": "user", "content": "typed meanwhile"} in server.requests[2]

    terminal.expect("> ")
    terminal.type("long\n")
    terminal.expect("$ echo started")
    time.sleep(0.5)
    os.kill(terminal.process.pid, signal.SIGINT)
    terminal.expect("interrupted by the user")
    terminal.expect("> ")
    terminal.type("go on\n")
    terminal.expect("Back.")
    terminal.expect("> ")
    terminal.type("\x04")
    terminal.expect("trot --resume")
    assert terminal.process.wait(5) == 0


def test_terminate_quits_interactive_mode(server, project):
    terminal = Terminal(project)
    terminal.expect("> ")
    terminal.process.terminate()
    assert terminal.process.wait(5) == 130


def test_interactive_accepts_piped_input(server, trot):
    server.script = [say("ok")]
    result = trot(input="hi\n")
    assert result.returncode == 0 and "ok" in result.stdout and not result.stderr


class Program:
    """trot --json, as an editor runs it."""

    def __init__(self, project, *args):
        self.process = subprocess.Popen(
            [*TROT, "--json", *args],
            cwd=project,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        self.buffer = b""

    def send(self, text):
        self.write(json.dumps({"type": "message", "text": text}) + "\n")

    def write(self, data):
        self.process.stdin.write(data.encode())
        self.process.stdin.flush()

    def next(self, timeout=10):
        deadline = time.monotonic() + timeout
        while b"\n" not in self.buffer:
            left = deadline - time.monotonic()
            assert left > 0, f"no event after {self.buffer!r}"
            if select.select([self.process.stdout], [], [], left)[0]:
                data = os.read(self.process.stdout.fileno(), 65536)
                assert data, "trot closed its output"
                self.buffer += data
        line, self.buffer = self.buffer.split(b"\n", 1)
        return json.loads(line)

    def until(self, kind):
        """The events up to and including the next one of this type."""
        events = [self.next()]
        while events[-1]["type"] != kind:
            events.append(self.next())
        return events


def kinds(events):
    """The types of the events, with the chunks of one text counted once."""
    types = []
    for event in events:
        if not (types and event["type"] == types[-1] == "text"):
            types.append(event["type"])
    return types


def test_json_lines(server, project):
    server.script = [
        run("echo hi", text="Looking."),
        say("Hello!"),
        run("sleep 1.5"),
        say("Saw it."),
        run("echo started; sleep 60"),
        say("Back."),
    ]
    program = Program(project)
    start = program.next()
    assert (start["type"], start["model"]) == ("session", "test/model")
    assert Path(start["cwd"]).samefile(project) and Path(start["transcript"]).exists()

    program.send("你好\nsecond line")
    events = program.until("done")
    assert kinds(events) == ["user", "text", "tool", "result", "meter", "text", "meter", "done"]
    assert events[0] == {"type": "user", "text": "你好\nsecond line"}
    assert server.requests[0][1]["content"] == "你好\nsecond line"
    assert {"type": "tool", "command": "echo hi"} in events
    assert [e for e in events if e["type"] == "result"][0]["text"].startswith("hi\n[exit code 0")
    assert events[-1] == {"type": "done", "status": "done", "text": "Hello!", "detail": ""}

    program.send("wait")
    assert program.until("tool")[-1]["command"] == "sleep 1.5"
    program.send("typed meanwhile")
    events = program.until("done")
    assert {"type": "user", "text": "typed meanwhile"} in events
    assert {"role": "user", "content": "typed meanwhile"} in server.requests[3]

    program.send("long")
    program.until("tool")
    time.sleep(0.5)
    program.process.send_signal(signal.SIGINT)
    events = program.until("done")
    assert "interrupted by the user and killed" in events[-3]["text"]
    done = events[-1]
    assert (done["status"], done["detail"]) == ("interrupted", "interrupted by the user")

    program.send("go on")
    assert program.until("done")[-1]["text"] == "Back."
    program.process.stdin.close()
    assert program.process.wait(5) == 0
    assert program.process.stderr.read() == b""


def test_json_ignores_input_that_is_not_a_message(server, project):
    server.script = [say("ok")]
    program = Program(project)
    program.next()
    program.write('not json\n{"type": "stop"}\n\n{"type": "message", "text": " "}\n')
    program.send("hi")
    assert program.until("done")[0] == {"type": "user", "text": "hi"}
    program.process.stdin.close()
    assert program.process.wait(5) == 0
    assert program.process.stderr.read().decode().count("ignored input") == 2


def test_json_stops_when_nobody_reads(server, project):
    server.script = [run("sleep 1"), say("unread")]
    program = Program(project)
    transcript = Path(program.next()["transcript"])
    program.send("go")
    program.until("tool")
    program.process.stdout.close()
    assert program.process.wait(10) == 130
    assert b"Error" not in program.process.stderr.read()
    tool = [m for m in json.loads(transcript.read_text()) if m["role"] == "tool"]
    assert "[exit code 0" in tool[0]["content"]
    assert len(server.requests) == 1


def test_json_quits_when_terminated(server, project, trot):
    program = Program(project)
    program.next()
    program.process.terminate()
    assert program.process.wait(5) == 130
    assert "not allowed with" in trot("--json", "-p", "x").stderr


def test_output_cannot_control_the_terminal():
    assert clean("a\x1b[2Jb\tc\n\x9bd") == "a[2Jb\tc\nd"


def test_session_shim_ignores_project_files(session, project):
    (project / "json.py").write_text("raise SystemExit('shadowed')")
    result = subprocess.run(
        [session.bin_dir / "trot", "--version"], cwd=project, capture_output=True, text=True
    )
    assert result.stdout.startswith("trot "), result.stderr
    assert isinstance(session, Session)
