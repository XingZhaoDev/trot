'use strict';
// Runs `trot --json` and turns its output into events. Knows nothing about VS Code.
//
// trot reads one JSON object per line on stdin, {"type": "message", "text": ...}, and
// writes one per line on stdout: session, user, text, tool, result, notice, meter, done.

const { spawn } = require('child_process');
const { EventEmitter } = require('events');

const STDERR_KEPT = 20000;

class TrotProcess extends EventEmitter {
  /**
   * Emits 'event' for every line trot writes, and 'exit' once at the end with
   * { code, signal, error, stderr, closing }.
   *
   * @param {object} options
   * @param {string} options.command  the trot command
   * @param {string[]} [options.args]  arguments that go before trot's own
   * @param {string} options.cwd  the folder trot works in
   * @param {object} [options.env]
   * @param {string} [options.resume]  '' for the latest session in cwd, or a session id
   */
  constructor({ command, args = [], cwd, env = process.env, resume }) {
    super();
    const flags = ['--json'];
    if (resume !== undefined && resume !== null) {
      flags.push('--resume', ...(resume ? [resume] : []));
    }
    this.running = false; // from the user event that starts a run until its done event
    this.queued = 0; // messages sent that trot has not added to the conversation yet
    this.exited = false;
    this.closing = false;
    this.stderr = '';
    this.child = spawn(command, [...args, ...flags], { cwd, env, stdio: 'pipe' });

    let partial = '';
    this.child.stdout.setEncoding('utf8');
    this.child.stdout.on('data', (data) => {
      const lines = (partial + data).split('\n');
      partial = lines.pop();
      for (const line of lines) {
        if (line.trim()) this._line(line);
      }
    });
    this.child.stderr.setEncoding('utf8');
    this.child.stderr.on('data', (data) => {
      this.stderr = (this.stderr + data).slice(-STDERR_KEPT);
    });
    // Writing after trot has gone fails; the exit event says what happened.
    this.child.stdin.on('error', () => {});
    this.child.on('error', (error) => this._end({ code: null, signal: null, error: error.message }));
    this.child.on('close', (code, signal) => this._end({ code, signal, error: null }));
  }

  _line(line) {
    let event;
    try {
      event = JSON.parse(line);
    } catch {
      event = { type: 'notice', text: `trot wrote a line that is not JSON: ${line}` };
    }
    if (event.type === 'user') {
      this.queued = Math.max(0, this.queued - 1);
      this.running = true;
    } else if (event.type === 'done') {
      this.running = false;
    }
    this.emit('event', event);
  }

  _end(details) {
    if (this.exited) return;
    this.exited = true;
    this.running = false;
    this.queued = 0;
    this.emit('exit', { ...details, stderr: this.stderr, closing: this.closing });
  }

  /** Send a message. While a run is going, trot adds it at the start of the next turn. */
  send(text) {
    if (this.exited) return false;
    this.queued += 1;
    this.child.stdin.write(JSON.stringify({ type: 'message', text }) + '\n');
    return true;
  }

  /** Stop the current run, like Ctrl-C in a terminal. The session stays open. */
  interrupt() {
    if (this.running && !this.exited) this.child.kill('SIGINT');
  }

  /** End the session, stopping a run if one is going. Resolves when trot has exited. */
  close() {
    if (this.exited) return Promise.resolve();
    const exited = new Promise((resolve) => this.once('exit', resolve));
    this.closing = true;
    this.child.stdin.end();
    this.child.kill('SIGTERM');
    return exited;
  }
}

module.exports = { TrotProcess };
