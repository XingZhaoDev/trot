'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const { once } = require('node:events');
const path = require('node:path');
const { TrotProcess } = require('../trot-process');

function fake(mode) {
  return new TrotProcess({
    command: process.execPath,
    args: [path.join(__dirname, 'fake-trot.js')],
    cwd: __dirname,
    env: { ...process.env, FAKE: mode },
  });
}

const next = async (trot) => (await once(trot, 'event'))[0];

test('reads events that arrive in pieces and follows the run', async () => {
  const trot = fake('pieces');
  const seen = [];
  trot.on('event', (event) => seen.push({ event, running: trot.running }));
  const [exit] = await once(trot, 'exit');
  assert.deepEqual(seen[0].event, { type: 'session', args: ['--json'] });
  assert.deepEqual(
    seen.map(({ event }) => event.type),
    ['session', 'user', 'notice', 'done'],
  );
  assert.match(seen[2].event.text, /not JSON: not json/);
  assert.deepEqual(
    seen.map(({ running }) => running),
    [false, true, true, false],
  );
  assert.equal(exit.code, 0);
});

test('sends messages, interrupts only a run, and closes', async () => {
  const trot = fake('echo');
  assert.equal(trot.send('two\nlines'), true);
  assert.equal(trot.queued, 1);
  assert.deepEqual(await next(trot), { type: 'user', text: 'two\nlines' });
  assert.equal(trot.queued, 0);
  assert.equal(trot.running, true);

  trot.interrupt();
  assert.deepEqual(await next(trot), { type: 'done', status: 'interrupted' });
  assert.equal(trot.running, false);

  trot.interrupt(); // nothing runs, so no signal: the fake would say if one came
  const unexpected = [];
  trot.on('event', (event) => unexpected.push(event));
  const exited = once(trot, 'exit');
  await new Promise((resolve) => setTimeout(resolve, 100));
  await trot.close();
  const [exit] = await exited;
  assert.deepEqual(unexpected, []);
  assert.ok([0, 130].includes(exit.code), `exit code ${exit.code}`); // the end of input or SIGTERM
  assert.equal(exit.closing, true);
  assert.equal(trot.send('too late'), false);
  await trot.close(); // closing twice is fine
});

test('reports how trot exited, with what it wrote to stderr', async () => {
  const [exit] = await once(fake('fail'), 'exit');
  assert.equal(exit.code, 2);
  assert.equal(exit.closing, false);
  assert.match(exit.stderr, /trot: no model/);
});

test('reports a command that cannot be started', async () => {
  const trot = new TrotProcess({ command: '/nonexistent/trot', cwd: __dirname });
  const [exit] = await once(trot, 'exit');
  assert.match(exit.error, /ENOENT/);
  assert.equal(trot.exited, true);
});

test('passes the session to resume', async () => {
  const flags = [];
  for (const resume of [undefined, '', 'some-id']) {
    const trot = new TrotProcess({ command: '/nonexistent/trot', cwd: __dirname, resume });
    flags.push(trot.child.spawnargs.slice(1));
    await once(trot, 'exit');
  }
  assert.deepEqual(flags, [['--json'], ['--json', '--resume'], ['--json', '--resume', 'some-id']]);
});
