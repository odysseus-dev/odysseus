"""Display-only email details captured when an approval is proposed."""

from contextlib import closing
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import sqlite3
import unicodedata

from sqlalchemy.exc import SQLAlchemyError

from src import constants


_ACTIONS = {
    "delete_email": "delete", "archive_email": "archive", "mark_email_read": "mark_read",
    "unsubscribe_email": "unsubscribe", "reply_to_email": "reply", "send_email": "send",
    "block_sender": "block_sender", "bulk_email": "", "manage_email_state": "",
}
_LISTINGS = {"list_emails", "search_emails", "scan_spam", "scan_email_unsubscribes"}


def _text(value, limit=160):
    value = str(value or "")
    plain = "".join(" " if unicodedata.category(c).startswith("C") or c in "\u034f\u115f\u1160\u3164\uffa0"
                    else c for c in value)
    plain = " ".join(plain.split())
    return plain if len(plain) <= limit else plain[:limit - 1] + "…"


# The built-in mail server returns text. Accept only complete, numbered rows
# in its own format, never arbitrary lines in a summary or message.
_ROW = re.compile(
    r"(?P<number>[0-9]+)\. \*\*(?P<subject>.*)\*\*\n"
    r"   From: (?P<sender>.*)\n(?:   Date: .*\n)?"
    r"(?:   UID: (?P<list_uid>[0-9]+)(?:\n )?  Folder: (?P<list_folder>.+)"
    r"|   Folder: (?P<search_folder>.+)\n   UID: (?P<search_uid>[0-9]+))"
    r"\n   Account: (?P<account>.+)"
    r"(?:\n   (?:Source|To|Summary|Attachments|Spam score|Label|Reasons|Score|Method [0-9]+): .*)*"
)
_READER = re.compile(
    r"^\*\*Subject:\*\* (?P<subject>.*)\n\*\*From:\*\* (?P<sender>.*)\n\*\*Date:\*\* .*\n"
    r"\*\*UID:\*\* (?P<uid>[0-9]+)\n\*\*Folder:\*\* (?P<folder>.+)\n"
    r"\*\*Account:\*\* (?P<name>.+) \((?P<address>[^()\s]+)\)\n\*\*Message-ID:\*\* "
)


def _observed_headers(tool, output):
    if tool == "read_email":
        match = _READER.match(output)
        if not match:
            return []
        account = f'{match["name"]} <{match["address"]}>'
        return [((account, match["folder"], match["uid"]), match)]
    if tool not in _LISTINGS:
        return []
    parts = re.split(r"(?m)^(?=[0-9]+\. \*\*)", output)
    # A query echoed in a no-results response is model input, not a row.
    count = re.fullmatch(
        r"(?:\[EMAIL ACCOUNT (?:CONTEXT|ERRORS): .*\]\n+)*"
        r"Found ([0-9]+) (?:email\(s\)(?: matching \".*\")?:"
        r"|(?:unsubscribe|likely spam) candidate\(s\) from [^\n]+\nReview .*)\n+",
        parts[0],
    )
    if not count or count[1] != str(len(parts) - 1):
        return []
    rows = []
    for number, part in enumerate(parts[1:], 1):
        match = _ROW.fullmatch(part.rstrip("\n"))
        if not match or match["number"] != str(number):
            return []
        key = (match["account"], match["list_folder"] or match["search_folder"],
               match["list_uid"] or match["search_uid"])
        rows.append((key, match))
    return rows


def remember_headers(backend, tool, output):
    from src.agent_runtime.invocation import current_invocation

    turn = current_invocation()
    if (not turn or not isinstance(output, str)
            or (turn.owner, turn.session_id) != (backend.owner, backend.session_id)):
        return
    _collect_headers(turn.email_headers, tool, output)


def _collect_headers(headers, tool, output, wanted=None):
    for key, match in _observed_headers(tool, output):
        if wanted is not None and key not in wanted:
            continue
        header = (_text(match["sender"]), _text(match["subject"]))
        if headers.setdefault(key, header) != header:
            headers[key] = None


