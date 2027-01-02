// One process serves one user. It talks to Odysseus over stdin and stdout,
// listens on no port and writes no file.
import { createInterface } from 'node:readline';

const write = process.stdout.write.bind(process.stdout);
const emit = (message) => write(`${JSON.stringify({ wa: 1, ...message })}\n`);

// Library output can hold message text and keys. Only `emit` may speak.
for (const method of ['log', 'info', 'warn', 'error', 'debug', 'trace']) console[method] = () => {};

process.on('uncaughtException', () => {
  emit({ event: 'fatal' });
  process.exit(1);
});
process.on('unhandledRejection', () => {});

const { createSession } = await import('./session.js');
const baileys = await import('@whiskeysockets/baileys');
const session = createSession({ baileys, emit });

const input = createInterface({ input: process.stdin, crlfDelay: Infinity });
input.on('line', (line) => {
  let command;
  try {
    command = JSON.parse(line);
  } catch {
    return;
  }
  void session.handle(command);
});
// Odysseus closed the pipe or stopped: never outlive it.
input.on('close', () => {
  session.stop();
  process.exit(0);
});

emit({ event: 'ready' });
