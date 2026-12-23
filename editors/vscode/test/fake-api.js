'use strict';
// A Chat Completions server on this machine that streams scripted replies.

const http = require('node:http');

/** A reply with this text, calling bash once for every command. */
const reply = (text, commands = []) => ({ text, commands });

function encode({ text, commands }) {
  const calls = commands.map((command, index) => ({
    index,
    id: `call_${index + 1}`,
    type: 'function',
    function: { name: 'bash', arguments: JSON.stringify({ command }) },
  }));
  const events = [
    { choices: [{ index: 0, delta: { content: text }, finish_reason: null }] },
    {
      choices: [
        {
          index: 0,
          delta: { tool_calls: calls },
          finish_reason: calls.length ? 'tool_calls' : 'stop',
        },
      ],
    },
    { choices: [], usage: { prompt_tokens: 100, completion_tokens: 10 } },
  ];
  return events.map((event) => `data: ${JSON.stringify(event)}\n\n`).join('') + 'data: [DONE]\n\n';
}

async function startApi(script) {
  const api = { requests: [], authorizations: [] };
  const server = http.createServer((request, response) => {
    let body = '';
    request.on('data', (chunk) => (body += chunk));
    request.on('end', () => {
      api.requests.push(JSON.parse(body).messages);
      api.authorizations.push(request.headers.authorization);
      const step = script.shift();
      if (!step) {
        response.writeHead(500, { 'content-type': 'application/json' });
        response.end(JSON.stringify({ error: { message: 'the script has no reply left' } }));
        return;
      }
      const data = encode(step);
      response.writeHead(200, {
        'content-type': 'text/event-stream',
        'content-length': Buffer.byteLength(data),
      });
      response.end(data);
    });
  });
  await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
  api.url = `http://127.0.0.1:${server.address().port}/v1`;
  api.close = () =>
    new Promise((resolve) => {
      server.closeAllConnections();
      server.close(resolve);
    });
  return api;
}

module.exports = { reply, startApi };
