# Application key preflight and session header recovery

## Before restarting an upgraded instance

Keep the database, optional JSON stores and their matching application key
together in a protected backup. Stop every application process before manual
repair or key rotation. Do not copy secret-bearing files into an issue, log,
or shared diagnostic.

Startup checks each structurally encrypted record in the known database
columns and file-store credential fields before migrations write data. A
missing key, or a key that authenticates none of the encrypted records, stops
startup. A successful decryption proves only that particular record belongs
to the key; it does not prove that other unreadable tokens are corrupt.

The optional stores are vault, settings, integrations, embedding endpoint,
Cookbook state and user preferences. Missing and byte-empty/whitespace-only
stores contain no observable ciphertext. Empty files are left untouched and
reported: restore an expected configuration from backup or remove a genuinely
empty placeholder. Nonempty malformed JSON, duplicate keys, unexpected root
types, inaccessible files and nonregular or symlinked leaf paths stop startup.
This is intentional: unknown persistent state must not be overwritten by
defaults or hidden by generating a new key. Keep the original file and key,
repair its permissions or restore a verified regular JSON file. Do not
silently discard the original. Ordinary preference values may contain arbitrary JSON without becoming
credential candidates. The generic preference PUT/PATCH API reserves the
internal owner map and CalDAV configuration keys; use the typed calendar
API to change credentials. A malformed reserved subtree can contain genuine
ciphertext: startup retains it and checks candidate tokens, without logging
their contents. With only marker-like strings and no actual token shape,
startup may continue; the affected feature refuses to overwrite malformed
configuration. Historical ciphertext-shaped input in a reserved subtree
with no authenticating key is ambiguous and requires offline repair rather
than disabling key verification. All six optional store readers distinguish
missing/empty files from unknown JSON state, and their guarded writers refuse
to replace malformed bytes. Existing per-owner malformed preference entries
are retained; unrelated valid owners can still update their preferences.

## Session headers

Supported legacy JSON wrapping (up to three scalar decoding layers) is
normalized only after ciphertext authentication. Existing valid tokens are
not re-encrypted merely to remove quotes. Excessively wrapped ciphertext
and unknown deeper scalar encodings require offline inspection rather than
being treated as plaintext. A wrong or missing key refuses migration before
DDL and row changes.

Unreadable legacy header values are kept in an encrypted recovery envelope
in the session's own `headers_quarantine` column. A mixed set of readable
and unreadable encrypted headers can be recovered without discarding the
unreadable original when the active key has authenticated stored data.
An existing recovery envelope in the old `headers` column is moved into
the recovery column. Ordinary header consumers see empty active headers
until they are reconfigured. Ordinary writes only update active headers,
so they cannot silently erase the recovery material. Account and session
deletion remove the entire session row, including its quarantine.

If a session already has retained recovery material and another damaged
header value is encountered, startup refuses to overwrite either value.
Resolve the earlier recovery offline before attempting another repair.

## Controlled recovery

1. Stop the application and take a protected database and key backup.
2. With the matching key and database in a restricted offline environment,
   use `core.session_header_migration.read_session_header_quarantine(engine, session_id)`
   to inspect the retained original. It returns secret-bearing data: do not
   print it, send it to an LLM, or expose it via an API. A retained ciphertext
   may need its own original key; the envelope does not establish that the
   current key can decrypt the original.
3. Review the value and reconfigure active headers through the normal
   authorized session/endpoint flow. Never automatically reactivate
   unverified recovery material. The recovery column remains until the session
   is deleted, or an operator explicitly removes it during offline repair
   after a verified backup and recovery decision.
4. Verify active headers and recovery envelopes with
   `verify_session_headers_readable(engine)`, then restart and verify the
   expected owner and endpoint behavior.

The header-only rotation helper `rotate_session_headers_key` rotates active
headers and their recovery envelopes together in one database transaction.
It does **not** rotate other app-key consumers. Do not replace the global
application key after rotating only this subsystem. Keep all original keys
and matching backups until the complete rotation is independently verified.
An emergency plaintext downgrade never converts the recovery column to
plaintext; migrate old in-column quarantine before attempting that downgrade.
