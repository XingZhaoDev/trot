// The trot view. It shows what the extension posts and sends what the person types.
(function () {
  'use strict';

  const vscode = acquireVsCodeApi();
  const log = document.getElementById('log');
  const form = document.getElementById('compose');
  const input = document.getElementById('input');
  const status = document.getElementById('status');
  const stop = document.getElementById('stop');

  const SHOWN = 6; // lines of a result shown before "more lines", as in the terminal
  // Escape sequences and control characters: here they would only show up as noise.
  const CONTROL =
    /\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)?|[\x00-\x08\x0b-\x1f\x7f-\x9f]/g;
  const FAILED = /^\[(?!exit code 0 )/; // the line that ends a result, unless all went well

  let reply = null; // the reply that is being streamed
  let command = null; // the command whose result comes next
  let state = { alive: false, running: false, queued: 0 };

  const clean = (text) => String(text).replace(CONTROL, '');

  function element(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = clean(text);
    return node;
  }

  function add(className, text) {
    const node = element('div', className, text);
    log.append(node);
    return node;
  }

  /** Make a change, and stay at the bottom if that is where the person was. */
  function update(change) {
    const following = log.scrollHeight - log.scrollTop - log.clientHeight < 40;
    change();
    if (following) log.scrollTop = log.scrollHeight;
  }

  function show(event) {
    if (event.type !== 'text') reply = null;
    switch (event.type) {
      case 'reset':
        log.textContent = '';
        reply = command = null;
        break;
      case 'session':
        add('line', `trot ${event.version} · ${event.model} · session ${event.id}`);
        break;
      case 'user':
        add('user', event.text);
        break;
      case 'text':
        if (!reply) reply = add('reply', '');
        reply.textContent += clean(event.text);
        break;
      case 'tool':
        command = add('tool running');
        command.append(element('div', 'command', `$ ${event.command}`));
        break;
      case 'result':
        result(event.text);
        break;
      case 'notice':
        add('notice', `[trot] ${event.text}`);
        break;
      case 'meter':
        add('line', `[trot] ${event.text}`);
        break;
      case 'done':
        if (event.detail) add('notice', `stopped: ${event.detail}`);
        break;
      case 'exit':
        exited(event);
        break;
    }
  }

  function result(text) {
    const lines = clean(text).replace(/\n$/, '').split('\n');
    const box = command || add('tool'); // a call that was not run has no command line
    command = null;
    box.classList.remove('running');
    if (FAILED.test(lines[lines.length - 1])) box.classList.add('failed');
    if (lines.length > SHOWN) {
      const more = element('details');
      more.append(
        element('summary', null, `${lines.length - SHOWN} more lines`),
        element('pre', null, lines.slice(0, -SHOWN).join('\n')),
      );
      box.append(more);
    }
    box.append(element('pre', null, lines.slice(-SHOWN).join('\n')));
  }

  function exited(event) {
    if (event.closing) {
      add('line', 'session ended');
      return;
    }
    const text = event.error
      ? `Could not start trot: ${event.error}. If it is installed, set trot.path to its full path.`
      : `trot exited ${event.signal ? `(${event.signal})` : `with code ${event.code}`}`;
    const box = add('error', text);
    if (event.stderr && event.stderr.trim()) box.append(element('pre', null, event.stderr.trim()));
  }

  function setState(next) {
    state = next;
    stop.hidden = !state.running;
    const parts = [
      state.running
        ? 'working…'
        : state.alive
          ? 'ready'
          : 'no session: a message starts one in this folder',
    ];
    if (state.queued) parts.push(`${state.queued} waiting for the next turn`);
    status.textContent = parts.join(' · ');
    status.classList.toggle('running', state.running);
    input.placeholder = state.running ? 'Message trot: it reads it at its next turn' : 'Message trot';
  }

  form.addEventListener('submit', (event) => {
    event.preventDefault();
    const text = input.value;
    if (!text.trim()) return;
    input.value = '';
    vscode.postMessage({ type: 'send', text });
  });

  input.addEventListener('keydown', (event) => {
    // isComposing: Enter that confirms a word in an input method does not send.
    if (event.key === 'Enter' && !event.shiftKey && !event.isComposing && event.keyCode !== 229) {
      event.preventDefault();
      form.requestSubmit();
    } else if (event.key === 'Escape' && state.running) {
      event.preventDefault();
      vscode.postMessage({ type: 'stop' });
    }
  });

  stop.addEventListener('click', () => vscode.postMessage({ type: 'stop' }));

  window.addEventListener('message', (event) => {
    const message = event.data;
    if (message.type === 'state') setState(message);
    else if (message.type === 'rejected') {
      if (!input.value) input.value = message.text;
    } else update(() => show(message));
  });

  setState(state);
  vscode.postMessage({ type: 'ready' });
})();
