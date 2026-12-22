"""trot ctx: look at and edit the context of a session.

The model runs this through bash, as a separate process from the loop. It changes only the
transcript file; the loop notices the change and uses it for the next model call. An edit
that would break the pairing of tool calls and results is completed or refused here, before
anything is written.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from trot.meter import estimate_tokens
from trot.session import (
    Message,
    Session,
    SessionError,
    TranscriptError,
    call_ids,
    digest,
    parse_transcript,
    to_json,
    write_atomic,
)

SUMMARY_WIDTH = 80


class CtxError(Exception):
    """A request that cannot be carried out, with a message that says why."""


# --- reading --------------------------------------------------------------------------


def text_of(message: Message) -> str:
    content = message.get("content")
    if content is None:
        return ""
    return content if isinstance(content, str) else json.dumps(content, ensure_ascii=False)


def describe_call(call: dict) -> str:
    function = call.get("function") or {}
    arguments = function.get("arguments", "")
    try:
        parsed = json.loads(arguments)
        if set(parsed) <= {"command", "timeout"}:
            return parsed["command"]
    except (ValueError, TypeError, KeyError):
        pass
    return f"{function.get('name')} {arguments}"


def summary(message: Message) -> str:
    parts = [text_of(message)]
    if call_ids(message):
        parts += ["$ " + describe_call(call) for call in message["tool_calls"]]
    line = " ".join(" ".join(parts).split())
    return line if len(line) <= SUMMARY_WIDTH else line[: SUMMARY_WIDTH - 1] + "…"


def ls(messages: list[Message]) -> str:
    sizes = [estimate_tokens(message) for message in messages]
    lines = [f"{'#':>4}  {'role':<9}  {'~tokens':>8}  summary"]
    for number, (message, size) in enumerate(zip(messages, sizes, strict=True), 1):
        lines.append(f"{number:>4}  {message['role']:<9}  {size:>8,}  {summary(message)}")
    lines.append(f"{len(messages)} messages, ~{sum(sizes):,} tokens")
    return "\n".join(lines)


def show(messages: list[Message], number: int) -> str:
    message = messages[check_number(messages, number) - 1]
    parts = [text_of(message)] if text_of(message) else []
    if call_ids(message):
        parts += ["$ " + describe_call(call) for call in message["tool_calls"]]
    return "\n".join(parts)


# --- editing --------------------------------------------------------------------------


def check_number(messages: list[Message], number: int) -> int:
    if not 1 <= number <= len(messages):
        raise CtxError(f"there is no message {number}; there are {len(messages)}")
    return number


def parse_ranges(messages: list[Message], specs: list[str]) -> set[int]:
    numbers: set[int] = set()
    for spec in specs:
        first, dash, last = spec.partition("-")
        try:
            start = int(first)
            end = int(last) if dash else start
        except ValueError:
            raise CtxError(f"{spec!r} is not a message number or a range like 3-7") from None
        if end < start:
            raise CtxError(f"the range {spec} ends before it starts")
        check_number(messages, start), check_number(messages, end)
        numbers.update(range(start, end + 1))
    return numbers


def results_of(messages: list[Message], number: int) -> dict[str, int]:
    """Call id → number of its result, for the assistant message with this number.

    Results directly follow their calls. Ids are only looked up there, since some APIs
    use the same ids again in later replies.
    """
    ids = call_ids(messages[number - 1])
    found: dict[str, int] = {}
    for index in range(number, len(messages)):
        if messages[index]["role"] != "tool":
            break
        call_id = messages[index].get("tool_call_id")
        if call_id in ids:
            found[call_id] = index + 1
    return found


def running_messages(messages: list[Message]) -> set[int]:
    """The message whose tool calls are still running, and the results it already has."""
    for number in range(len(messages), 0, -1):
        ids = call_ids(messages[number - 1])
        if ids:
            results = results_of(messages, number)
            return set() if len(results) == len(set(ids)) else {number, *results.values()}
    return set()


def check_not_running(messages: list[Message], numbers: set[int]) -> None:
    clash = sorted(numbers & running_messages(messages))
    if clash:
        raise CtxError(
            f"message {clash[0]} belongs to the tool call that is running now and cannot be "
            "changed until it has finished; nothing was changed"
        )


def without_calls(message: Message, removed: set[str]) -> Message | None:
    """The assistant message without some of its calls, or None if nothing is left."""
    message = dict(message)
    kept = [call for call in message["tool_calls"] if str(call.get("id")) not in removed]
    details = message.get("reasoning_details")
    if kept:
        message["tool_calls"] = kept
        if isinstance(details, list):
            message["reasoning_details"] = [
                d for d in details if not (isinstance(d, dict) and d.get("id") in removed)
            ]
        return message
    # Reasoning that led to calls which are gone has nothing left to explain.
    for key in (
        "tool_calls",
        "reasoning",
        "reasoning_content",
        "reasoning_details",
        "response_items",
    ):
        message.pop(key, None)
    return message if text_of(message).strip() else None


def drop(messages: list[Message], specs: list[str]) -> tuple[list[Message], str]:
    asked = parse_ranges(messages, specs)
    check_not_running(messages, asked)
    gone = set(asked)
    changed: dict[int, Message] = {}
    for number, message in enumerate(messages, 1):
        if not call_ids(message):
            continue
        results = results_of(messages, number)
        if number in asked:
            gone.update(results.values())
            continue
        removed = {call_id for call_id, result in results.items() if result in asked}
        if removed:
            rest = without_calls(message, removed)
            if rest is None:
                gone.add(number)
            else:
                changed[number] = rest
    kept = [changed.get(n, m) for n, m in enumerate(messages, 1) if n not in gone]
    if not kept or kept[0]["role"] != "user":
        raise CtxError(
            "the first message left would not be a user message, which chat APIs require; "
            "keep one user message before the rest. Nothing was changed"
        )
    report = f"dropped {format_numbers(gone)}"
    if gone - asked:
        report += f" (including {format_numbers(gone - asked)}, the other half of a dropped pair)"
    if changed:
        report += f"; removed the calls of dropped results from {format_numbers(set(changed))}"
    return kept, report


def replace(messages: list[Message], number: int, text: str) -> tuple[list[Message], str]:
    check_number(messages, number)
    check_not_running(messages, {number})
    if not text.strip():
        raise CtxError("the new text is empty; use drop to remove a message")
    edited = [*messages]
    edited[number - 1] = {**messages[number - 1], "content": text}
    report = f"replaced message {number}"
    calls = call_ids(messages[number - 1])
    if calls:
        report += f"; its {len(calls)} tool call(s) are unchanged"
    return edited, report


def format_numbers(numbers: set[int]) -> str:
    """{3, 4, 5, 9} → 3-5, 9"""
    spans: list[list[int]] = []
    for number in sorted(numbers):
        if spans and number == spans[-1][1] + 1:
            spans[-1][1] = number
        else:
            spans.append([number, number])
    return ", ".join(f"{a}" if a == b else f"{a}-{b}" for a, b in spans)


# --- files ----------------------------------------------------------------------------


def save(session: Session, operation: str, before: list[Message], after: list[Message]) -> None:
    session.record_edit(operation, before=before, length=len(after), digest=digest(after))
    write_atomic(session.transcript, to_json(after))


def undo(session: Session, messages: list[Message]) -> tuple[list[Message], str]:
    """Take back the last edit, keeping every message added after it."""
    records = session.edit_records()
    record = json.loads(records[-1].read_text(encoding="utf-8")) if records else {}
    if record.get("operation") not in ("drop", "replace"):
        raise CtxError("there is no edit to undo; only the last one can be undone")
    length = record["length"]
    if digest(messages[:length]) != record["digest"]:
        raise CtxError("the context was changed in another way since the last edit; not undone")
    return record["before"] + messages[length:], f"undid the last {record['operation']}"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="trot ctx", description="Look at and edit the context of a session."
    )
    parser.add_argument("--session", help="session id (default: the one this command runs in)")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("ls", help="list messages with their number, role and size")
    show_parser = commands.add_parser("show", help="print one message in full")
    show_parser.add_argument("number", type=int)
    drop_parser = commands.add_parser(
        "drop", help="remove messages; a tool call and its result always go together"
    )
    drop_parser.add_argument("messages", nargs="+", metavar="N|N-M")
    replace_parser = commands.add_parser("replace", help="put other text in place of a message")
    replace_parser.add_argument("number", type=int)
    replace_parser.add_argument("--file", required=True, help="file with the text; - for stdin")
    commands.add_parser("undo", help="take back the last drop or replace")
    return parser


def read_text(name: str) -> str:
    try:
        data = sys.stdin.buffer.read() if name == "-" else Path(name).read_bytes()
    except OSError as error:
        raise CtxError(f"cannot read {name}: {error.strerror}") from error
    return data.decode("utf-8", "replace")


def main(argv: list[str]) -> int:
    args = build_parser().parse_args(argv)
    try:
        session_id = args.session or os.environ.get("TROT_SESSION")
        if not session_id:
            raise CtxError("no session: pass --session <id>")
        # The loop holds the session's lock while its commands run, so this does not open it.
        session = Session(session_id)
        if "/" in session_id or not session.transcript.exists():
            raise CtxError(f"no session named {session_id}")
        messages = parse_transcript(session.transcript.read_bytes())

        if args.command == "ls":
            print(ls(messages))
            return 0
        if args.command == "show":
            print(show(messages, args.number))
            return 0
        if args.command == "drop":
            after, report = drop(messages, args.messages)
        elif args.command == "replace":
            after, report = replace(messages, args.number, read_text(args.file))
        else:
            after, report = undo(session, messages)
        save(session, args.command, messages, after)
        sizes = [sum(map(estimate_tokens, side)) for side in (messages, after)]
        print(
            f"{report}. {len(messages)} → {len(after)} messages, "
            f"~{sizes[0]:,} → ~{sizes[1]:,} tokens, from the next model call on."
        )
        if len(after) != len(messages):
            print("Messages after the change have new numbers.")
        return 0
    except (CtxError, SessionError, TranscriptError) as error:
        print(f"trot ctx: {error}", file=sys.stderr)
        return 1
