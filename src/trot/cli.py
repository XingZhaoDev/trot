"""The command line: interactive mode, headless mode (-p), and `trot ctx`."""

from __future__ import annotations

import argparse
import codecs
import os
import queue
import re
import signal
import sys
import threading
from pathlib import Path
from typing import TextIO

from trot import __version__, ctx
from trot.loop import Agent, Events, Outcome
from trot.prompt import system_prompt
from trot.providers.select import make_provider
from trot.session import Config, Session, SessionError, load_user_config, trot_home

EXIT_CODES = {
    "done": 0,
    "error": 1,
    "max_turns": 3,
    "max_cost": 3,
    "context_full": 3,
    "interrupted": 130,
}
RESULT_LINES = 6
told_to_quit: list[int] = []
CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")


def clean(text: str) -> str:
    """Remove characters that would let output move the cursor or recolor the terminal."""
    return CONTROL.sub("", text)


class Screen(Events):
    """Shows a run. In headless mode everything but the final reply goes to stderr."""

    def __init__(self, out: TextIO, show_text: bool):
        self.out = out
        self.show_text = show_text
        self.color = out.isatty() and "NO_COLOR" not in os.environ
        self.mid_line = False

    def line(self, text: str, style: str = "2") -> None:
        if self.mid_line:
            print(file=self.out)
            self.mid_line = False
        text = clean(text)
        print(f"\x1b[{style}m{text}\x1b[0m" if self.color else text, file=self.out, flush=True)

    def text(self, chunk: str) -> None:
        chunk = clean(chunk)
        if self.show_text and chunk:
            print(chunk, end="", file=self.out, flush=True)
            self.mid_line = not chunk.endswith("\n")

    def tool(self, command: str) -> None:
        self.line(f"$ {command}", style="36")

    def result(self, text: str) -> None:
        lines = text.splitlines()
        if len(lines) > RESULT_LINES:
            hidden = len(lines) - RESULT_LINES
            lines = [f"… {hidden} more lines", *lines[-RESULT_LINES:]]
        self.line("\n".join("  " + line for line in lines))

    def notice(self, text: str) -> None:
        self.line(f"[trot] {text}", style="33")

    def meter(self, line: str) -> None:
        self.line(f"[trot] {line}")


class Typed:
    """Lines typed by the user, collected in the background so that a run can use them.

    Reads the file descriptor directly: a thread waiting inside sys.stdin holds a lock that
    makes Python abort at exit.
    """

    def __init__(self, descriptor: int):
        self.descriptor = descriptor
        self.lines: queue.Queue[str | None] = queue.Queue()
        self.ended = False
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self) -> None:
        decoder = codecs.getincrementaldecoder("utf-8")("replace")
        partial = ""
        while True:
            try:
                data = os.read(self.descriptor, 65536)
            except OSError:
                data = b""
            *lines, partial = (partial + decoder.decode(data)).split("\n")
            for line in lines:
                self.lines.put(line)
            if not data:
                if partial:
                    self.lines.put(partial)
                self.lines.put(None)
                return

    def _take(self, line: str | None) -> bool:
        if line is None or line.strip() == "/exit":
            self.ended = True
        return not self.ended

    def wait(self) -> str | None:
        """The next message, or None at the end. Lines pasted together stay together."""
        if self.ended:
            return None
        line = self.lines.get()
        lines = []
        while self._take(line):
            lines.append(line)
            try:
                line = self.lines.get(timeout=0.05)
            except queue.Empty:
                break
        return "\n".join(lines) if lines else None

    def waiting(self) -> list[str]:
        """What has been typed since the last look, as at most one message."""
        lines = []
        while not self.ended:
            try:
                line = self.lines.get_nowait()
            except queue.Empty:
                break
            if self._take(line):
                lines.append(line)
        text = "\n".join(lines).strip()
        return [text] if text else []


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="trot",
        description="A small, general coding agent. Commands run unsandboxed, as you.",
        epilog="`trot ctx --help` explains how to look at and edit a session's context.",
    )
    parser.add_argument("--version", action="version", version=f"trot {__version__}")
    parser.add_argument(
        "-p",
        "--prompt",
        help="headless: work on this prompt, print the last reply, exit; - reads it from stdin",
    )
    parser.add_argument("--model", help="model name, as the API knows it")
    parser.add_argument("--max-turns", type=int, metavar="N", help="model calls per session")
    parser.add_argument("--max-cost", type=float, metavar="USD", help="cost per session")
    parser.add_argument(
        "--resume",
        nargs="?",
        const="",
        metavar="ID",
        help="continue a session; without an id, the latest one started in this directory",
    )
    return parser


