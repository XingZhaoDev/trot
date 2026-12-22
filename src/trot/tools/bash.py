"""The one tool: run a bash command."""

from __future__ import annotations

import os
import re
import signal
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

DEFAULT_TIMEOUT = 120
MAX_LOG_BYTES = 200_000_000
KILL_GRACE = 2.0
SECRET_NAME = re.compile("KEY|TOKEN|SECRET", re.IGNORECASE)

SCHEMA: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "bash",
        "description": (
            "Run a command with bash and return its combined stdout and stderr, followed by "
            "its exit code and duration. Every call starts a new shell in the project "
            "directory, with no stdin. When the output is long, the middle is left out and "
            "the path of a file with the full output is given."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "command": {"type": "string", "description": "The command to run."},
                "timeout": {
                    "type": "number",
                    "description": (
                        "Seconds to wait before the command and everything it started are "
                        f"killed. Default {DEFAULT_TIMEOUT}; there is no upper limit."
                    ),
                },
            },
            "required": ["command"],
        },
    },
}


@dataclass
class BashResult:
    text: str
    """What the model sees."""
    interrupted: bool = False


def command_env(pass_env: list[str]) -> dict[str, str]:
    """The environment without anything that is named like a secret."""
    return {
        name: value
        for name, value in os.environ.items()
        if name in pass_env or not SECRET_NAME.search(name)
    }


def run_bash(
    command: str,
    timeout: float,
    cwd: str | Path,
    log_dir: Path,
    env: dict[str, str],
    max_output_bytes: int = 30_000,
) -> BashResult:
    log = log_dir / f"{len(list(log_dir.iterdir())) + 1:05d}.log"
    started = time.monotonic()
    interrupted = False
    ending = None
    # Output goes straight to a file: nothing to buffer here, and a server left running
    # in the background cannot hold a pipe open and block us.
    process = None
    try:
        with open(log, "wb") as output:
            process = subprocess.Popen(
                ["bash", "-c", command],
                cwd=cwd,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=output,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        while ending is None:
            left = started + timeout - time.monotonic()
            try:
                process.wait(max(0, min(left, 0.1)))
                break
            except subprocess.TimeoutExpired:
                if left <= 0:
                    ending = f"timed out after {timeout:g}s and was killed"
                elif log.stat().st_size > MAX_LOG_BYTES:
                    ending = f"killed: more than {MAX_LOG_BYTES // 1_000_000} MB of output"
        if ending:
            kill_group(process)
    except KeyboardInterrupt:
        interrupted = True
        ending = "interrupted by the user and killed"
        if process:
            kill_group(process)
    except (OSError, ValueError) as error:
        if process:
            raise
        return BashResult(f"[could not start: {error}]")
    seconds = time.monotonic() - started
    if ending is None:
        code = process.returncode
        ending = f"exit code {code}" if code >= 0 else f"killed by {signal_name(-code)}"
    body = read_output(log, max_output_bytes)
    if not body:
        body = "(no output)\n"
    elif not body.endswith("\n"):
        body += "\n"
    return BashResult(f"{body}[{ending} · {seconds:.1f}s]", interrupted)


def kill_group(process: subprocess.Popen) -> None:
    """Ask the command and its children to stop, then make them."""
    for sig, wait in ((signal.SIGTERM, KILL_GRACE), (signal.SIGKILL, None)):
        try:
            os.killpg(process.pid, sig)
        except (ProcessLookupError, PermissionError):
            pass
        try:
            process.wait(wait)
        except subprocess.TimeoutExpired:
            continue
    # The loop always reaches SIGKILL, so children that outlived bash are gone as well.


def signal_name(number: int) -> str:
    try:
        return signal.Signals(number).name
    except ValueError:
        return f"signal {number}"


def read_output(log: Path, limit: int) -> str:
    """The whole output, or its start and end around a note saying where the rest is."""
    size = log.stat().st_size
    with open(log, "rb") as file:
        if size <= limit:
            return file.read().decode("utf-8", "replace")
        half = limit // 2
        head = file.read(half)
        file.seek(size - half)
        tail = file.read(half)
    head = head[: len(head) - partial_character(head)]
    while tail and tail[0] & 0xC0 == 0x80 and len(tail) > half - 3:
        tail = tail[1:]
    omitted = size - len(head) - len(tail)
    return (
        head.decode("utf-8", "replace")
        + f"\n[... {omitted:,} bytes left out; full output: {log} ...]\n"
        + tail.decode("utf-8", "replace")
    )


def partial_character(data: bytes) -> int:
    """How many bytes at the end belong to a UTF-8 character that was cut off."""
    for back in range(1, min(3, len(data)) + 1):
        byte = data[-back]
        if byte & 0xC0 == 0x80:
            continue
        needed = 4 if byte >= 0xF0 else 3 if byte >= 0xE0 else 2 if byte >= 0xC0 else 1
        return back if needed > back else 0
    return 0
