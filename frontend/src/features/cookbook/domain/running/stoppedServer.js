import { _parseServePhase } from './servePhase.js';

const EXIT_LINE = /=== Process exited with code\s+(-?\d+)/;

function _serverWorkedUntilItExited(output) {
  const text = String(output || '');
  const exit = text.search(EXIT_LINE);
  return exit >= 0 && _parseServePhase(text.slice(0, exit)).status === 'ready';
}

// What to tell the user about a server that stopped, when its output has no known error.
function _describeStoppedServer(output) {
  const text = String(output || '');
  if (_serverWorkedUntilItExited(text)) {
    const code = text.match(EXIT_LINE)[1];
    return {
      message: `The model server stopped while it was running (exit code ${code}).`,
      suggestion: code === '137'
        ? 'Suggested action: the system killed it, most often because memory ran out. Relaunch with a shorter context or a smaller model.'
        : 'Suggested action: check the last lines of the log, then relaunch.',
    };
  }
  if (/Compiling llama-server from source|building llama-server/i.test(text)) {
    return {
      message: 'llama.cpp build stopped before the server became reachable.',
      suggestion: 'Suggested action: copy the troubleshooting bundle, then edit serve settings. A source build can take several minutes and fails if its build tools are incomplete.',
    };
  }
  return {
    message: 'Serve stopped before the model became reachable.',
    suggestion: 'Suggested action: copy the troubleshooting bundle, then edit serve settings or relaunch with a CPU/backend fallback.',
  };
}

export { _describeStoppedServer, _serverWorkedUntilItExited };
