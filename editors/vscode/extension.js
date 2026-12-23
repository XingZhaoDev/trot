'use strict';
// The VS Code side of trot: a view in the activity bar that runs `trot --json`.

const vscode = require('vscode');
const crypto = require('crypto');
const os = require('os');
const { TrotProcess } = require('./trot-process');

const SECRET_NAMES = 'trot.secretEnv';
const STATE_CHANGES = new Set(['session', 'user', 'done']);

let panel = null;

function activate(context) {
  panel = new Panel(context);
  const command = (name, run) => vscode.commands.registerCommand(name, run);
  context.subscriptions.push(
    vscode.window.registerWebviewViewProvider('trot.session', panel),
    command('trot.newSession', () => panel.start()),
    command('trot.resumeLatest', () => panel.start('')),
    command('trot.resume', async () => {
      const id = await vscode.window.showInputBox({
        title: 'trot: Resume Session',
        prompt: 'The session id, as trot printed it',
      });
      if (id && id.trim()) await panel.start(id.trim());
    }),
    command('trot.stop', () => panel.stop()),
    command('trot.openTranscript', () => panel.openTranscript()),
    command('trot.setApiKey', () => setApiKey(context)),
  );
}

function deactivate() {
  return panel ? panel.close() : undefined;
}

class Panel {
  constructor(context) {
    this.context = context;
    this.view = null;
    this.trot = null;
    this.info = null; // the session event of the current session
    this.log = []; // everything shown since the session started, for a view that reopens
    this.starting = false;
  }

  resolveWebviewView(view) {
    const media = vscode.Uri.joinPath(this.context.extensionUri, 'media');
    view.webview.options = { enableScripts: true, localResourceRoots: [media] };
    view.webview.html = page(view.webview, media);
    view.webview.onDidReceiveMessage((message) => this.received(message));
    view.onDidDispose(() => {
      if (this.view === view) this.view = null;
    });
    this.view = view;
  }

  received(message) {
    switch (message && message.type) {
      case 'ready':
        this.post({ type: 'reset' });
        for (const item of this.log) this.post(item);
        this.postState();
        break;
      case 'send':
        this.send(String(message.text || ''));
        break;
      case 'stop':
        this.stop();
        break;
    }
  }

  post(message) {
    if (this.view) this.view.webview.postMessage(message);
  }

  show(item) {
    const last = this.log[this.log.length - 1];
    if (item.type === 'text' && last && last.type === 'text') last.text += item.text;
    else this.log.push({ ...item });
    this.post(item);
  }

  /** Start a session: a new one, or with resume '' the latest in the folder, or resume id. */
  async start(resume) {
    if (this.starting) return false;
    this.starting = true;
    try {
      const folder = await pickFolder();
      if (!folder) return false;
      const old = this.trot;
      if (old && !old.exited) {
        if (old.running) {
          const stop = 'Stop and Start';
          const answer = await vscode.window.showWarningMessage(
            'trot is in the middle of a run. Stop it and start another session?',
            { modal: true },
            stop,
          );
          if (answer !== stop) return false;
        }
        await old.close();
      }
      const trot = new TrotProcess({
        command: trotCommand(),
        cwd: folder.uri.fsPath,
        env: await commandEnv(this.context),
        resume,
      });
      this.trot = trot;
      this.info = null;
      this.log = [];
      this.post({ type: 'reset' });
      trot.on('event', (event) => {
        if (trot !== this.trot) return;
        if (event.type === 'session') this.info = event;
        this.show(event);
        if (STATE_CHANGES.has(event.type)) this.postState();
      });
      trot.on('exit', (exit) => {
        if (trot !== this.trot) return;
        this.show({ type: 'exit', ...exit });
        this.postState();
      });
      this.postState();
      return true;
    } finally {
      this.starting = false;
    }
  }

  async send(text) {
    if (!text.trim()) return;
    const started = (this.trot && !this.trot.exited) || (await this.start());
    if (!started || !this.trot.send(text)) {
      this.post({ type: 'rejected', text }); // the view puts the text back
      return;
    }
    this.postState();
  }

  stop() {
    if (this.trot) this.trot.interrupt();
  }

