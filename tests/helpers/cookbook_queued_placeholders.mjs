import fs from 'node:fs';
import vm from 'node:vm';

const input = JSON.parse(fs.readFileSync(0, 'utf8'));
const store = new Map([['cookbook-tasks', '[]']]);
const calls = [];
let reconnect = false;
let element;
const modal = {
  classList: { contains: () => false },
  querySelector: () => ({ dataset: { backend: 'Running' } }),
};
const jsonResponse = body => ({ ok: true, json: async () => body });
const context = vm.createContext({
  console, URL, AbortController, Date, Math, JSON, Set, Map,
  CSS: { escape: value => value },
  navigator: {},
  window: { cookbookModule: { isVisible: () => false } },
  document: {
    visibilityState: 'visible',
    addEventListener() {},
    querySelector: () => null,
    querySelectorAll: () => [],
    getElementById: id => reconnect && id === 'cookbook-modal' ? modal : null,
  },
  localStorage: {
    getItem: key => store.get(key) || null,
    setItem: (key, value) => store.set(key, value),
    removeItem: key => store.delete(key),
    key: index => [...store.keys()][index] ?? null,
    get length() { return store.size; },
  },
  // Advance short UI/reconnect delays; request deadlines never fire here.
  setTimeout(callback, milliseconds) {
    if (milliseconds <= 10000) queueMicrotask(callback);
    return 1;
  },
  clearTimeout() {},
  setInterval: () => 1,
  clearInterval() {},
  async fetch(url, init = {}) {
    if (url === '/api/shell/exec') {
      calls.push(JSON.parse(init.body).command);
      element?._abort?.abort();
      return jsonResponse({ exit_code: 1, output: '' });
    }
    if (url === '/api/cookbook/tasks/status') {
      return jsonResponse({ tasks: input.live || [] });
    }
    if (url === '/api/model/download') {
      calls.push(JSON.parse(init.body));
      return jsonResponse({ ok: true, session_id: `cookbook-started-${calls.length}` });
    }
    return jsonResponse(input.state || { tasks: [] });
  },
});

// Load the whole production module, exposing private monitors only for tests.
const source = fs.readFileSync('static/js/cookbookRunning.js', 'utf8')
  + '\nexport { _pollBackgroundStatus, _reconnectTask };\n';
const module = new vm.SourceTextModule(source, { context });
const real = new Map();
await module.link(async specifier => {
  // Its own modules are real, also when one of them imports another.
  const file = ['running', 'server']
    .map(folder => `static/js/cookbook/domain/${folder}/${specifier.split('/').pop()}`)
    .find(path => fs.existsSync(path));
  if (file) {
    if (!real.has(file)) real.set(file, new vm.SourceTextModule(fs.readFileSync(file, 'utf8'), { context, identifier: file }));
    return real.get(file);
  }
  if (specifier.includes('cookbookInstall')) {
    return new vm.SourceTextModule(fs.readFileSync('static/js/cookbookInstall.js', 'utf8'), { context });
  }
  const ports = specifier.includes('ui.js')
    ? { default: { showToast() {}, showError() {} } }
    : specifier.includes('diagnosis')
      ? { _diagnose() {}, _showDiagnosis() {}, _clearDiagnosis() {} }
      : specifier.includes('escMenuStack')
        ? { registerMenuDismiss() {} }
        : specifier.includes('ProgressSignal')
          ? { computeProgressSignal: () => '', barPercent: () => null }
          : specifier.includes('Ports')
            ? { portOf: () => null, nextFreePort: () => 8000 }
            : specifier.includes('firstPromptWarmUp')
              ? { warmFirstPrompt() {} }
            : specifier.includes('cookbookAjax')
              ? { isAjaxModel: () => false, isAjaxRouterTask: () => false }
              : specifier.includes('cookbookFound')
                ? { foundServers: () => [], renderFoundModels: () => '', scanRunningModels() {}, wireFoundModels() {} }
                : { topPortalZ: () => 1 };
  return new vm.SyntheticModule(Object.keys(ports), function () {
    for (const [name, value] of Object.entries(ports)) this.setExport(name, value);
  }, { context });
});
await module.evaluate();
module.namespace.initRunning({
  _envState: { servers: [] },
  _isWindows: () => input.kind === 'windows-commands',
  _getPlatform: () => '',
  _getPort: () => '',
  _loadPresets: () => [],
  _savePresets() {},
  _persistEnvState() {},
  _refreshDependencies() {},
  _serverByVal: () => null,
  _selectedServer: () => null,
  esc: value => String(value),
  modelLogo: () => '',
});
// Let the empty-state bootstrap finish before seeding the case's real tasks.
await new Promise(resolve => setImmediate(resolve));
store.set('cookbook-tasks', JSON.stringify(input.tasks || []));
if (input.installId === '') store.delete('cookbook-install-id');
else if (input.installId) store.set('cookbook-install-id', input.installId);
calls.length = 0;
if (input.kind === 'windows-commands') {
  const { _tmuxCmd, _tmuxGracefulKill } = module.namespace;
  console.log(JSON.stringify([
    _tmuxCmd(input.task, 'capture-pane -t x -p -S -300'), _tmuxCmd(input.task, 'has-session -t x'),
    _tmuxCmd(input.task, 'send-keys -t x C-c'), _tmuxGracefulKill(input.task),
  ]));
  process.exit(0);
}
if (input.kind === 'reconnect') {
  reconnect = true;
  const wrap = { classList: { contains: () => false } };
  element = {
    isConnected: true,
    querySelector: selector => selector === '.cookbook-output-wrap'
      ? wrap : selector === '.cookbook-output-pre' ? { textContent: '' } : null,
  };
  await module.namespace._reconnectTask(element, input.task);
} else {
  await module.namespace._pollBackgroundStatus();
  await new Promise(resolve => setImmediate(resolve));
}
console.log(JSON.stringify({
  tasks: JSON.parse(store.get('cookbook-tasks') || '[]'), calls,
}));
