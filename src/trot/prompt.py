"""Fills in the system prompt. Its wording lives in prompt.md."""

from __future__ import annotations

import platform
from importlib.resources import files
from string import Template

from trot.session import Session

INTERACTIVE = "They can read your replies as you write and can send messages while you work."
HEADLESS = (
    "They are not at the keyboard: nobody can answer during this run, and your last reply is "
    "printed as its result."
)


def system_prompt(session: Session, interactive: bool) -> str:
    template = Template(files("trot").joinpath("prompt.md").read_text(encoding="utf-8"))
    system = {"Darwin": "macOS"}.get(platform.system(), platform.system())
    return template.substitute(
        cwd=session.config.cwd,
        platform=f"{system} {platform.machine()}",
        mode=INTERACTIVE if interactive else HEADLESS,
        transcript=session.transcript,
    ).strip()