def _earlier_headers(turn, wanted):
    """Use completed lookups in this chat only, never provider messages or card text."""
    from core.models import ChatMessage
    from src.email_targets import observations_from_events
    from src.owner_identity import acting_owner

    session = turn.history_session
    if (not turn.session_id or getattr(session, "id", None) != turn.session_id
            or acting_owner(getattr(session, "owner", None)) != turn.owner):
        return {}

    headers = {}
    for message in getattr(session, "history", None) or ():
        if not isinstance(message, (dict, ChatMessage)) or message.get("role") != "assistant":
            continue
        metadata = message.get("metadata")
        events = metadata.get("tool_events") if isinstance(metadata, dict) else None
        if not isinstance(events, list):
            continue
        for event in events:
            if (not isinstance(event, dict) or event.get("execution_attempted") is not True
                    or event.get("exit_code") != 0 or event.get("operation_succeeded") is False
                    or event.get("ask_user")):
                continue
            tool = str(event.get("tool") or "").removeprefix("mcp__email__")
            if tool != "read_email" and tool not in _LISTINGS:
                continue
            try:
                observations = observations_from_events([event])
            except RecursionError:
                # Ignore malformed deeply nested JSON in stored events.
                continue
            for seen in observations:
                if seen.ok and seen.ran:
                    _collect_headers(headers, seen.tool, seen.text, wanted)
    return headers


@dataclass(frozen=True)
class _Account:
    id: str
    name: str
    user: str
    address: str
    is_default: bool = False

    @property
    def label(self):
        address = self.user or self.address
        return f"{self.name} <{address}>" if address else self.name or self.id


def _account(accounts, selector):
    if not selector:
        return accounts[0] if len(accounts) == 1 else None
    for account in accounts:
        if selector == account.id:
            # Mail results identify accounts by their displayed label.
            return account if sum(a.label == account.label for a in accounts) == 1 else None
    key = selector.strip().lower()
    if key == "default" and not any(a.name.strip().lower() == key for a in accounts):
        defaults = [a for a in accounts if a.is_default]
        return defaults[0] if len(defaults) == 1 else None
    labels = [a for a in accounts if (a.user or a.address) and a.label.lower() == key]
    if labels:
        return labels[0] if len(labels) == 1 else None

    # The mail transport also accepts fragments. Never name an email from
    # a fuzzy match or an exact name that could select another account first.
    matches = []
    normalized = re.sub("[^a-z0-9]", "", key)
    for account in accounts:
        fields = [(s or "").lower() for s in (account.name, account.user, account.address)]
        if any(key in s or (normalized and normalized == re.sub("[^a-z0-9]", "", s)) for s in fields):
            matches.append(account if key in fields else None)
    return matches[0] if len(matches) == 1 else None


def _indexed_headers(owner, selector, folder, uids):
    from core.database import EmailAccount, SessionLocal
    from sqlalchemy import func

    with SessionLocal() as db:
        rows = db.query(EmailAccount.id, EmailAccount.name, EmailAccount.imap_user,
                        EmailAccount.from_address, EmailAccount.is_default).filter(
            func.lower(EmailAccount.owner) == owner, EmailAccount.enabled.is_(True),
        ).all()
    account = _account([_Account(*row) for row in rows], selector)
    headers = {}
    if account and uids:
        path = Path(constants.SCHEDULED_EMAILS_DB).resolve()
        try:
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0)) as db:
                for start in range(0, len(uids), 500):
                    batch = uids[start:start + 500]
                    placeholders = ",".join("?" for _ in batch)
                    for uid, name, address, subject in db.execute(
                        "SELECT uid, from_name, from_address, subject FROM email_message_index "
                        f"WHERE owner=? AND account_key=? AND folder=? AND uid IN ({placeholders})",
                        (owner, account.id, folder, *batch),
                    ):
                        sender = f"{_text(name, 70)} <{address}>" if name and address else name or address
                        headers[str(uid)] = (sender, subject)
        except sqlite3.Error:
            # Missing, locked or not yet initialized. Never fall back to IMAP.
            pass
    return account, headers


