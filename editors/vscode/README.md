# trot for VS Code

A view in the activity bar that runs [trot](../../README.md) in the open folder: you type, it shows the model's replies, the commands it runs with their output, and the meter.

> **Commands are not sandboxed.** They run as your user, without asking first, exactly as in the terminal. Use it where you could undo any damage.

The extension is plain JavaScript with no dependencies. It runs `trot --json` and shows what trot reports; the agent itself is trot, unchanged.

## Requirements

- trot installed and set up, as in its [README](../../README.md): `trot` works in a terminal.
- macOS or Linux, like trot. In a Remote SSH, WSL or container window the extension runs on the remote side, where trot must be installed.

## Try it

From VS Code: open `editors/vscode` as a folder and press F5. A second window opens with the extension loaded.

From a terminal:

```sh
code --extensionDevelopmentPath="$PWD/editors/vscode" path/to/your/project
```

## Use

Click the trot icon in the activity bar. The first message starts a session in the folder; with several folders open, the folder of the active editor, or the one you pick.

- **Enter** sends, **Shift+Enter** starts a new line. A message sent during a run reaches the model at its next turn; until then the status line counts it as waiting.
- **Esc** in the input, or **Stop** in the title bar, stops the run like Ctrl-C. The session stays open.
- **New Session** and **Resume Latest Session** are in the title bar; **trot: Resume Session…** in the command palette takes a session id.
- **Open Transcript** opens the conversation exactly as the model gets it. Editing and saving it is a context edit, as with `trot ctx`.

A result shows its last 6 lines, as in the terminal; the rest is one click away.

## Settings and keys

- `trot.path`: the `trot` command, if VS Code does not find it on its `PATH`, for example `~/.local/bin/trot`.
- **trot: Set API Key…** keeps a key in VS Code's secret storage and gives it to trot in the environment variable you name, `OPENAI_API_KEY` by default. Without it, trot uses the variable from the environment VS Code started with. Commands never see either: trot leaves out variables named like a key.

## Not yet

- After a resume the view shows only what happens from then on; the earlier conversation is in the transcript.
- Replies are shown as plain text, not rendered Markdown.
- trot's system prompt still says it runs in a terminal. Changing what the model sees needs data from an experiment first.

## Develop

```sh
cd editors/vscode
npm test        # needs ../../.venv from trot's own setup; offline
```

The tests run `extension.js` under plain Node with a stub of the `vscode` module, against the real `trot --json` and a fake API on this machine.

To build a `.vsix`, set a real `publisher` in `package.json`, then run `npx @vscode/vsce package` and `code --install-extension trot-0.0.1.vsix`.
