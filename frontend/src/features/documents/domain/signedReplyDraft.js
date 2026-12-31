// Pure builder for the signed-reply email draft. No DOM, no fetch.
import { buildReplyAllCc, extractEmail, REPLY_SEPARATOR } from '../../emailLibrary/replyRecipients.js';
import { _htmlToPlainText } from './documentKinds.js';

function _formatQuoteDate(raw) {
    const d = new Date(raw || '');
    if (!raw || isNaN(d.getTime())) return raw || '';
    return d.toLocaleString([], {
      weekday: 'short', month: 'short', day: 'numeric', year: 'numeric',
      hour: '2-digit', minute: '2-digit',
    });
  }

/**
 * Build the signed-reply draft: To = original sender, Cc = the other
 * original recipients minus the user's own addresses, and the original
 * message quoted below the new text, matching a normal Reply All.
 * `original` is the /api/email/read payload; `reply` is the server's
 * header-only fallback used when the full read is unavailable.
 */
export function _buildSignedReplyContent(reply, original, myAddresses = []) {
    const r = reply || {};
    const o = original || {};
    const mine = (Array.isArray(myAddresses) ? myAddresses : [myAddresses]).filter(Boolean);
    const fromAddress = o.from_address || r.to || '';
    const fromName = o.from_name || r.to_name || '';
    const to = fromAddress;
    const cc = buildReplyAllCc({ to: o.to ?? r.orig_to ?? '', cc: o.cc ?? r.orig_cc ?? '' }, mine)
      .split(',').map(s => s.trim()).filter(Boolean)
      .filter(addr => extractEmail(addr) !== extractEmail(fromAddress))
      .join(', ');
    let subject = (o.subject || r.subject || '').trim();
    if (subject && !/^re\s*:/i.test(subject)) subject = 'Re: ' + subject;
    const messageId = o.message_id || r.in_reply_to || '';
    const references = o.message_id
      ? (o.references ? `${o.references} ${o.message_id}` : o.message_id)
      : (r.references || messageId);

    const header = [
      `To: ${to}`,
      cc ? `Cc: ${cc}` : null,
      `Subject: ${subject}`,
      messageId ? `In-Reply-To: ${messageId}` : null,
      references ? `References: ${references}` : null,
      r.source_uid ? `X-Source-UID: ${r.source_uid}` : null,
      r.source_folder ? `X-Source-Folder: ${r.source_folder}` : null,
    ].filter(Boolean).join('\n');

    const firstName = fromName.trim().split(/\s+/)[0] || '';
    let body = `<p>Hi${firstName ? ' ' + firstName : ''},</p>\n<p>Please find the signed copy attached.</p>\n<p>Best,</p>\n`;

    let origBody = typeof o.body === 'string' ? o.body : '';
    if (!origBody && typeof o.body_html === 'string' && o.body_html) {
      origBody = _htmlToPlainText(o.body_html).replace(/\n{3,}/g, '\n\n').trim();
    }
    if (origBody) {
      const quoted = origBody.split('\n').map(l => '> ' + l).join('\n');
      const who = fromAddress ? `${fromName} <${fromAddress}>`.trim() : fromName;
      body += `${REPLY_SEPARATOR}\nOn ${_formatQuoteDate(o.date || r.orig_date)}, ${who} wrote:\n${quoted}`;
    }
    return `${header}\n---\n${body}`;
  }
