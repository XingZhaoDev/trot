'use strict';
// Just enough of the vscode module for extension.js to run under plain Node.

const Module = require('node:module');
const path = require('node:path');

function uri(fsPath) {
  return { scheme: 'file', fsPath, toString: () => `file://${fsPath}` };
}

/** Make `require('vscode')` return a stub, and return it with what the tests set and read. */
function installStub() {
  const vscode = {
    // set by tests
    settings: {},
    folders: [],
    inputs: [],
    // read by tests
    providers: new Map(),
    registered: new Map(),
    contexts: {},
    messages: [],
    opened: [],

    Uri: { file: uri, joinPath: (base, ...parts) => uri(path.join(base.fsPath, ...parts)) },
    commands: {
      registerCommand: (name, run) => {
        vscode.registered.set(name, run);
        return { dispose() {} };
      },
      executeCommand: async (name, ...args) => {
        if (name === 'setContext') vscode.contexts[args[0]] = args[1];
        else return vscode.registered.get(name)(...args);
      },
    },
    window: {
      activeTextEditor: undefined,
      registerWebviewViewProvider: (id, provider) => {
        vscode.providers.set(id, provider);
        return { dispose() {} };
      },
      showErrorMessage: async (text) => vscode.messages.push(text),
      showInformationMessage: async (text) => vscode.messages.push(text),
      showWarningMessage: async (text) => vscode.messages.push(text),
      showInputBox: async () => vscode.inputs.shift(),
      showWorkspaceFolderPick: async () => vscode.folders[0],
      showTextDocument: async (document) => vscode.opened.push(document.fsPath),
    },
    workspace: {
      get workspaceFolders() {
        return vscode.folders;
      },
      getConfiguration: () => ({ get: (key) => vscode.settings[key] }),
      getWorkspaceFolder: () => undefined,
    },
  };
  const load = Module._load;
  Module._load = function (request, ...rest) {
    return request === 'vscode' ? vscode : load.call(this, request, ...rest);
  };
  return vscode;
}

/** A webview view that records what is posted to it; say() plays the page's side. */
function fakeView() {
  const listeners = [];
  const view = {
    posted: [],
    webview: {
      options: null,
      html: '',
      cspSource: 'vscode-webview:',
      asWebviewUri: (target) => `vscode-webview:${target.fsPath}`,
      postMessage: async (message) => view.posted.push(structuredClone(message)),
      onDidReceiveMessage: (listener) => {
        listeners.push(listener);
        return { dispose() {} };
      },
    },
    onDidDispose: () => ({ dispose() {} }),
    say: (message) => listeners.forEach((listener) => listener(message)),
  };
  return view;
}

function fakeContext(extensionPath) {
  const secrets = new Map();
  const state = new Map();
  return {
    subscriptions: [],
    extensionUri: uri(extensionPath),
    secrets: {
      store: async (key, value) => void secrets.set(key, value),
      get: async (key) => secrets.get(key),
      delete: async (key) => void secrets.delete(key),
    },
    globalState: {
      get: (key, fallback) => (state.has(key) ? state.get(key) : fallback),
      update: async (key, value) => void state.set(key, value),
    },
  };
}

module.exports = { installStub, fakeView, fakeContext, uri };
