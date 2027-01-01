# Historical bcrypt credentials

Before bcrypt 5, hashing and verification used the first 72 bytes of a password.
A standard bcrypt hash does not record its original input length. Existing
unmarked bcrypt accounts therefore retain historical verification semantics,
including equivalence of inputs sharing those first 72 UTF-8 bytes. This is
a compatibility policy, not a way to recover the original suffix. Unicode is
encoded before truncation, even if the boundary splits a code point.

Newly established credentials (creation, bootstrap, change and administrative
reset) reject passwords exceeding 72 UTF-8 bytes and persist
`password_policy: bcrypt-72-v1` alongside the hash. These records reject
overlength verification after the bcrypt comparison. Unsupported policy
values or malformed hashes fail closed. No existing hash is changed on login.

Operators should ask affected account owners to explicitly change their
password to a new compliant value. This replaces the legacy hash and marks
the record. Do not blanket-mark existing hashes: their original length cannot
be inferred. Maintainer approval of the unmarked-record compatibility policy
is required before release.

Regression fixtures use synthetic libxcrypt bcrypt outputs with a fixed
test salt (cost 4); production hashes continue to use bcrypt's generated salt
and configured library default cost. Tests cover legacy ASCII and Unicode
boundary equivalence, incorrect passwords, creation/change/reset and
persistence across restart.
