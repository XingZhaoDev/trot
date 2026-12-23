# trot

A small, general coding agent harness for the terminal. It decides as little as possible for the model and shows as much as possible to you.

- **One tool.** The model gets `bash`, a short description of its surroundings, and nothing that tells it how to work.
- **A context the model manages.** With `trot ctx`, the model lists, drops, replaces and restores parts of its own conversation. Edits are checked before they are saved, and undone if the API refuses them.
- **A meter.** Every turn ends with one line on context size, tokens, cost, budget and time, which the model sees too.

> **Commands are not sandboxed yet.** They run as your user, without asking first. Use trot where you could undo any damage: a committed git repository, a container or a virtual machine. A sandbox is planned for v1.

Status: v0, for macOS and Linux with Python 3.11 or newer.

## Install

```sh
uv tool install .        # or: pipx install .
```

## Set up

The default is OpenAI's own API. Create a key at [platform.openai.com](https://platform.openai.com), and consider a spend limit for it. API use is billed separately from a ChatGPT subscription.

```sh
export OPENAI_API_KEY=...
```

`~/.trot/config.json`:

```json
{
  "model": "gpt-6.2-sol",
  "context_window": 272000,
  "prices": { "input": 2.0, "cached_input": 0.1, "cache_write": 2.5, "output": 10.0 },
  "max_cost_usd": 2.0
}
```

Check the prices, in US dollars per million tokens, on [the model's page](https://developers.openai.com/api/docs/models/gpt-6.2-sol); these are from December 2026. The model's window is larger, but requests above 272,000 input tokens cost more, which trot does not calculate.

Other services that speak Chat Completions work too. Set `base_url` and `api_key_env`:

| Service | `base_url` | `api_key_env` |
| --- | --- | --- |
| Ollama, on your computer | `http://localhost:11434/v1` | `null` |
| OpenRouter | `https://openrouter.ai/api/v1` | `"OPENROUTER_API_KEY"` |

| Setting | Default | Meaning |
| --- | --- | --- |
| `model` | none | Model name, as the API knows it. Required here or as `--model`. |
| `base_url` | `https://api.openai.com/v1` | Address of the API |
| `api` | automatic | `"responses"` or `"chat"`. Automatic means Responses for api.openai.com and Chat Completions elsewhere. |
| `api_key_env` | `OPENAI_API_KEY` | Variable that holds the key; `null` if none is needed. The key itself is never stored. |
| `context_window` | none | Shown in the meter |
| `prices` | none | Without prices the meter shows tokens only |
| `max_cost_usd`, `max_turns` | none | Stop the session at this cost or number of model calls |
| `max_output_tokens` | none | Limits one reply, including its reasoning |
| `max_retries` | 5 | For network errors, rate limits and server errors |
| `max_output_bytes` | 30000 | Longer command output is cut in the middle and saved in full |
| `pass_env` | `[]` | Variables to pass to commands although their names contain KEY, TOKEN or SECRET |
| `extra_body` | `{}` | Added to every request, for example `{"reasoning": {"effort": "high"}}` for OpenAI |

## Use

```sh
trot                              # interactive; you can type while it works
trot -p "fix the failing test"    # headless; only the last reply goes to stdout
trot --resume                     # continue the latest session in this directory
trot ctx --session ID ls          # look at a session's context yourself
trot --json                       # for editors and other programs, see below
```

A cost limit is checked before each model call, so the last call can go slightly over it.

Headless exit codes: 0 finished, 1 error, 2 setup problem, 3 stopped at a limit, 130 interrupted.

A session lives in `~/.trot/sessions/<id>/`. The context as it was before every edit is kept in `~/.trot/archive/<id>/edits/`, for you. The model is not told about it, but without a sandbox nothing prevents it from looking there.

## For programs

`trot --json` is the interactive mode for another program, such as the VS Code extension in [editors/vscode](editors/vscode). It reads one JSON object per line on stdin and writes one per line on stdout.

In: `{"type": "message", "text": "..."}`. A message that arrives during a run is added at the start of the next turn, as typed lines are in a terminal. The end of stdin ends the session once the current run is over. SIGINT stops the run, like Ctrl-C; SIGTERM ends the session.

Out:

| `type` | Fields | When |
| --- | --- | --- |
| `session` | `id`, `version`, `model`, `cwd`, `transcript` | Once, at the start |
| `user` | `text` | A message from you was added to the conversation |
| `text` | `text` | A piece of the model's reply, as it arrives |
| `tool` | `command` | A command starts |
| `result` | `text` | Its output, as the model sees it. A call that was not run has a result without a `tool` before it |
| `notice` | `text` | Something trot tells you, such as a retry or a rolled back edit |
| `meter` | `text` | The meter line, after every turn |
| `done` | `status`, `text`, `detail` | A run ended. `status` is `done`, `error`, `interrupted`, `max_turns`, `max_cost` or `context_full`; `text` is the last reply; `detail` says why it stopped |

Setup problems go to stderr with exit code 2, as in the other modes. Otherwise the exit code is 0 at the end of stdin and 130 when trot was told to quit.

## Develop

```sh
uv venv && uv pip install -e '.[dev]'
.venv/bin/pytest                         # offline, no key needed
.venv/bin/python scripts/record_sample.py   # one real call; saves a sample for the tests
```

## Credits

Inspired by [Freehand](https://github.com/microsoft/FreeHand) ([paper](https://arxiv.org/abs/2612.02442)). trot shares its idea of a minimal harness, and is written independently: no code, prompts or documentation were copied.

Apache-2.0, see [LICENSE](LICENSE).
