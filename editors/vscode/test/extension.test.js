'use strict';
// extension.js with a stub of the vscode module, driving the real `trot --json` against a
// fake API on this machine.

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { installStub, fakeView, fakeContext, uri } = require('./vscode-stub');
const { reply, startApi } = require('./fake-api');

const vscode = installStub();
const extension = require('../extension');

const PYTHON =
  process.env.TROT_PYTHON || path.resolve(__dirname, '..', '..', '..', '.venv', 'bin', 'python');

async function until(check, what) {
  const deadline = Date.now() + 15000;
  while (!check()) {
    assert.ok(Date.now() < deadline, `timed out waiting for ${what}`);
    await new Promise((resolve) => setTimeout(resolve, 20));
  }
}

/** What the view shows, without state updates, the chunks of one text counted once. */
function shown(view) {
  const types = [];
  for (const { type } of view.posted) {
    if (type === 'state' || type === 'reset' || (type === 'text' && types.at(-1) === 'text')) continue;
    types.push(type);
  }
  return types;
}

test('a session in the view', { skip: !fs.existsSync(PYTHON) && `no ${PYTHON}` }, async (t) => {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'trot-vscode-'));
  const home = path.join(tmp, 'home');
  const project = path.join(tmp, 'project');
  const trot = path.join(tmp, 'trot');
  fs.mkdirSync(home);
  fs.mkdirSync(project);
  fs.writeFileSync(trot, `#!/bin/sh\nexec '${PYTHON}' -P -m trot "$@"\n`, { mode: 0o755 });
  const api = await startApi([reply('Looking.', ['echo hi']), reply('Hello!')]);
  t.after(async () => {
    await extension.deactivate();
    await api.close();
    fs.rmSync(tmp, { recursive: true, force: true });
  });
  const config = { model: 'test/model', base_url: api.url, api_key_env: 'TROT_TEST_KEY' };
  fs.writeFileSync(path.join(home, 'config.json'), JSON.stringify(config));
  process.env.TROT_HOME = home;
  process.env.NO_PROXY = '127.0.0.1';
  vscode.settings.path = trot;
  vscode.folders = [{ uri: uri(project), name: 'project', index: 0 }];

  extension.activate(fakeContext(path.join(__dirname, '..')));
  vscode.inputs = ['TROT_TEST_KEY', 'test-value'];
  await vscode.commands.executeCommand('trot.setApiKey');

  const view = fakeView();
  const provider = vscode.providers.get('trot.session');
  provider.resolveWebviewView(view);
  assert.match(view.webview.html, /script-src 'nonce-[0-9a-f]{32}'/);
  view.say({ type: 'ready' });
  view.say({ type: 'send', text: 'hi' });
  await until(() => view.posted.some((message) => message.type === 'done'), 'the run');
  assert.deepEqual(shown(view), [
    'session', 'user', 'text', 'tool', 'result', 'meter', 'text', 'meter', 'done',
  ]);
  assert.equal(api.authorizations[0], 'Bearer test-value');
  assert.equal(api.requests[0].at(-1).content, 'hi');
  assert.deepEqual(vscode.contexts, { 'trot.running': false, 'trot.hasSession': true });
  const session = view.posted.find((message) => message.type === 'session');

  // A view that opens again gets everything again, each reply in one piece.
  const again = fakeView();
  provider.resolveWebviewView(again);
  again.say({ type: 'ready' });
  const texts = again.posted.filter((message) => message.type === 'text');
  assert.deepEqual(texts.map((message) => message.text), ['Looking.', 'Hello!']);

  await vscode.commands.executeCommand('trot.openTranscript');
  assert.deepEqual(vscode.opened, [session.transcript]);

  await extension.deactivate();
  const exit = again.posted.find((message) => message.type === 'exit');
  assert.equal(exit.closing, true);

  await vscode.commands.executeCommand('trot.resumeLatest');
  await until(() => again.posted.filter((m) => m.type === 'session').length === 2, 'resume');
  assert.equal(again.posted.filter((m) => m.type === 'session')[1].id, session.id);
  await extension.deactivate();

  vscode.folders = [];
  again.say({ type: 'send', text: 'no folder' });
  await until(() => again.posted.some((message) => message.type === 'rejected'), 'rejected');
  assert.equal(again.posted.find((message) => message.type === 'rejected').text, 'no folder');
  assert.match(vscode.messages.at(-1), /open one first/);
});
