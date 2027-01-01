# Telegram

Last updated: dev@d55e3a2a | 2027-01-02

## Scope

This spec covers the optional Telegram bot in:

- `src/telegram/`: `api.py` (Bot API client), `store.py` (storage), `service.py` (polling, linking, commands, replies), `turn.py` (one message through the chat route), `errors.py`;
- `routes/telegram_routes.py`, mounted at `/api/telegram`;
- `InProcessCredential` in `core/middleware.py` and its branch of the auth middleware in `app.py`;
- the Telegram card in Settings, Integrations: `static/js/settings/telegram.js` and `static/index.html`;
- `data/telegram.json`.

It uses the official Bot API over HTTPS. Messages pass through Telegram, and chats with a bot are not end-to-end encrypted. The card says so.

## Turning It On

The bot is off by default. An administrator saves one bot token and turns it on. While it is off there is no task and no request to Telegram; the chats already made stay. Removing the bot deletes the token, every link and every code.

Updates are fetched with long polling, so no public address is needed. `TelegramService` keeps one polling task and holds a lock on `data/telegram.json.poller`, so a second process on the same data cannot poll, on Windows too. It takes over when the first one ends. If another program or a webhook uses the same token, Telegram answers 409; the card says so and the bot retries. A refused token stops the loop until the settings change.

## Linking and Identity

- A signed-in user makes a link in Settings. It carries a random code that works once and ends after `TELEGRAM_LINK_MINUTES`. Only its hash is stored, and a new code replaces the previous one.
- `/start <code>` in a private chat links that Telegram account to that user. One user has one Telegram account, and a linked Telegram account must send `/unlink` before it can join another user.
- The sender is the numeric Telegram id. A message counts only when the chat is private and its id is the sender's id. Groups, channels, bots and business messages are ignored. There is no option to allow everyone.
- A sender who is not linked never reaches a model. `/start` and `/help` answer with setup instructions, anything else gets no answer.
- A link stores the creation stamp of the account. Every message, and every request it makes, checks it again, so a deleted or re-created account does not inherit a link. Renaming a user moves the link, and deleting a user removes it.
- With `AUTH_ENABLED=false` the links belong to the local owner.

API tokens and the agent's internal tool bridge are refused by `/api/telegram`, and `app_api` cannot reach it.

## Running a Message

`turn.ask()` calls `/api/chat_stream` inside the process, in agent mode, in a saved chat named "Telegram". It carries an `InProcessCredential`: a Python object in the ASGI scope that names the owner and the `chat` scope. No HTTP request can create one. From there the request is treated like a chat-scoped API token of that user:

- the route list in `src.api_token_capabilities` applies;
- tools in `NON_ADMIN_BLOCKED_TOOLS` are never offered, also for an administrator, so there are no commands, files, email or calendar. Creating and editing the user's own documents works, listing them does not;
- nothing can be approved, and grants given in the browser do not apply. An action that needs confirmation does not run, also in full-access mode, and the answer tells the user to open the chat in Odysseus.

Messages of one user run one after another, with at most `MAX_WAITING` waiting and `MAX_PARALLEL_ANSWERS` users at a time, and one answer may take `ANSWER_SECONDS`. `/new` waits for the messages sent before it. Direct replies are sent outside the polling loop, and a person who is not linked gets one reply at a time without a retry, so they cannot hold up the others. Answers are plain text, split at Telegram's limit, without link previews. Errors of a model server are not passed on.

The commands are `/start`, `/help`, `/new`, `/status` and `/unlink`. Forwarded messages and anything other than text are refused with an answer.

## Storage and Secrets

`data/telegram.json` (mode 0600) holds the encrypted token, the bot name, the position in Telegram's update list, the links and the hashed codes. File tools cannot open it. A token that is not encrypted is refused, not used.

The token is part of every Bot API address. `api.py` adds it below the HTTP client, so the addresses in logs and exceptions do not have it, and error texts from Telegram are not repeated.

The position is saved before a message is handled. A restart therefore never answers a message twice, and a message that was being answered when the process died is lost. A position older than six days is dropped, because Telegram restarts its numbers after a quiet week.

## Tests

`tests/test_telegram.py` covers the service against `tests/helpers/telegram_mock.py`, `tests/test_telegram_app.py` runs the whole app with it, and `tests/test_telegram_settings_js.py` covers the card. No test uses a real token.

To try it by hand without Telegram or a model, run `python -m tests.helpers.telegram_mock_app`.

## Current Gaps

- As for every API token, the prompt-injection guard refuses to open a web page by address, also when an administrator turned it off. Web search works.
- Proxy environment variables are not used for Telegram.
- Markdown in an answer is shown as written.
- Attachments, voice messages and approvals are not supported.
