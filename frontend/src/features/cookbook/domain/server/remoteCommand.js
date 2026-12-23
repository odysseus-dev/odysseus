// Command lines that Cookbook runs on another server over SSH.

// tmux and other tools are often installed where a plain SSH command does not look.
const REMOTE_PATH = 'PATH="$HOME/.local/bin:$HOME/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"; ';

/** One argument for the shell on this machine. */
export function shellQuote(value) {
  return `'${String(value ?? '').replace(/'/g, "'\\''")}'`;
}

/**
 * A command line that runs `script` in `sh`, whatever the login shell of the
 * account is. fish does not understand `NAME=value`, and it reads backslashes
 * inside single quotes, so those are written outside the quotes.
 */
export function posixCommand(script) {
  const quoted = String(script).replace(/['\\]/g, char => (char === "'" ? "'\\''" : "'\\\\'"));
  return `sh -c '${quoted}'`;
}

/** Run a command line on a server exactly as written, for example PowerShell. */
export function sshCommand(host, commandLine, { port = '', options = '' } = {}) {
  const portFlag = port && String(port) !== '22' ? `-p ${port} ` : '';
  return `ssh ${options ? `${options} ` : ''}${portFlag}${host} ${shellQuote(commandLine)}`;
}

/** Run a POSIX shell script on a server. */
export function sshScript(host, script, { port = '', options = '' } = {}) {
  return sshCommand(host, posixCommand(REMOTE_PATH + script), { port, options });
}