  async openTranscript() {
    if (this.info) {
      await vscode.window.showTextDocument(vscode.Uri.file(this.info.transcript), { preview: true });
    }
  }

  close() {
    return this.trot ? this.trot.close() : Promise.resolve();
  }

  postState() {
    const trot = this.trot;
    const state = {
      alive: Boolean(trot && !trot.exited),
      running: Boolean(trot && trot.running),
      queued: trot ? trot.queued : 0,
    };
    vscode.commands.executeCommand('setContext', 'trot.running', state.running);
    vscode.commands.executeCommand('setContext', 'trot.hasSession', Boolean(this.info));
    this.post({ type: 'state', ...state });
  }
}

async function pickFolder() {
  const folders = vscode.workspace.workspaceFolders || [];
  let folder;
  if (folders.length === 1) {
    folder = folders[0];
  } else if (folders.length > 1) {
    const editor = vscode.window.activeTextEditor;
    folder =
      (editor && vscode.workspace.getWorkspaceFolder(editor.document.uri)) ||
      (await vscode.window.showWorkspaceFolderPick({ placeHolder: 'The folder trot works in' }));
  } else {
    vscode.window.showErrorMessage('trot works in a folder: open one first.');
    return undefined;
  }
  if (folder && folder.uri.scheme !== 'file') {
    vscode.window.showErrorMessage(`trot needs a folder on disk, not ${folder.uri.toString()}.`);
    return undefined;
  }
  return folder;
}

function trotCommand() {
  const value = String(vscode.workspace.getConfiguration('trot').get('path') || 'trot').trim();
  return value.startsWith('~/') ? os.homedir() + value.slice(1) : value;
}

async function commandEnv(context) {
  const env = { ...process.env };
  // Set for the extension host itself. Passed on, it makes Electron apps that commands
  // start run as plain Node.
  delete env.ELECTRON_RUN_AS_NODE;
  for (const name of context.globalState.get(SECRET_NAMES, [])) {
    const value = await context.secrets.get(secretKey(name));
    if (value) env[name] = value;
  }
  return env;
}

const secretKey = (name) => `env.${name}`;

async function setApiKey(context) {
  const name = await vscode.window.showInputBox({
    title: 'trot: Set API Key',
    prompt: 'The environment variable trot reads the key from (api_key_env in its config)',
    value: 'OPENAI_API_KEY',
    validateInput: (value) =>
      /^[A-Za-z_][A-Za-z0-9_]*$/.test(value) ? undefined : 'Letters, digits and _ only',
  });
  if (!name) return;
  const key = await vscode.window.showInputBox({
    title: `trot: ${name}`,
    prompt: "Kept in VS Code's secret storage and given to trot. Leave empty to remove it.",
    password: true,
    ignoreFocusOut: true,
  });
  if (key === undefined) return;
  const names = new Set(context.globalState.get(SECRET_NAMES, []));
  if (key) {
    await context.secrets.store(secretKey(name), key);
    names.add(name);
  } else {
    await context.secrets.delete(secretKey(name));
    names.delete(name);
  }
  await context.globalState.update(SECRET_NAMES, [...names]);
  vscode.window.showInformationMessage(
    key ? `trot gets ${name} in sessions started from now on.` : `Removed ${name}.`,
  );
}

function page(webview, media) {
  const nonce = crypto.randomBytes(16).toString('hex');
  const css = webview.asWebviewUri(vscode.Uri.joinPath(media, 'panel.css'));
  const js = webview.asWebviewUri(vscode.Uri.joinPath(media, 'panel.js'));
  return `<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src ${webview.cspSource}; script-src 'nonce-${nonce}';">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<link rel="stylesheet" href="${css}">
</head>
<body>
<div id="warning">Commands run unsandboxed, as you.</div>
<div id="log" role="log" aria-live="polite"></div>
<form id="compose">
  <div id="status"></div>
  <textarea id="input" rows="3" aria-label="Message to trot"></textarea>
  <div class="row">
    <span id="hint">Enter sends · Shift+Enter new line · Esc stops</span>
    <button id="stop" type="button" class="secondary" hidden>Stop</button>
    <button id="send" type="submit">Send</button>
  </div>
</form>
<script nonce="${nonce}" src="${js}"></script>
</body>
</html>`;
}

module.exports = { activate, deactivate };
