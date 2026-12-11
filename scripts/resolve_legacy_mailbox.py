"""Offline operator-only resolution of quarantined legacy mailbox ownership.

Run from the deployment's application environment with all workers stopped.
This is not a network route or an agent tool.
"""
import argparse
import json

from sqlalchemy import func


def list_unresolved(db):
    from core.database import EmailAccount
    return [
        {"account_id": row[0], "enabled": row[1], "is_default": row[2]}
        for row in db.query(EmailAccount.id, EmailAccount.enabled, EmailAccount.is_default)
        .filter(func.trim(func.coalesce(EmailAccount.owner, "")) == "")
        .order_by(EmailAccount.id)
    ]


def resolve_mailbox(factory, auth_manager, account_id, owner, confirmation):
    """The trusted local operator must explicitly attest the verified binding."""
    from core.database import EmailAccount, _assign_legacy_mailbox, lock_email_account_owner_mutations
    from src.owner_identity import RESERVED_AUTH_USERNAMES

    owner = owner.strip().lower()
    if not owner or owner in RESERVED_AUTH_USERNAMES or confirmation != f"{account_id}:{owner}":
        raise ValueError("Explicit account-id:owner confirmation required")
    with auth_manager._cross_process_lock():
        users = auth_manager.users
        target = users.get(owner)
        if not target or not target.get("password_hash") or owner in auth_manager._config.get("deleting", {}):
            raise ValueError("Target must be an active configured user")
        if not any(record.get("is_admin") is True for record in users.values()):
            raise ValueError("A configured administrator is required")
        with factory.begin() as db:
            lock_email_account_owner_mutations(db, "", owner)
            row = db.get(EmailAccount, account_id)
            if row is None:
                raise ValueError("Unresolved mailbox not found")
            _assign_legacy_mailbox(db, row, owner, "operator-verified")
    return {"account_id": account_id, "owner": owner, "source": "operator-verified"}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("list")
    assign = sub.add_parser("resolve")
    assign.add_argument("account_id")
    assign.add_argument("owner")
    assign.add_argument("--confirm", required=True, help="Verified account-id:owner")
    args = parser.parse_args()
    from core.database import SessionLocal
    if args.command == "list":
        with SessionLocal() as db:
            print(json.dumps(list_unresolved(db)))
        return
    from core.auth import get_auth_manager
    print(json.dumps(resolve_mailbox(SessionLocal, get_auth_manager(), args.account_id,
                                     args.owner, args.confirm)))


if __name__ == "__main__":
    main()
