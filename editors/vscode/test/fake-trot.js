'use strict';
// Stands in for `trot --json` in the tests of trot-process.js. FAKE says what to do.

const readline = require('node:readline');

const say = (event) => process.stdout.write(JSON.stringify(event) + '\n');

switch (process.env.FAKE) {
  case 'pieces':
    // One event split over two writes, an empty line, and a line that is not JSON.
    process.stdout.write(
      JSON.stringify({ type: 'session', args: process.argv.slice(2) }) + '\n{"type":"us',
    );
    setTimeout(() => {
      process.stdout.write('er","text":"hi"}\n\nnot json\n');
      setTimeout(() => say({ type: 'done', status: 'done' }), 50);
    }, 50);
    break;
  case 'echo': {
    // Every message starts a run that lasts until SIGINT.
    let running = false;
    process.on('SIGINT', () => {
      if (!running) return say({ type: 'notice', text: 'SIGINT while idle' });
      running = false;
      say({ type: 'done', status: 'interrupted' });
    });
    process.on('SIGTERM', () => process.exit(130));
    readline
      .createInterface({ input: process.stdin })
      .on('line', (line) => {
        running = true;
        say({ type: 'user', text: JSON.parse(line).text });
      })
      .on('close', () => process.exit(0));
    break;
  }
  case 'fail':
    process.stderr.write('trot: no model\n');
    process.exitCode = 2;
    break;
}
