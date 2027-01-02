function line(parent, label, value) {
  const row = document.createElement('div');
  const title = document.createElement('strong');
  title.textContent = label;
  const text = document.createElement('bdi');
  text.textContent = value;
  row.append(title, ' ', text);
  parent.append(row);
}

// Each field has its own element, so text inside one cannot pass for another.
export function renderMessageApproval(send) {
  const box = document.createElement('div');
  box.style.overflowWrap = 'anywhere';
  line(box, send.group ? 'To group' : 'To', send.recipient);
  if (!send.group) line(box, 'Number', send.number || 'Unknown. WhatsApp hides it.');
  if (send.name_by_contact) line(box, 'Check who this is.', 'The contact chose this name. It is not in your contacts.');
  if (send.file) line(box, 'File', `${send.file.name}, ${send.file.type}, ${send.file.size} bytes`);
  if (send.text) {
    line(box, send.file ? 'Caption' : 'Message', '');
    const text = document.createElement('blockquote');
    text.style.whiteSpace = 'pre-wrap';
    text.dir = 'auto';
    text.textContent = send.text;
    box.append(text);
  }
  return box;
}

// Only the server supplies these labels and headers. Keep them out of Markdown.
export function renderEmailApproval(action) {
  const email = action.email;
  const box = document.createElement('div');
  box.style.overflowWrap = 'anywhere';

  function disclosure(label) {
    const details = document.createElement('details');
    const summary = document.createElement('summary');
    summary.className = 'ask-user-option-label';
    summary.style.cursor = 'pointer';
    summary.textContent = label;
    details.append(summary);
    box.append(details);
    return details;
  }

  const messages = email.messages || [];
  const verb = { junk: 'Move to Junk', delete_permanently: 'Permanently delete' }[email.action]
    || email.action.replaceAll('_', ' ').replace(/^./, c => c.toUpperCase());
  line(box, verb, messages.length ? `${messages.length} email${messages.length === 1 ? '' : 's'}` : '');
  // Without a named account, sending may use another one than the default.
  line(box, 'Account', email.account
    || (email.action === 'send' ? 'Sending account selected at send time' : 'Not identified'));
  if (email.folder) line(box, 'Folder', email.folder);
  if (email.sender) line(box, 'Sender', email.sender);
  if (email.move_existing) line(box, 'Move matching messages to Junk', '');
  if (email.all_unread) line(box, 'Every unread email in this folder and account', '');
  for (const [field, label] of [['to', 'To'], ['cc', 'Cc'], ['bcc', 'Bcc']]) {
    if (email[field]) line(box, label, email[field].join(', '));
  }
  if ('subject' in email) line(box, 'Subject', email.subject || '(no subject)');

  let parent = box;
  messages.forEach((message, index) => {
    if (index === 3) parent = disclosure(`Show remaining emails (${messages.length - index})`);
    const row = document.createElement('p');
    parent.append(row);
    if (!('sender' in message)) {
      line(row, `UID ${message.uid}`, 'Email could not be identified');
      return;
    }
    line(row, `UID ${message.uid} · From`, message.sender || '(unknown sender)');
    line(row, 'Subject', message.subject || '(no subject)');
  });

  const args = disclosure('Exact arguments');
  args.open = ['send', 'reply', 'reply_all'].includes(email.action);
  const content = document.createElement('div');
  content.style.whiteSpace = 'pre-wrap';
  content.textContent = action.content;
  args.append(content);
  return box;
}