def open_session(args: argparse.Namespace) -> Session:
    """Settings come from the config file, or the resumed session; flags go first."""
    flags = {"model": args.model, "max_turns": args.max_turns, "max_cost_usd": args.max_cost}
    flags = {name: value for name, value in flags.items() if value is not None}
    if args.resume is None:
        config = Config.from_dict(load_user_config() | {"cwd": os.getcwd()} | flags)
        check_config(config)
        return Session.create(config)
    session = Session.open(args.resume or Session.latest(os.getcwd()))
    session.config = Config.from_dict(session.config.to_dict() | flags)
    check_config(session.config)
    session.save_config()
    return session


def check_config(config: Config) -> None:
    where = trot_home() / "config.json"
    if not config.model:
        raise SessionError(f'no model: pass --model, or set "model" in {where}')
    if config.max_cost_usd is not None and not config.prices:
        raise SessionError(f'a cost limit needs "prices" in {where} to count with')
    if config.api_key_env and not os.environ.get(config.api_key_env):
        raise SessionError(f"the environment variable {config.api_key_env} is not set")
    if not Path(config.cwd).is_dir():
        raise SessionError(f"the session's directory {config.cwd} does not exist")


def run_headless(session: Session, prompt: str) -> int:
    screen = Screen(sys.stderr, show_text=False)
    agent = Agent(
        session, make_provider(session.config), system_prompt(session, interactive=False), screen
    )
    outcome = agent.run(prompt)
    if outcome.text:
        print(outcome.text, flush=True)
    report(screen, outcome)
    screen.line(f"session {session.id}")
    return EXIT_CODES[outcome.status]


def run_interactive(session: Session) -> int:
    screen = Screen(sys.stdout, show_text=True)
    typed = Typed(sys.stdin.fileno())
    agent = Agent(
        session,
        make_provider(session.config),
        system_prompt(session, interactive=True),
        screen,
        inbox=typed.waiting,
    )
    screen.line(f"trot {__version__} · {session.config.model} · session {session.id}")
    screen.line("Ctrl-C stops a run, Ctrl-D or /exit quits. Commands run unsandboxed, as you.")
    while True:
        print("\n> ", end="", flush=True)
        try:
            prompt = typed.wait()
        except KeyboardInterrupt:
            if told_to_quit:
                break
            screen.line("\n(Ctrl-D or /exit quits)")
            continue
        if prompt is None:
            break
        if prompt.strip():
            report(screen, agent.run(prompt))
        if told_to_quit:
            break
    screen.line(f"\ncontinue with: trot --resume {session.id}")
    return EXIT_CODES["interrupted"] if told_to_quit else 0


def report(screen: Screen, outcome: Outcome) -> None:
    if outcome.detail:
        screen.notice(f"stopped: {outcome.detail}")


def stop_on_signal(number: int, frame: object) -> None:
    """Treat being told to quit like Ctrl-C, so that running commands are killed as well."""
    told_to_quit.append(number)
    raise KeyboardInterrupt


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["ctx"]:
        return ctx.main(argv[1:])
    args = build_parser().parse_args(argv)
    session = None
    try:
        prompt = args.prompt
        if prompt == "-":
            prompt = sys.stdin.buffer.read().decode("utf-8", "replace")
        if prompt is not None and not prompt.strip():
            raise SessionError("the prompt is empty")
        session = open_session(args)
        signal.signal(signal.SIGTERM, stop_on_signal)
        signal.signal(signal.SIGHUP, stop_on_signal)
        return run_interactive(session) if prompt is None else run_headless(session, prompt)
    except SessionError as error:
        print(f"trot: {error}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130
    finally:
        if session:
            session.close()
