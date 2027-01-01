# Legacy mailbox ownership recovery

Authentication-enabled installations expose only explicitly owned mailboxes.
The old automatic assignment to the first administrator has been removed.
A current sole user, an administrator role, a matching username or mailbox
address are not proof of historical ownership.

Before the old auth format is upgraded, startup can restore ownerless rows
only if the persisted top-level single-user auth record contains an explicit
valid username and bcrypt hash, with no user map or deletion records and no
conflicting explicit mailbox owner. The database records the assessment and
any assignments in one transaction. Otherwise ownerless records are preserved,
not automatically assigned. Flat settings import is also marked transactionally
so a deleted mailbox cannot be silently re-created on restart.

## Operator-only recovery

1. Stop **all** application, MCP and email worker processes. Back up the DB,
   auth configuration and app key together. Use the same configured database
   and data directory as the deployment. Do not copy secret values into logs.
2. As the trusted deployment operator (OS access to the data store), run
   `python -m scripts.resolve_legacy_mailbox list`. It returns only unresolved
   account IDs, enabled status and default status. Verify historical ownership
   from records you already control; neither an address match nor a user's
   request is sufficient evidence.
3. For each independently verified binding, run
   `python -m scripts.resolve_legacy_mailbox resolve ACCOUNT_ID USER --confirm ACCOUNT_ID:USER`.
   Use the normalized username. The operation requires an existing active user
   and configured admin, refuses reassignment of owned rows, and stores the
   assignment and non-secret audit receipt in the same DB transaction. It
   preserves an existing target default. Do not run this as an agent tool.
4. Restart and verify the target owner can access the mailbox and other users
   cannot. If provenance is unclear, leave the mailbox unresolved.

Resolution deliberately does not transfer historical ownerless message caches,
scheduled actions, or calendar extraction settlements: their ownership is
not established by the account binding. Review them separately offline. The
audit receipt is removed with its mailbox through its foreign key. Explicit
auth-disabled mode retains local operator access; turning off auth is not
a safe way to recover private data in a multi-user installation. In authenticated
mode, shell commands must select an explicit owner (`odysseus-mail list --owner USER`).
MCP resolves accounts using the configured database, never a stale default
SQLite copy when PostgreSQL or a custom SQLite database is configured.
Global mail environment variables and flat settings are not a named user's
credential fallback; use an explicitly owned mailbox.

## Integration

PR #4 introduces durable calendar settlement state keyed by message and owner
with a mailbox identifier. Named account rename/deletion must preserve that
contract; unresolved caches must never be reassigned automatically. Stop workers
during offline recovery, and qualify rename/deletion and in-flight settlement
recovery with the final combined candidate before release.
