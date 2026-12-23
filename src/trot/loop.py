"""The agent loop: call the model, run what it asks for, write it down, repeat."""

from __future__ import annotations

import json
import math
import random
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal

from trot.meter import Meter, estimate_messages, estimate_tokens
from trot.providers.base import Provider, ProviderError, Reply, Usage
from trot.session import (
    HARNESS_PREFIX,
    Message,
    Session,
    TranscriptError,
    digest,
    harness_message,
    tool_message,
    user_message,
)
from trot.tools import bash

MAX_EMPTY_RETRIES = 2
MAX_BACKOFF = 60.0
MAX_RETRY_AFTER = 300.0

Status = Literal["done", "max_turns", "max_cost", "context_full", "interrupted", "error"]


@dataclass
class Outcome:
    status: Status
    text: str
    """The last thing the model said."""
    detail: str = ""
    """Why the run stopped, for a person. Empty when it simply finished."""


class Events:
    """What a user interface can show while the loop runs. Every method may be ignored."""

    def user(self, text: str) -> None:
        """A message from the user has been added to the conversation."""

    def text(self, chunk: str) -> None: ...
    def tool(self, command: str) -> None: ...
    def result(self, text: str) -> None: ...
    def notice(self, text: str) -> None: ...
    def meter(self, line: str) -> None: ...


