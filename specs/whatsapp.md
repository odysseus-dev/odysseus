# WhatsApp

Last updated: dev@50e56acb | 2026-12-31

## Scope

This spec covers the optional WhatsApp feature in:

- `whatsapp_bridge/`: the Node process that runs Baileys for one account;
- `src/whatsapp/`: `bridge.py` (process and pipes), `store.py` (storage), `service.py` (accounts and lifecycle), `agent.py` (tools), `names.py` (tool groups);
- `routes/whatsapp_routes.py`, mounted at `/api/whatsapp`;
- `frontend/src/features/whatsapp/`, `static/js/whatsapp.js`, `static/js/settings/whatsapp.js`, `static/css/18-whatsapp.css`.

Baileys is an unofficial library. Linking an account to it breaks the WhatsApp terms of service, and WhatsApp can restrict or ban that account (https://faq.whatsapp.com/1217634902127718). The window and the administrator setting say so before a person connects.

## Turning It On

The `whatsapp` feature flag is off by default and only an administrator can change it. While it is off, every route answers 403, the agent has no WhatsApp tools, and no bridge process runs. Turning it off stops all bridges and keeps the stored chats. Turning it on, or starting the app with it on, starts the bridges of linked accounts.

The bridge needs Node.js 20 or newer (`WHATSAPP_MIN_NODE_MAJOR`) and the packages of `whatsapp_bridge/package-lock.json`. The Docker image has both. Native installs need Node.js and `npm ci --omit=dev` in `whatsapp_bridge/`; the desktop builds carry the bridge files but not Node.js. If something is missing, the status names it and the rest of Odysseus works.

## Accounts and Ownership

- One account per user. The owner is the signed-in user; no route or tool accepts an owner, and a request without one is refused.
- WhatsApp needs sign-in. With `AUTH_ENABLED=false` nothing tells the person apart from another program on the server, so nothing can be read or sent and the window says why.
- Each owner has a separate directory in `DATA_DIR/whatsapp`, a separate SQLite file and a separate bridge process. Ids of chats, messages and drafts only have meaning inside that file, so an id of another user's chat finds nothing.
- Disconnecting logs the device out and deletes the login, chats, drafts and downloads. Deleting a user does the same as a stage of `docs/account-deletion-recovery.md`. Renaming a user moves the directory. Meanwhile other requests for that account get 409.

## Bridge Process

`src/whatsapp/bridge.py` talks to the bridge in JSON lines over stdin and stdout. There is no port. The process gets a short allowlist of environment variables, so it never sees the server's keys. Library output is discarded and never logged. The bridge writes no files: it sends its login state to Python, which encrypts it with `src/secret_storage.py` before it confirms the write.

Message text and contact names are stored in plain text in the owner's SQLite file, like other chat content in `DATA_DIR`.

## Files

Sending takes the id of an upload and resolves it for that owner through the upload handler. Paths are never accepted. Received files are served as downloads with a sandbox CSP and `nosniff`; only a fixed list of raster image types is shown in the window.

## Agent Tools

- Reading: `whatsapp_list_chats`, `whatsapp_read_messages`, `whatsapp_search_messages`, `whatsapp_read_attachment`. Results are untrusted content.
- Drafts: `whatsapp_list_drafts`, `whatsapp_save_draft`.
- Sending: `whatsapp_send_message`, `whatsapp_send_file`.

Tools are offered only while the feature is on and the user has a linked account. `RequestAuthority.permits()` is always false for the sending tools, so each send needs its own approval, also in full-access mode. The card shows the recipient, number, whole text and file, says when the contact chose the shown name or the number is hidden, and the approval is bound to exactly that content. Without a person to answer, such as in a scheduled task, a send is refused. Delegated API tokens get no WhatsApp tools, and `app_api` cannot reach `/api/whatsapp`.

## Tests

Automated tests use `tests/helpers/fake_whatsapp_bridge.py` and never a real account: `tests/test_whatsapp_accounts.py`, `tests/test_whatsapp_agent.py`, `tests/test_whatsapp_bridge_js.py`.

To try the window by hand without WhatsApp, run `python -m tests.helpers.whatsapp_mock_app`. It uses the same stand-in and its own data folder.

## Current Gaps

- Only existing chats can receive a message; there is no new chat by number.
- Marking a chat as read is local and sends no read receipt.
- Each connected user costs one Node.js process.
