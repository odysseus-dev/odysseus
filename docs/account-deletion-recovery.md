# Account deletion and upload recovery

Account deletion revokes the account and removes its SQL data before the
non-SQL cleanup stages. A successful response means all required stages
finished. A failure after SQL commit leaves the account disabled and its
username reserved in the authentication deletion tombstone. Do not remove
the tombstone to make the username available.

## Retrying deletion

- HTTP 409 indicating active upload writes means the owner fence was busy.
  No deletion stage started. Let the existing request finish or cancel it
  normally, then retry the same account deletion.
- HTTP 500 reporting incomplete cleanup means the account remains disabled.
  Resolve the named stage and retry deletion as an administrator. The retry
  re-runs SQL cleanup and checks surviving references before unlinking files.
- A shared file is deliberately retained when another live/backup index row
  or a surviving durable application reference still identifies it.
- A missing confined file is a valid interrupted-deletion outcome. An old
  external path alone does not prove that the private bytes are gone.

## Restricted operator recovery

The configured upload directory contains the ordinary `uploads.json` and
`uploads.json.bak` indexes. Account deletion additionally records outstanding
obligations in `.deletion-recovery/<sha256(normalized username)>.json`.
This directory and its records are restricted operator data (0700/0600 on
POSIX). They may contain private filenames and upload metadata. They are
not an application download API. A journal survives unrelated index writes,
a failed reference scan, an interrupted unlink, and a failed index commit.

When the log reports an unsafe or unresolved upload:

1. Back up the auth store, both indexes, and the affected recovery journal
   to restricted operator storage. Keep the deletion tombstone intact.
   Stop application writers before performing any manual repair.
2. Inspect the journal's `obligations`, the original recorded path, current
   resolved path, upload ID, owner, checksum, and any
   `cleanup_recovery.reason`. Compare with the live and backup indexes and
   surviving application references. Do not assume a missing mount or a
   different file with the same name is safe to remove.
3. For a known relocated private upload, restore the verified file into the
   authorized upload directory under its exact historical ID. The retry
   locates a unique confined candidate and verifies the recorded SHA-256
   before unlinking it. Historical UUID extensions containing ASCII
   underscores and hyphens are accepted only in deletion/reference
   discovery; the public upload ID validator is unchanged.
4. For an external path that still exists, a symlinked parent, an invalid
   ID, an inconsistent checksum, a corrupt index, or multiple candidates,
   repair the underlying mount/index/permissions or resolve the identity
   with the responsible storage operator. If the file is private and
   must be moved or removed outside the application root, do that only
   under independently verified storage ownership. If metadata must be
   corrected, reconcile the affected row and its corresponding journal
   obligation together while writers are stopped; preserve the original
   evidence in the restricted backup. A valid confined, verified-absent
   path can be retried after the operator has independently established
   absence. Never mark an unknown file absent or remove a journal entry
   merely to unlock the username.
5. Restart the application and retry the normal deletion endpoint. It
   removes the journal only after the required file unlinks and index
   writes have completed, then finalizes the authentication tombstone.

A backup-only file must have a matching recorded SHA-256 before it is
unlinked. Corrupt or unreadable indexes fail closed, even if a quick
inspection suggests that the target owner has no uploads.

## Concurrency and platform boundaries

Owner-scoped reference leases remain held through the durable SQL
transaction, including rollback/close. Deletion holds the corresponding
exclusive owner fence across revocation, SQL cleanup, reference discovery
and upload deletion. The reference scan uses one database snapshot, not
an old cached result. Upload/import operations keep their admitted
lifecycle and owner fence through derived document/gallery persistence.
Unrelated owners do not contend on the owner fence. The index lock is not
held during the database scan.

The hidden `.reference-locks` directory contains stable lock inodes named
by an owner hash; do not remove lock files while any process may be using
them. The POSIX unlink path pins directories without following symlinks.
Windows uses conservative nonblocking byte-range locks and rejects parent
reparse points; native Windows/macOS and network-filesystem validation are
separate release gates.

This upload-specific fence is not a replacement for the shared account
identity and mailbox/rename lifecycle contract described below.

## Account generation, background work and username reuse

A username is the ownership key, not the account identity. Each account
record carries an immutable generation, its `created` stamp: rename keeps
it, and deleting then recreating a username produces a new one. Records
written without it (the `setup.py` bootstrap admin, hand-edited stores) are
assigned one once, durably, under the auth file lock. Notes, upload and
agent writes, and email calendar settlement compare the generation they were
admitted with against the current one and refuse stale work.

Email poll passes, scheduled deliveries, running scheduled tasks and
individual agent tool and image operations register with the in-process
account operation registry. They check the account generation before
dispatch. Before changing account state, deletion closes admission for
the username and waits up to 30 seconds for registered work to finish.
If work remains, deletion returns 409 and the account stays active.
Rename returns 409 immediately when work for the old name is registered. Rename
moves every owner-scoped row in the scheduled-email store (queued sends,
caches and calendar settlement obligations) to the new name in one
transaction, and moves it back if the main database migration fails.

Run one application instance per data store. The registry is per process.
A separately scheduled `odysseus-mail poll-scheduled` worker checks the
same durable generation before SMTP and before appending to Sent. Pause
external drivers for account maintenance. A delivery already submitted to
an external service can still complete. Agent turns retain their generation
and recheck it at operation boundaries, independent of turn completion.

After upgrading, browser sessions issued before the account generation
was stored with the cookie require sign-in. Review any authenticated
scheduled task that pauses for missing or stale authority. Resave the
task's prompt, type or action under the intended owner and resume it.