class Agent:
    def __init__(
        self,
        session: Session,
        provider: Provider,
        system: str = "",
        events: Events | None = None,
        inbox: Callable[[], list[str]] = list,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self.session = session
        self.config = session.config
        self.provider = provider
        self.system = system
        self.events = events or Events()
        self.inbox = inbox
        """Returns what the user typed since it was last called."""
        self.sleep = sleep
        self.last_text = ""
        self.meter = Meter.from_dict(session.state.get("meter", {}))
        self._clock = 0.0

    def run(self, prompt: str) -> Outcome:
        """Work on one message from the user until the model answers without a tool call."""
        if self.config.max_cost_usd is not None and not self.config.prices:
            return self._stop("error", "max_cost_usd needs prices in the config to count with")
        self.last_text = ""
        self._clock = time.monotonic()
        self.session.append(user_message(prompt))
        try:
            self.events.user(prompt)
            while True:
                outcome = self._turn()
                if outcome:
                    return outcome
        except KeyboardInterrupt:
            return self._stop("interrupted", "interrupted by the user")
        except ProviderError as error:
            if error.kind == "context_full":
                return self._stop(
                    "context_full",
                    f"the context no longer fits in the model's window ({error}). Make room with "
                    f"`trot ctx --session {self.session.id} drop ...`, then resume the session",
                )
            return self._stop("error", str(error))
        finally:
            self._save_meter()

    def _stop(self, status: Status, detail: str = "") -> Outcome:
        return Outcome(status, self.last_text, detail)

    def _save_meter(self) -> None:
        now = time.monotonic()
        self.meter.seconds += now - self._clock
        self._clock = now
        self.session.state["meter"] = self.meter.to_dict()
        self.session.save_state()

    def _turn(self) -> Outcome | None:
        """One model call and the tool calls in its reply. None means: go on."""
        limit = self.meter.limit_reached(self.config)
        if limit == "max_turns":
            return self._stop("max_turns", f"reached max_turns ({self.config.max_turns})")
        if limit == "max_cost":
            return self._stop("max_cost", f"reached max_cost_usd (${self.config.max_cost_usd:.2f})")
        for text in self.inbox():
            self.session.append(user_message(text))
            self.events.user(text)
        try:
            messages = self.session.load()
        except TranscriptError as error:
            self._rollback(str(error))
            return None
        edited = digest(messages) != digest(self.session.baseline)
        if edited:
            before = len(self.session.baseline)
            self.events.notice(f"context edited: {before} → {len(messages)} messages")

        try:
            reply = self._call(messages)
        except ProviderError as error:
            if error.kind == "rejected" and edited:
                self._rollback(str(error))
                return None
            raise

        self.session.accept(messages)
        self.meter.turns += 1
        commands = [parse_call(call) for call in reply.tool_calls]
        self.session.append(reply.message)
        if reply.text:
            self.last_text = reply.text
        interrupted = self._run_tools(commands)
        if reply.finish_reason == "length":
            self.session.append(
                harness_message("The reply above was cut off at the output length limit.")
            )
        self._add_meter_line(messages, reply)
        if interrupted:
            return self._stop("interrupted", "interrupted by the user")
        if reply.tool_calls or reply.finish_reason == "length":
            return None
        return self._stop("done")

    def _add_meter_line(self, sent: list[Message], reply: Reply) -> None:
        # The API counted the messages it was sent. Correct that count by the estimated size
        # of everything that changed since: the reply, tool results, and context edits.
        try:
            now = estimate_messages(self.session.read())
        except TranscriptError:
            now = estimate_messages(self.session.baseline)
        counted = self._usage_of(sent, reply).input_tokens
        self.meter.context_tokens = max(0, counted + now - estimate_messages(sent))
        self._save_meter()
        line = self.meter.line(self.config)
        self.session.append(harness_message(line))
        self.events.meter(line)

    def _usage_of(self, sent: list[Message], reply: Reply) -> Usage:
        """The reported usage, or an estimate, so that a budget holds without a report."""
        return reply.usage or Usage(
            estimate_tokens(self.system) + estimate_messages(sent),
            estimate_tokens(reply.message),
        )

    def _rollback(self, reason: str) -> None:
        self.session.rollback(reason)
        self.events.notice(f"context edit rejected and undone: {reason}")

    def _call(self, messages: list[Message]) -> Reply:
        """Call the model, retrying what is worth retrying."""
        failures = empty = 0
        while True:
            try:
                reply = self.provider.complete(
                    self.system, messages, [bash.SCHEMA], self.events.text
                )
            except ProviderError as error:
                wait = error.retry_after or 0
                if (
                    error.kind != "retry"
                    or failures >= self.config.max_retries
                    or wait > MAX_RETRY_AFTER
                ):
                    raise
                backoff = min(MAX_BACKOFF, 2.0**failures) * random.uniform(0.75, 1.25)
                failures += 1
                delay = max(wait, backoff)
                self.events.notice(
                    f"{error}; retry {failures} of {self.config.max_retries} in {delay:.0f}s"
                )
                self.sleep(delay)
                continue
            failures = 0
            self.meter.record(self._usage_of(messages, reply), self.config)
            if reply.text.strip() or reply.tool_calls:
                return reply
            empty += 1
            if empty > MAX_EMPTY_RETRIES:
                hint = ""
                if reply.finish_reason == "length":
                    hint = "; it reached the output limit first, so try a larger max_output_tokens"
                raise ProviderError("fatal", f"the model sent {empty} empty replies in a row{hint}")
            self.events.notice(f"empty reply; retry {empty} of {MAX_EMPTY_RETRIES}")

    def _run_tools(self, commands: list[Command]) -> bool:
        """Run the calls in order, saving each result. True if the user interrupted."""
        interrupted = False
        for command in commands:
            if interrupted:
                text = HARNESS_PREFIX + "Not executed: the user interrupted."
            elif command.problem:
                text = f"{HARNESS_PREFIX}Not executed: {command.problem}."
            else:
                self.events.tool(command.command)
                result = bash.run_bash(
                    command.command,
                    command.timeout,
                    self.config.cwd,
                    self.session.log_dir,
                    self._command_env(),
                    self.config.max_output_bytes,
                )
                text, interrupted = result.text, result.interrupted
            # Saved before it is shown, so that a failing display cannot lose the output.
            self.session.append(tool_message(command.call_id, text))
            self.events.result(text)
        return interrupted

    def _command_env(self) -> dict[str, str]:
        env = bash.command_env(self.config.pass_env)
        env["TROT_SESSION"] = self.session.id
        env["PATH"] = f"{self.session.bin_dir}:{env.get('PATH', '/usr/bin:/bin')}"
        return env


@dataclass
class Command:
    call_id: str
    command: str = ""
    timeout: float = bash.DEFAULT_TIMEOUT
    problem: str = ""


def parse_call(call: dict[str, Any]) -> Command:
    """Read a tool call. Mistakes become a problem to tell the model about."""
    function = call["function"]
    parsed = Command(call["id"])
    if function["name"] != "bash":
        parsed.problem = f"there is no tool named {function['name']}, only bash"
        return parsed
    try:
        arguments = json.loads(function["arguments"])
    except ValueError:
        # Some APIs refuse a history with broken JSON in it, so store the text as a string.
        function["arguments"] = json.dumps({"invalid_json": function["arguments"]})
        parsed.problem = "the arguments were not valid JSON"
        return parsed
    if not isinstance(arguments, dict) or not isinstance(arguments.get("command"), str):
        parsed.problem = "the arguments need a command, as a string"
        return parsed
    parsed.command = arguments["command"]
    timeout = arguments.get("timeout")
    if timeout is not None:
        number = isinstance(timeout, (int, float)) and not isinstance(timeout, bool)
        if not number or not math.isfinite(timeout) or timeout <= 0:
            parsed.problem = "timeout must be a number of seconds above 0"
            return parsed
        parsed.timeout = timeout
    return parsed
