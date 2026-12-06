# AGENTS.md

Odysseus is a **public, self-hosted project**. Every commit, doc, example, test,
screenshot, and issue attachment may be published. Write as if a stranger will
clone this repository on a different machine tomorrow.

## Non-negotiables

- **No machine-specific paths.** Never hardcode `/home/<user>`, `/Users/<user>`,
  drive letters, usernames, hostnames, or a contributor's checkout. Use
  `pathlib`, `DATA_DIR`, `get_app_root()`, or an environment variable with a
  portable default.
- **No secrets or private data.** Never commit `.env` files, API keys, tokens,
  cookies, auth files, session dumps, email/WhatsApp content, browser profiles,
  logs, personal documents, or generated `data/` state. Use placeholders.
- **Never hardcode private information.** Do not put real names, addresses,
  emails, phone numbers, account identifiers, message content, or other personal
  data into code, tests, fixtures, docs, examples, comments, screenshots, or
  error messages. Always use clearly synthetic placeholders.
- **Public defaults must work out of the box.** A fresh clone and the Docker
  compose setup must run without editing a local `.env` for basic behavior.
  Deployment overrides belong in documented environment variables, exactly
  like `.env.example`.
- **Never weaken a security or admin gate for convenience.** If a public user
  cannot use a tool, do not expose the server filesystem, tool output, or a
  path oracle through a nearby route or UI message.
- **Tests must be portable and synthetic.** Use temp dirs and fake accounts.
  Never depend on a contributor's home directory, real inbox, live account, or
  local service state.

## Workspace behavior

- `ODYSSEUS_WORKSPACE_DEFAULT` is an optional explicit override for the
  admin-only workspace default.
- When it is unset, the default workspace is `<data>/workspace`, created on
  demand. It must stay inside the persistent data directory and remain
  portable across clones, Docker, and operating systems.
- A workspace scopes file tools; it is **not** a sandbox. Do not describe it as
  one, and do not use it as a substitute for authentication or tool policy.

## Working in this repository

- Read the surrounding code and existing tests before changing behavior.
- Keep edits minimal and idiomatic; match the existing modules and naming.
- Do not add comments unless they explain non-obvious intent.
- Do not commit, push, or open PRs unless explicitly asked.
- Do not restart services or mutate live user data as part of a test. Use
  isolated fixtures and mocked transports.
- Run the narrowest relevant test suite after changes, then the broader suite
  for shared behavior. Report known pre-existing failures honestly.
- Static assets are cache-busted with query tokens. Bump the referenced token
  when changing HTML/CSS/JS so users receive the fix after a hard refresh.
