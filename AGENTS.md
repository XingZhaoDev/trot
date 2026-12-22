# Rules for coding agents

## Clean room

trot is inspired by Freehand (microsoft/FreeHand) and written independently.

- Do not open, search for, or quote Freehand's source code, prompt or documentation while working on trot. Work from trot's design document and the official API documentation.
- If you recognize code or wording from Freehand, write it differently from the design up.
- Never copy code from another project without its license notice and an entry in `THIRD_PARTY_NOTICES.md`.

## Design

- The model decides how to do a task. trot runs commands and reports truthfully what happened.
- Protect the person with mechanisms (limits, rollback, later a sandbox), not with rules in the prompt.
- Do not change what the model sees without data from an experiment: `prompt.md`, the tool description in `tools/bash.py`, the meter line, and every text that starts with `[trot]`.
- httpx is the only runtime dependency. Ask before adding another.

## Code

- Run `.venv/bin/pytest` before you finish. Tests never use the network beyond this machine.
- No keys in code, tests or samples.
- Messages have the Chat Completions format everywhere. Other formats stay inside their provider.
- Only `session.py` and `ctx.py` write the transcript. Always write through `write_atomic`.
- Things that must stay true: every tool call has a result directly after it; a rollback never loses the output of a command that ran; `trot ctx` never changes a tool call that is still running.