def _fixture_headers(owner, selector, folder, uids):
    from src.fixture_email import _messages

    accounts, rows = {}, []
    for index, row in enumerate(_messages(), 1):
        if row.get("owner") != owner:
            continue
        key = row.get("account_id") or "primary-inbox"
        accounts[key] = _Account(key, row.get("account") or "Primary Inbox",
                                 row.get("account_email") or row.get("to") or owner, "", key == "primary-inbox")
        if (row.get("folder") or "INBOX") == folder:
            rows.append((key, str(row.get("uid") or index), row))
    account = _account(list(accounts.values()), selector)
    headers = {}
    wanted = set(uids)
    for key, uid, row in rows:
        if account and key == account.id and uid in wanted:
            headers[uid] = None if uid in headers else (row.get("from"), row.get("subject"))
    return account, headers


def email_preview(tool, content, owner, session_id=""):
    tool = tool.removeprefix("mcp__email__")
    if tool not in _ACTIONS:
        return None
    try:
        args = json.loads(content)
    except (ValueError, RecursionError):
        return None
    if not isinstance(args, dict):
        return None
    action = _ACTIONS[tool] or str(args.get("action") or "").strip()
    if tool == "mark_email_read" and not args.get("read", True):
        action = "mark_unread"
    if action == "delete" and args.get("permanent"):
        action = "delete_permanently"
    if tool == "reply_to_email" and args.get("reply_all"):
        action = "reply_all"
    folder = str(args.get("folder") or ("Archive" if action == "unarchive" else "INBOX"))
    selector = str(args.get("account") or "")
    if tool in {"bulk_email", "block_sender"}:
        values = args.get("uids") or []
    else:
        values = [args["uid"]] if "uid" in args and tool != "send_email" else []
    all_unread = tool == "bulk_email" and bool(args.get("all_unread"))
    uids = [] if all_unread or not isinstance(values, list) else list(dict.fromkeys(str(v) for v in values))

    account, headers = None, {}
    if owner:
        lookup = _fixture_headers if os.getenv("ODYSSEUS_EMAIL_FIXTURE") == "1" else _indexed_headers
        try:
            account, headers = lookup(owner, selector, folder, uids)
        except (SQLAlchemyError, OSError, ValueError, TypeError):
            pass

    if account and uids:
        from src.agent_runtime.invocation import current_invocation

        turn = current_invocation()
        if turn and (turn.owner, turn.session_id) == (owner, session_id):
            missing = set()
            for uid in uids:
                key = (account.label, folder, uid)
                if key in turn.email_headers:
                    headers[uid] = turn.email_headers[key]
                elif uid not in headers:
                    missing.add(key)
            if missing:
                for (_, _, uid), header in _earlier_headers(turn, missing).items():
                    headers[uid] = header

    preview = {"action": _text(action), "account": _text(account.label if account else selector)}
    if tool == "send_email":
        for field in ("to", "cc", "bcc"):
            recipients = args.get(field)
            if recipients:
                values = recipients if isinstance(recipients, list) else str(recipients).split(",")
                preview[field] = [_text(r) for r in values]
        preview["subject"] = _text(args.get("subject"))
        return preview

    preview["folder"] = _text(folder)
    if tool == "block_sender" or action == "unblock_sender":
        preview["sender"] = _text(args.get("sender"))
        preview["move_existing"] = tool == "block_sender" and bool(args.get("move_existing", True))
    if all_unread:
        preview["all_unread"] = True
    else:
        messages = []
        for uid in uids:
            item = {"uid": _text(uid)}
            if header := headers.get(uid):
                item.update(sender=_text(header[0]), subject=_text(header[1]))
            messages.append(item)
        preview["messages"] = messages
    return preview
