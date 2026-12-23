// The launch command as shown in the command box, and back again.

function splitWords(cmd) {
  const s = String(cmd || '');
  const out = [];
  let cur = '';
  let quote = '';
  let escNext = false;
  for (const ch of s) {
    if (escNext) {
      cur += ch;
      escNext = false;
      continue;
    }
    if (ch === '\\') {
      cur += ch;
      escNext = true;
      continue;
    }
    if (quote) {
      cur += ch;
      if (ch === quote) quote = '';
      continue;
    }
    if (ch === '"' || ch === "'") {
      quote = ch;
      cur += ch;
      continue;
    }
    if (/\s/.test(ch)) {
      if (cur) {
        out.push(cur);
        cur = '';
      }
      continue;
    }
    cur += ch;
  }
  if (cur) out.push(cur);
  return out;
}

// One option per line, for the command box.
export function formatServeCommand(cmd) {
  let raw = String(cmd || '');
  const mlxDeepSeekV4Compat = /\bmlx_lm\.server\b/i.test(raw)
    && /--model\s+['"]?mlx-community\/[^'"\s]*deepseek-v4/i.test(raw);
  if (mlxDeepSeekV4Compat) {
    const modelMatch = raw.match(/--model\s+(['"]?)(mlx-community\/[^'"\s]*deepseek-v4[^'"\s]*)\1/i);
    const homeMatch = raw.match(/((?:\/Users|\/home)\/[^/\s'"]+)/);
    const shortName = modelMatch?.[2]?.split('/').pop();
    if (homeMatch && shortName) {
      const shimPath = `${homeMatch[1]}/.cache/odysseus/mlx-shims/${shortName}`;
      raw = raw.replace(
        /--model\s+(['"]?)mlx-community\/[^'"\s]*deepseek-v4[^'"\s]*\1/i,
        `--model '${shimPath}'`
      );
    }
  }
  if (raw.startsWith('MODEL_FILE=$({')) {
    const marker = /&&\s+([A-Za-z_][A-Za-z0-9_]*=\S+\s+)*(?:[A-Za-z_][A-Za-z0-9_]*=\S+\s+)?(?:llama-server|python3?\s+-m\s+llama_cpp\.server)\b/;
    const match = raw.match(marker);
    if (match && match.index > 0) {
      const prelude = raw.slice(0, match.index).replace(/\s+/g, ' ').trim();
      const rest = raw.slice(match.index).replace(/^\s*&&\s*/, '');
      return `${prelude}\n&&\n${formatServeCommand(rest)}`;
    }
  }
  const tokens = splitWords(cmd);
  if (tokens.length <= 4) return String(cmd || '');
  const lines = [];
  let i = 0;
  while (i < tokens.length && /^[A-Za-z_][A-Za-z0-9_]*=/.test(tokens[i])) {
    lines.push(`export ${tokens[i]}`);
    i++;
  }
  if (tokens[i]) {
    const head = [tokens[i++]];
    if (tokens[i] && !tokens[i].startsWith('--') && !/^[A-Za-z_][A-Za-z0-9_]*=/.test(tokens[i])) head.push(tokens[i++]);
    if (tokens[i] && !tokens[i].startsWith('--') && !/^[A-Za-z_][A-Za-z0-9_]*=/.test(tokens[i])) head.push(tokens[i++]);
    lines.push(head.join(' '));
  }
  while (i < tokens.length) {
    const t = tokens[i++];
    if (t.startsWith('--')) {
      const vals = [];
      while (i < tokens.length && !tokens[i].startsWith('--') && !/^[A-Za-z_][A-Za-z0-9_]*=/.test(tokens[i])) {
        vals.push(tokens[i++]);
      }
      lines.push([t, ...vals].join(' '));
    } else {
      lines.push(t);
    }
  }
  const envCount = lines.findIndex(line => !line.startsWith('export '));
  const firstCmdLine = envCount < 0 ? lines.length : envCount;
  const formatted = lines.map((line, idx) => {
    const isCommandPart = idx >= firstCmdLine;
    const hasNextCommandPart = lines.slice(idx + 1).some(next => !next.startsWith('export '));
    return isCommandPart && hasNextCommandPart ? `${line} \\` : line;
  }).join('\n');
  if (mlxDeepSeekV4Compat) {
    return [
      '# Odysseus runtime compatibility: using sanitized MLX DeepSeek-V4 shim.',
      formatted,
    ].join('\n');
  }
  return formatted;
}

// The text of the command box as the single line that is launched.
export function serveCommandToRun(cmd) {
  let raw = String(cmd || '');
  const lines = raw.split(/\r?\n/)
    .map(s => s.trim().replace(/\s*\\$/, '').trim())
    .filter(s => s && !s.startsWith('#'));
  const env = [];
  const body = [];
  for (const line of lines) {
    const m = line.match(/^export\s+([A-Za-z_][A-Za-z0-9_]*=.*)$/);
    if (m) {
      env.push(m[1]);
    } else if (/^[A-Za-z_][A-Za-z0-9_]*=\S+$/.test(line)) {
      env.push(line);
    } else {
      body.push(line);
    }
  }
  raw = [...env, ...body].join(' ');
  return raw
    // A lone backslash is a line break that lost its line. Left in place it
    // would join the next option: `\ --model` reads as the word ` --model`.
    .replace(/(^|\s)\\(?=\s)/g, '$1')
    .replace(/MODEL_FILE=\$\(\{\s+/g, 'MODEL_FILE=$({ ')
    .replace(/\s+\}\s+\|\s+head\s+-1\)/g, ' } | head -1)')
    .replace(/\s*;\s*/g, '; ')
    .replace(/\s*\|\|\s*/g, ' __ODY_OR__ ')
    .replace(/\s*\|\s*/g, ' | ')
    .replace(/\s+__ODY_OR__\s+/g, ' || ')
    .replace(/\s+/g, ' ')
    .trim();
}
