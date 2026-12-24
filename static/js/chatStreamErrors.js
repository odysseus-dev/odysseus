/** Build a terminal stream error while preserving provider-supplied text. */
export function createTerminalStreamError(payload = {}) {
  const rawError = payload.error;
  const message = (
    payload.text
    || (typeof rawError === 'string' ? rawError : rawError?.message)
    || `Error ${payload.status || 'unknown'}`
  );
  const error = new Error(message);
  error.name = 'TerminalStreamError';
  error.terminalStreamError = true;
  error.status = payload.status;
  return error;
}

/** Readable text for a failed HTTP response: FastAPI `detail`, or a provider `message`. */
export function httpErrorText(status, body = '') {
  const fallback = `Error ${status}`;
  let data;
  try {
    data = JSON.parse(body);
  } catch {
    return body && body.length < 200 ? body : fallback;
  }
  const detail = data?.detail ?? data?.error ?? data;
  const first = Array.isArray(detail) ? detail[0] : detail;
  const text = typeof first === 'string' ? first : first?.message || first?.msg;
  return typeof text === 'string' && text.trim() ? text : fallback;
}

/**
 * True only when a provider says the model or server cannot take tool calls.
 * A tool that failed, or a word such as "automatic", is not that.
 */
export function reportsMissingToolSupport(message) {
  return /\b(?:does not|doesn['\u2019]?t|do not|don['\u2019]?t|cannot|can['\u2019]?t) support (?:\w+ ){0,2}tools?\b/i.test(message)
    || /\btools?(?: (?:use|calls?|calling|choice))? (?:is|are) not supported\b/i.test(message)
    || /\bno endpoints found that support tool use\b/i.test(message)
    || /\btool choice requires --enable-auto-tool-choice\b/i.test(message);
}

/** Only connection-class stream failures are safe to resubmit automatically. */
export function isRecoverableStreamError(error) {
  if (!error || error.terminalStreamError || error.name === 'TerminalStreamError') return false;
  if (error.name === 'TypeError') return true;
  const message = (error.message || '').toLowerCase();
  if (/\btool\b|unsupported|json|parse|\b4\d\d\b|\b5\d\d\b/.test(message)) return false;
  return /network|fetch|connection|reset|closed|aborted|stream|tim(?:e|ed)\s?out|econn|eof/.test(message);
}
