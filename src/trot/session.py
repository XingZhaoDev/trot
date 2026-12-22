"""Sessions on disk: directories, config, and a transcript that can be rolled back.

Two directories belong to a session:

    ~/.trot/sessions/<id>/   what the model may see
        transcript.json      the messages sent to the API, as a plain JSON list
        config.json          the settings the session runs with
        log/                 full output of every command
        bin/trot             puts this trot on the PATH of the model's commands
    ~/.trot/archive/<id>/    for people
        baseline.json        the version to roll back to
        state.json           counters that survive a restart
        edits/               the context as it was before each edit

The *baseline* is the last message list the API accepted plus everything trot itself
appended since. The transcript counts as edited when its hash differs from the
baseline's, whoever changed it and however they did it.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import secrets
import shlex
import sys
import tempfile
import time
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Any

Message = dict[str, Any]

HARNESS_PREFIX = "[trot] "
NOT_RUN = HARNESS_PREFIX + "Not executed, or stopped before it finished: no result was recorded."
ROLES = {"user", "assistant", "tool"}


class SessionError(Exception):
    """A problem to report to the person running trot."""


class TranscriptError(Exception):
    """The transcript file cannot be read as a list of messages."""


# --- small file helpers ---------------------------------------------------------------


def to_json(value: Any, indent: int | None = 1) -> str:
    text = json.dumps(value, ensure_ascii=False, indent=indent)
    # Models and terminals can produce half of a surrogate pair, which UTF-8 cannot
    # encode. A UTF-16 round trip joins matching halves and replaces lone ones.
    return text.encode("utf-16", "surrogatepass").decode("utf-16", "replace")


def write_atomic(path: Path, text: str) -> None:
    """Replace a file in one step, so that a crash never leaves half a file."""
    handle, temp = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as file:
            file.write(text)
        os.replace(temp, path)
    except BaseException:
        Path(temp).unlink(missing_ok=True)
        raise


def digest(messages: list[Message]) -> str:
    return hashlib.sha256(json.dumps(messages, sort_keys=True).encode()).hexdigest()


def trot_home() -> Path:
    return Path(os.environ.get("TROT_HOME") or Path.home() / ".trot").expanduser().absolute()


# --- config ---------------------------------------------------------------------------

NUMBERS = (
    "context_window",
    "max_output_tokens",
    "max_cost_usd",
    "max_turns",
    "max_retries",
    "max_output_bytes",
)


@dataclass
class Prices:
    """US dollars per million tokens."""

    input: float
    output: float
    cached_input: float | None = None
    cache_write: float | None = None


@dataclass
class Config:
    model: str = ""
    base_url: str = "https://api.openai.com/v1"
    api_key_env: str | None = "OPENAI_API_KEY"
    api: str | None = None
    """responses or chat. By default, responses for OpenAI itself and chat for the rest."""
    context_window: int | None = None
    max_output_tokens: int | None = None
    prices: Prices | None = None
    max_cost_usd: float | None = None
    max_turns: int | None = None
    max_retries: int = 5
    max_output_bytes: int = 30_000
    pass_env: list[str] = field(default_factory=list)
    extra_body: dict[str, Any] = field(default_factory=dict)
    cwd: str = ""

    @classmethod
    def from_dict(cls, data: Any, source: str = "config") -> Config:
        if not isinstance(data, dict):
            raise SessionError(f"{source}: expected a JSON object")
        unknown = set(data) - {f.name for f in fields(cls)}
        if unknown:
            raise SessionError(f"{source}: unknown setting: {', '.join(sorted(unknown))}")
        data = dict(data)
        if data.get("prices") is not None:
            try:
                data["prices"] = Prices(**data["prices"])
            except TypeError as error:
                raise SessionError(
                    f"{source}: prices needs input and output, and may have "
                    "cached_input and cache_write"
                ) from error
        config = cls(**data)
        if config.api not in (None, "responses", "chat"):
            raise SessionError(f'{source}: api must be "responses" or "chat"')
        for name in NUMBERS:
            value = getattr(config, name)
            if value is not None and (
                isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0
            ):
                raise SessionError(f"{source}: {name} must be a number, not {value!r}")
        return config

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise SessionError(f"cannot read {path}: {error}") from error


def load_user_config() -> dict[str, Any]:
    path = trot_home() / "config.json"
    if not path.exists():
        return {}
    data = read_json(path)
    Config.from_dict(data, str(path))  # report mistakes with the file's name
    return data


# --- messages -------------------------------------------------------------------------


def user_message(text: str) -> Message:
    return {"role": "user", "content": text}


def harness_message(text: str) -> Message:
    """A line from trot itself. Chat APIs have no role for it, so it is sent as the user."""
    return user_message(HARNESS_PREFIX + text)


def tool_message(call_id: str, text: str) -> Message:
    return {"role": "tool", "tool_call_id": call_id, "content": text}


def call_ids(message: Message) -> list[str]:
    """Ids of the tool calls in a message; empty for any other message."""
    if message.get("role") != "assistant":
        return []
    calls = message.get("tool_calls")
    if not isinstance(calls, list):
        return []
    return [str(call.get("id")) for call in calls if isinstance(call, dict)]


def fill_missing_results(messages: list[Message]) -> list[Message]:
    """Give every tool call a result, as chat APIs require."""
    filled: list[Message] = []
    index = 0
    while index < len(messages):
        message = messages[index]
        filled.append(message)
        index += 1
        waiting = call_ids(message)
        while waiting and index < len(messages) and messages[index].get("role") == "tool":
            answered = messages[index].get("tool_call_id")
            waiting = [call_id for call_id in waiting if call_id != answered]
            filled.append(messages[index])
            index += 1
        filled.extend(tool_message(call_id, NOT_RUN) for call_id in waiting)
    return filled


def parse_transcript(raw: bytes) -> list[Message]:
    """Check only the shape. Whether the messages make sense is for the API to say."""
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError) as error:
        raise TranscriptError(f"transcript.json is not valid JSON ({error})") from error
    if not isinstance(data, list):
        raise TranscriptError("transcript.json is not a list of messages")
    for number, message in enumerate(data, 1):
        if not isinstance(message, dict) or message.get("role") not in ROLES:
            raise TranscriptError(
                f"message {number} in transcript.json is not an object whose role is "
                "user, assistant or tool"
            )
    return data


# --- session --------------------------------------------------------------------------


class Session:
    """One conversation. Use create() or open(), not the constructor."""

    def __init__(self, session_id: str):
        self.id = session_id
        self.dir = trot_home() / "sessions" / session_id
        self.archive = trot_home() / "archive" / session_id
        self.transcript = self.dir / "transcript.json"
        self.log_dir = self.dir / "log"
        self.bin_dir = self.dir / "bin"
        self.edits_dir = self.archive / "edits"
        self.config = Config()
        self.state: dict[str, Any] = {}
        self.baseline: list[Message] = []
        self._lock: Any = None

    @classmethod
    def create(cls, config: Config) -> Session:
        session = cls(time.strftime("%Y%m%d-%H%M%S-") + secrets.token_hex(2))
        session.config = config
        trot_home().mkdir(mode=0o700, parents=True, exist_ok=True)
        for folder in (session.log_dir, session.bin_dir, session.edits_dir):
            folder.mkdir(parents=True)
        session._acquire()
        session.save_config()
        session.save_state()
        session._write_transcript([])
        session._write_baseline([])
        session._write_shim()
        return session

    @classmethod
    def open(cls, session_id: str) -> Session:
        session = cls(session_id)
        if "/" in session_id or not (session.dir.is_dir() and session.archive.is_dir()):
            raise SessionError(f"no session named {session_id}")
        session._acquire()
        session.config = Config.from_dict(
            read_json(session.dir / "config.json"), str(session.dir / "config.json")
        )
        session.state = read_json(session.archive / "state.json")
        session.baseline = read_json(session.archive / "baseline.json")
        session._write_shim()  # trot may have been reinstalled somewhere else
        return session

    @staticmethod
    def latest(cwd: str) -> str:
        """The newest session that was started in this directory."""
        for folder in sorted((trot_home() / "sessions").glob("*/"), reverse=True):
            try:
                if read_json(folder / "config.json").get("cwd") == cwd:
                    return folder.name
            except SessionError:
                continue
        raise SessionError("no earlier session was started in this directory")

    def close(self) -> None:
        if self._lock:
            self._lock.close()
            self._lock = None

    def _acquire(self) -> None:
        self._lock = open(self.archive / "lock", "w")
        try:
            fcntl.flock(self._lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            self.close()
            raise SessionError(f"session {self.id} is open in another trot") from None

    def _write_shim(self) -> None:
        # -P keeps the project's own files from shadowing trot or its imports.
        shim = self.bin_dir / "trot"
        write_atomic(shim, f'#!/bin/sh\nexec {shlex.quote(sys.executable)} -P -m trot "$@"\n')
        shim.chmod(0o755)

    def save_config(self) -> None:
        write_atomic(self.dir / "config.json", to_json(self.config.to_dict()))

    def save_state(self) -> None:
        write_atomic(self.archive / "state.json", to_json(self.state))

    def _write_transcript(self, messages: list[Message]) -> None:
        write_atomic(self.transcript, to_json(messages))

    def _write_baseline(self, messages: list[Message]) -> None:
        # Keep what the file says, not what was passed in: writing may repair text.
        text = to_json(messages)
        write_atomic(self.archive / "baseline.json", text)
        self.baseline = json.loads(text)

    def read(self) -> list[Message]:
        """The transcript as it is on disk now. Raises TranscriptError if it is broken."""
        try:
            return parse_transcript(self.transcript.read_bytes())
        except OSError as error:
            raise TranscriptError(f"transcript.json cannot be read ({error})") from error

    def is_edited(self) -> bool:
        try:
            return digest(self.read()) != digest(self.baseline)
        except TranscriptError:
            return True

    def append(self, *messages: Message) -> None:
        """Add messages after whatever the transcript holds now, keeping any edit."""
        try:
            current = self.read()
        except TranscriptError:
            pass  # Leave the broken file for load to report; the baseline has the message.
        else:
            self._write_transcript([*current, *messages])
        self._write_baseline([*self.baseline, *messages])

    def load(self) -> list[Message]:
        """The messages to send next, with a result for every tool call."""
        current = self.read()
        filled = fill_missing_results(current)
        if len(filled) != len(current):
            self._write_transcript(filled)
        filled_baseline = fill_missing_results(self.baseline)
        if len(filled_baseline) != len(self.baseline):
            self._write_baseline(filled_baseline)
        return filled

    def accept(self, messages: list[Message]) -> None:
        """Record that the API took these messages. Call before appending its reply."""
        if digest(messages) != digest(self.baseline):
            self._write_baseline(messages)

    def rollback(self, reason: str) -> None:
        """Drop the edit, return to the baseline, and leave a note for the model."""
        try:
            rejected = self.transcript.read_text(encoding="utf-8", errors="replace")
        except OSError:
            rejected = None
        self.record_edit("rejected", reason=reason, rejected=rejected)
        self.state["rollbacks"] = self.state.get("rollbacks", 0) + 1
        self.save_state()
        note = harness_message(
            f"The edited transcript was rejected: {reason}. The edit was undone; everything "
            "else said and done since is still here."
        )
        self._write_baseline([*fill_missing_results(self.baseline), note])
        self._write_transcript(self.baseline)

    # Archive of edits. trot ctx writes here as well, from its own process.

    def edit_records(self) -> list[Path]:
        return sorted(self.edits_dir.glob("*.json"))

    def record_edit(self, operation: str, **details: Any) -> None:
        records = self.edit_records()
        number = int(records[-1].name.split("-")[0]) + 1 if records else 1
        details = {"operation": operation, "time": time.strftime("%Y-%m-%d %H:%M:%S"), **details}
        write_atomic(self.edits_dir / f"{number:05d}-{operation}.json", to_json(details))
