"""Pure result planning for compact editor tools."""

from __future__ import annotations


from backend.agent.compact_tool_surface import canonical
from src.agent_runtime.canonical_errors import RunValidationError
from src.owner_identity import is_local_operator
from src.prompt_security import untrusted_context_message


def document_suggestions_event(result, *, failed=False):
    """Return the browser-owned inline-suggestion event for a successful call."""
    if failed or not isinstance(result, dict):
        return None
    suggestions = result.get('suggestions')
    if not result.get('doc_id') or not isinstance(suggestions, list) or not suggestions:
        return None
    return {
        'type': 'doc_suggestions',
        'doc_id': result['doc_id'],
        'suggestions': suggestions,
        **({'reviewed_revision': result['reviewed_revision']} if 'reviewed_revision' in result else {}),
    }


def editor_batch_continues(name, args):
    """Continue exact edits; a review request yields one bounded suggestion set."""
    if canonical(name) == 'suggest_document':
        return False
    items = (args or {}).get('edits')
    count = len(items) if isinstance(items, list) else 0
    return (args or {}).get('more') is True or ('more' not in (args or {}) and count >= 12)


def active_document_context_message(active_document, *, content_override=None):
    """Describe the editor's visible state, including an empty draft.

    The frontend's active-document binding is authoritative UI context.  Its
    content remains untrusted data, while the trusted system prompt defines
    how the model may use that data for the user's current request.
    """
    if active_document is None:
        return None
    title = str(getattr(active_document, 'title', '') or 'Untitled')
    language = str(getattr(active_document, 'language', '') or 'text')
    content = str((getattr(active_document, 'current_content', '')
                   if content_override is None else content_override) or '')
    title_lower = title.strip().casefold()
    is_email = (
        language.casefold() == 'email'
        or title_lower in {'new email', 'new mail', 'new message'}
        or ('To:' in content[:400] and 'Subject:' in content[:400] and '\n---\n' in content)
    )
    kind = 'email draft' if is_email else 'document'
    body = _document_context_body(content)
    if not body:
        body = 'Content (currently empty)'
    message = untrusted_context_message(
        'active editor document',
        f'Open editor kind: {kind}\nTitle: {title}\nLanguage: {language}\n{body}',
    )
    message['_agent_injected'] = 'context'
    return message


def load_active_document_context(active_document, *, owner, session_id, expected=None):
    """Render the persisted editor snapshot identified by this session."""
    from core.database import Document, SessionLocal
    from src.agent_runtime.owned_resources import EditorRevision

    document_id = getattr(active_document, 'id', None)
    if not document_id or not owner or not session_id:
        raise RunValidationError('Active document requires a bound editor selection')
    with SessionLocal() as db:
        document = db.query(Document).filter(
            Document.id == document_id, *(() if is_local_operator(owner) else (Document.owner == owner,)),
            Document.session_id == session_id, Document.is_active.is_(True),
        ).first()
        if document is None and expected is not None:
            return None, None
        if document is None:
            raise RunValidationError('Active document is outside the invocation editor scope')
        revision = EditorRevision.from_document(document, owner=owner, session_id=session_id)
        if expected is not None and revision != expected:
            return None, None
        return active_document_context_message(document), revision


def _document_context_body(content):
    """Project editor HTML into safe model context without embedding images.

    Rich-text documents are stored as HTML so the editor can preserve layout
    and images.  That HTML is not an appropriate model payload when an image
    has a data URI (or a large upload URL): it can make an otherwise ordinary
    prompt enormous and some providers reject or terminate the request.  Keep
    the document markup for the editor, but replace image nodes with a small,
    useful textual marker before injecting the active-document context.
    """
    raw = str(content or '')
    if not raw:
        return ''

    from bs4 import BeautifulSoup

    soup = BeautifulSoup(raw, 'html.parser')
    images = soup.find_all('img')
    if not images:
        return raw

    for image in images:
        alt = str(image.get('alt') or '').strip()
        if len(alt) > 200:
            alt = alt[:200].rsplit(' ', 1)[0].rstrip() + '…'
        marker = f'[Image: {alt}]' if alt else '[Image]'
        image.replace_with(marker)
    return str(soup)


def active_email_context_message(active_email):
    """Describe the email-reader selection without treating mail as instructions."""
    if not isinstance(active_email, dict) or not active_email.get('uid'):
        return None
    lines = [
        'Open email reader',
        f"Message UID: {active_email.get('uid', '')}",
        f"Folder: {active_email.get('folder') or 'INBOX'}",
    ]
    for key, label in (('account', 'Account'), ('subject', 'Subject'), ('from', 'From')):
        if active_email.get(key):
            lines.append(f"{label}: {active_email[key]}")
    if active_email.get('body_preview'):
        lines.extend(['Message body preview:', str(active_email['body_preview'])])
    message = untrusted_context_message('active email reader', '\n'.join(lines))
    message['_agent_injected'] = 'context'
    return message
