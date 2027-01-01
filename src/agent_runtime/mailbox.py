"""Owner-scoped identity for an active mailbox reader."""
from dataclasses import dataclass
import json
import re

from src.owner_identity import acting_owner, is_local_operator

from .resources import ResourceIdentityError


def _visible_account(owner, account_id, *columns):
    from core.database import EmailAccount, SessionLocal
    from sqlalchemy import and_, func, or_, true

    with SessionLocal() as db:
        return db.query(*(getattr(EmailAccount, column) for column in columns)).filter(
            EmailAccount.id == account_id, EmailAccount.enabled.is_(True),
            true() if is_local_operator(owner) else or_(EmailAccount.owner == owner, and_(
                or_(EmailAccount.owner.is_(None), EmailAccount.owner == ""),
                or_(func.lower(EmailAccount.imap_user) == owner,
                    func.lower(EmailAccount.from_address) == owner),
            )),
        ).one_or_none()


def _account_revision(owner, account_id):
    return _visible_account(owner, account_id, "created_at", "updated_at")


def reader_account_label(owner, account_id):
    """The open email's account as the email tools print it, or ''."""
    owner = acting_owner(owner)
    if not owner or not account_id:
        return ""
    row = _visible_account(owner, account_id, "name", "imap_user", "from_address")
    if row is None:
        return ""
    name, user, address = row
    return " ".join(f"{name or user} <{user or address or '?'}>".split())


def open_email_arguments(args, *, uid, folder, account_id, label="", assume_account=False):
    """A read of the open email, written the one way its permission is stored.

    The permission holds the internal account ID. The model sees the account's
    name, as the email tools print it, and may pass the name, the address or
    nothing. Any other email's arguments come back unchanged.
    """
    if not isinstance(args, dict) or str(args.get("uid") or "").strip() != uid:
        return args
    asked_folder = str(args.get("folder") or "").strip()
    asked = " ".join(str(args.get("account") or "").split()).casefold()
    label = label.casefold()
    names = {account_id.casefold(), label, *(part.strip() for part in re.split(r"[<>]", label))} - {""}
    if asked_folder and asked_folder.casefold() != folder.casefold() or not (asked in names if asked else assume_account):
        return args
    return {**args, "uid": uid, "folder": folder, "account": account_id}


@dataclass(frozen=True)
class MailboxMessage:
    owner: str
    session_id: str
    account_id: str
    folder: str
    uid: str
    account_revision: tuple

    @classmethod
    def from_reader(cls, reader, *, owner, session_id):
        if not isinstance(reader, dict) or not owner or not session_id:
            return None
        account = reader.get("account")
        folder = reader.get("folder") or "INBOX"
        uid = reader.get("uid")
        if (not isinstance(account, str) or not account or len(account) > 256
                or not isinstance(folder, str) or not folder or len(folder) > 1024
                or any(char in folder for char in "\x00\r\n")
                or not isinstance(uid, str) or not re.fullmatch(r"[1-9][0-9]{0,9}", uid)
                or int(uid) > 2**32 - 1):
            return None
        revision = _account_revision(owner, account)
        if revision is None or any(value is None for value in revision):
            return None
        return cls(owner, session_id, account, folder, uid, tuple(revision))

    def to_dict(self):
        return {"owner": self.owner, "session_id": self.session_id, "account_id": self.account_id,
                "folder": self.folder, "uid": self.uid,
                "account_revision": [value.isoformat() for value in self.account_revision]}

    def bind_read(self, content, *, owner, session_id):
        if ((acting_owner(owner), session_id) != (self.owner, self.session_id)
                or _account_revision(self.owner, self.account_id) != self.account_revision):
            raise ResourceIdentityError("Selected mailbox account changed or is inaccessible")
        args = json.loads(content)
        if isinstance(args, dict) and args.get("account") not in (None, self.account_id):
            args = open_email_arguments(
                args, uid=self.uid, folder=self.folder, account_id=self.account_id,
                label=reader_account_label(self.owner, self.account_id))
        expected = {"uid": self.uid, "folder": self.folder, "account": self.account_id}
        if (not isinstance(args, dict) or set(args) - expected.keys()
                or any(args[key] != expected[key] for key in args)):
            raise ResourceIdentityError("Proposed email read differs from the selected message")
        return json.dumps(expected, sort_keys=True)

    def bind_read_authority(self, authority):
        """Narrow the reader's offer to exactly the authenticated selection."""
        from dataclasses import replace
        from .authority import ExactOperation, OperationGrant
        from .remote_resources import seal_backends

        if authority.inherited or (authority.owner, authority.session_id) != (self.owner, self.session_id):
            return authority, False
        operation = ExactOperation.normalize("read_email", json.dumps({
            "uid": self.uid, "folder": self.folder, "account": self.account_id,
        }))
        if authority.restricted(operation):
            return authority, False
        backend = seal_backends(("read_email",), owner=self.owner)
        if not backend:
            return authority, False
        grants = tuple(grant for grant in authority.grants if grant.tool != "read_email")
        return replace(
            authority, grants=(*grants, OperationGrant("read_email", inputs=frozenset({operation.input}))),
            backend_resources=tuple(dict.fromkeys((*authority.backend_resources, *backend))),
        ), True
