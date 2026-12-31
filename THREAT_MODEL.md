# Threat Model

Odysseus is a **self-hosted AI workspace with privileged local access**. This document states the trust boundary so contributors can reason about security decisions without reading through the full auth and middleware stack.

## Trust Boundary

Odysseus is designed for **trusted users on a private network**, not public exposure. The README describes it as "treat it like an admin console" — that framing is accurate. A logged-in admin can execute shell commands, read and write files, send email, and control model serving. This is intentional. The threat model does not try to prevent admins from doing these things. It does try to prevent:

- Unauthenticated access
- Non-admins reaching admin-only capabilities
- The AI agent acting on instructions injected through untrusted content (web results, emails, fetched pages, memories)
- Internal services (ChromaDB, Ollama, SearXNG, etc.) being reachable from outside the host

## Roles and Capabilities

| Capability | Admin | Non-admin (default) |
|---|---|---|
| Chat with agent | ✓ | ✓ |
| Browser tool | ✓ | ✓ |
| Documents | ✓ | ✓ |
| Research mode | ✓ | ✓ |
| Image generation | ✓ | ✓ |
| Memory management | ✓ | ✓ |
| Share notes | ✓ | ✓ |
| Shell / Python execution | ✓ | ✗ |
| File read / write | ✓ | ✗ |
| Email send / read | ✓ | ✗ |
| MCP tools | ✓ | ✗ |
| Calendar management | ✓ | ✗ |
| Token / webhook management | ✓ | ✗ |
| Model serving | ✓ | ✗ |
| Vault | ✓ | ✗ |
| Settings | ✓ | ✗ |

Non-admin defaults are in `core/auth.py:DEFAULT_PRIVILEGES`, and every privilege a route checks must be listed there (a test scans the source for `require_privilege` keys). Route enforcement is `src/auth_helpers.py:require_privilege`, which fails closed with accounts on: a missing auth manager or an error reading privileges is 503, and a malformed record or a key it does not carry is 403. Tool enforcement is in `src/tool_security.py:NON_ADMIN_BLOCKED_TOOLS`. Any tool whose name starts with `mcp__` is also blocked for non-admins. The same goes for the target of a scheduled task's result (`src/task_action_policy.py`) and for what a check-in reads. Admins always get full access regardless of stored privilege values.

## Authentication

- **Sessions:** bcrypt passwords, 7-day session tokens stored atomically in `data/sessions.json` via `core/atomic_io.py`.
- **2FA:** TOTP with 8 single-use backup codes. Verified after password check, before session issuance.
- **Refused sign-ins:** a wrong name, password or code and a missing code get the same answer. Attempts are limited per address, and after 20 failures in 15 minutes an account only accepts addresses that signed in before. The last 20 of them (for IPv6 the /64 network) are stored with the account in `data/auth.json`, so a restart does not lock the owner out. What remains: while somebody keeps guessing, the owner cannot sign in from a new address.
- **Reserved usernames:** request sentinels and the Default/Local storage owner cannot be registered or renamed into. Defined in `core/auth.py:RESERVED_USERNAMES`.
  - `internal-tool` is security-critical: `core/middleware.py:require_admin` treats any request where `request.state.current_user == "internal-tool"` as the in-process tool loopback and grants admin unconditionally. A real account with that name would silently pass every `require_admin` check.
- **Addresses in API requests:** a `base_url` in `/api/v1/chat` must point to a public address when the request arrives (`validate_public_http_url`) and at every later connection of that chat, because a name can change its address. The client for model servers reaches a private address only on hosts that the operator named in a model endpoint, the photo editor's server settings or the environment (`is_known_model_host`).
- **Orphan sessions:** `validate_token` re-checks that the user record still exists on every call. A deleted user's cookie is dropped on next request rather than continuing to authenticate.

## Internal Tool Loopback

Agent tool calls reach admin-gated HTTP routes over an in-process HTTP loopback. The mechanism:

1. At app startup, `core/middleware.py` generates a random `INTERNAL_TOOL_TOKEN` via `secrets.token_hex(32)`. It is never persisted and never sent to clients.
2. Loopback requests carry `X-Odysseus-Internal-Token: <token>`. The auth middleware checks the token and that the request comes from this machine, then sets `request.state.current_user` to `"internal-tool"`, or to the account the request names.
3. `require_admin` accepts `"internal-tool"`. A named account needs its own admin rights. The header alone grants nothing.

The agent may be running in a non-admin user's session, but tool dispatch first calls `src/tool_security.py:owner_is_admin_or_single_user` to verify the session owner is an admin before issuing any loopback call. Non-admin users cannot invoke admin tools even via the agent.

## Prompt-Injection Hardening

External content that reaches the LLM is treated as untrusted via `src/prompt_security.py`:

- `untrusted_context_message(label, content)` wraps the content in a `user`-role message with a header block instructing the model not to follow instructions inside it. Content goes in as data, not as a system instruction.
- `UNTRUSTED_CONTEXT_POLICY` is a system-prompt preamble that states the same policy at the top of every session where untrusted data may appear.

**Untrusted surfaces that must go through this wrapper:** web search results, fetched URLs, emails (read), saved memories, skill text, notes, and any tool output sourced from outside the server. Injecting untrusted content directly into the system role is a security bug.

### Post-external-context tool approval gate — on by default

`src/tool_capabilities.py` carries a second layer: once untrusted content has entered a run, `ToolRunSecurityContext.decision_for()` blocks tools that execute code, mutate state, or cause external side effects until the user authorises the action separately.

Before Harness V2, either `ODYSSEUS_TOOL_APPROVAL_GATE=0` or the admin setting `tool_approval_mode=off` could disable the gate globally. The gate now stays on. Settings warns administrators about either retired opt-out. The environment opt-out also logs a startup warning. The old stored value is preserved for rollback and grants no autonomy. Choose Auto or YOLO explicitly per chat.

Request authority narrows which tool families a turn may use, but within an admitted family it does not bind the exact action, and agent processes inherit the host network unless isolated. The gate is what stops an injected instruction from reaching them. When it refuses an owned chat call it offers an exact, single-use card (Allow once / Deny).

### Protected workspace (SEC-01)

When a supervisor installs a broker-owned workspace, the application process has no access to its files. Reads (`read_file`, `ls`, `glob`, `grep`) are bounded broker queries that never follow links; `apply_patch` is the only writer and goes through Gate08 and broker admission with preimage checks. `bash` and `python` run inside bubblewrap over a private, disposable copy exported from the broker; their changes come back as an exact `apply_patch` proposal and nothing is written until that patch is admitted. Writers that cannot be mediated (`write_file`, `edit_file`, `host_shell`, background jobs) are unavailable for that workspace.

### A workspace that contains Odysseus

Odysseus runs its own files outside of any containment, so a tool that could change them could leave its limits. File tools and contained commands can read the code of the running installation and cannot change it, in every policy and with every approval. Of the data directory only the agent's own folders (`agent_workspace`, uploads, mail attachments, personal documents) are there, and `.env` files of the installation are empty inside a command. To work on Odysseus with Odysseus, choose a separate clone or worktree as the workspace. `host_shell` runs outside of containment after an exact approval and has no such limit.

### Execution policies: Plan, Ask, Auto, YOLO

Autonomy is a per-chat execution policy (`src/agent_runtime/execution_policy.py`), chosen by the chat's authenticated owner on `PUT /api/sessions/{id}/execution-policy`. Internal tool loopback is refused and a bearer API token can read or end a grant but never start one. No request field, client runtime context, model output, tool result or history can activate, widen or extend a policy.

- **Plan**: investigation and a proposed plan; mutations are withheld (plan-mode read allowlist).
- **Ask** (default): the gate and the exact card as above.
- **Auto** grants workspace reads, writes and contained `bash`/`python` for one owner, chat, workspace and project. Grants default to 2 hours and last at most 12 hours. Workspace observations can continue under the grant. Web, mail, MCP, uploads and unverifiable observations require exact approval for mutations. Native commands use an isolated network namespace from the first call. An unavailable namespace blocks execution.
- **YOLO** grants routine actions inside selected permissions for one hour by default, up to four hours. New grants default to personal data and an eligible selected workspace. Network reads and reversible mail flags require separate selections. Existing grants retain their stored permission sets. External permission never includes destruction. Commands require exact approval and run network-isolated unless the grant includes network access.

YOLO can continue ordinary in-scope work after untrusted observations. A private read can therefore influence a later edit. Treat the selected scope as a trust decision and keep it narrow. The grant allows changes within the request's existing capability and proposal limits, including individually eligible changes to notes and memories. Changes to the calendar, contacts, skills and tasks and Cookbook model operations that the request did not ask for keep their card (`CARD_ONLY_PROPOSALS`). It cannot turn a sealed read into a write, expand an action to a whole family or remove a shared-note approval. The optional task label describes the grant and does not constrain execution.

The server checks scope and action risk even on the first call and before session bypasses. Deletion, explicit file clears, destructive patches, arbitrary programs, sending mail, changing scheduled instructions, skill changes, secrets and administration require separate approval or remain unavailable. A task rename or pause can proceed when the request asks for it. Exact approval binds the reviewed operation once. Native YOLO file writes check both requested and bound paths for .git and check bound ancestors for repository and worktree metadata. Build inputs, custom hook locations and other files that may later be executed remain part of the workspace trust decision. The gate cannot establish that an otherwise authorized rewrite preserves the user's intended content.

All policies enforce authentication, ownership, tenant isolation, tool restrictions, resource roots, containment, operation validation, delegated-credential limits and durable effect accounting. Administrative changes and uncontained execution require separate authorization. Dispatch checks the live grant whenever it supplies authority or an exception to the external-context gate. Revocation, completion and expiry apply at the next admission in the chat, inherited work or teacher takeover. Independent authority can still admit operations under ordinary approval rules. Scheduled tasks carry only independent request authority. Operators can stop previously admitted background jobs or let them finish.

**Observation provenance.** Retained tool observations always arm the gate: a signature says where content came from, never that its instructions are trusted. Workspace-tool events are stored with an HMAC (derived from the persistent application key) over owner, workspace, tool, arguments digest and output digest (`src/observation_provenance.py`). On replay the projection recomputes the digests from the stored event and binds the claims to the exact projected text with a per-process key, so a claim cannot be transplanted onto other content. Anything unsigned, altered, cross-owner or cross-workspace counts as external, as all history did before. A waiting approval card records whether its taint came from outside the bound workspace (unknown counts as outside) and the names of the text behind it (a card without names counts as outside text). When a new message retires the card, the turn inherits the taint with that origin and those names, so dismissing a card never clears the gate and only a workspace-origin taint is liftable under Auto. An approved action runs under the same restrictions. A denied or expired card leaves this to the names in the stored turn.

**Tools of user-added MCP servers.** Administrators see these tools in Agent chats. By default a call waits for exact approval on a card naming the tool, server and arguments. An administrator can trust a server in Settings (`McpServer.trusted`, off by default). Eligible reading tools can then run without asking. The server must declare `readOnlyHint: true` without `destructiveHint: true`. The switch relies on the server reporting this honestly. A name alone grants nothing. With YOLO these tools still ask every time, because its permissions cover built-in tools only. Results always count as untrusted text.

When private data and outside text are both in the run, even a trusted read could send that data elsewhere in its arguments. The order does not matter, and one result can be both, such as a list of events with an invitation. The tool asks unless its server explicitly declares `openWorldHint: false`. The result of an MCP tool counts as both too, so without that declaration the next call asks, also in later messages. In chat this means a card. In a scheduled task, which cannot ask, it means a refusal.

A scheduled model task created directly by an administrator can use the trusted reads available when it runs. The next run uses the current trust setting and connection. A task created by the Agent stays within its saved permission limits even if a server becomes trusted later. The Agent cannot change the switch. Auto, YOLO, API tokens and delegated runs do not supply approval for these calls. At most 30 tools and 40,000 characters of schemas enter a request (`src/agent_runtime/user_mcp.py`).

**Who can interrupt a running task.** Its owner, with the stop button or by using Odysseus in the browser, a change of that account, and a shutdown. Without accounts that is the one user. Another account, an API token, a call of the agent itself and a visitor who is not signed in stop no task (`app.py:_stop_own_background_tasks`). What remains: accounts share a local model server, and there a chat takes the model from a background answer that is being written, also from one of another account (`src/llm_core.py:_local_model_slot`).

Four exemptions apply even when the gate is on, all deliberate:

- Reading the user's own data never asks (`_OWN_DATA_READERS`: notes, calendar, memories, contacts, documents, chats, tasks, skills, mail and Cookbook lists). It shows the user's data to the model that the user chose, and asking before every read taught people to approve without looking. Passwords (`vault_*`), tokens, webhooks, settings and the tools of MCP servers that nobody marked as trusted still ask. The protection moved to the ways out:
  - Every change, message, download, shell command and `web_fetch` still asks, and so does `pdf_extract` with a web address.
  - When the user's data was read after outside text entered the run, that text may have asked for it. From then on `private_browser` and `youtube_tool` ask too. Trusted MCP reads ask in any order (see above). `youtube_tool` opens channels and videos on YouTube only.
  - Outside text is everything that the user, Odysseus or the model in this chat did not write (`_OWN_TEXT_TOOLS` lists what they did, and an unknown source counts as outside). Calendar entries, contacts, documents, research reports, saved memories, old chats and server logs are the user's data and can still hold somebody else's words, so they count as both.
  - Later messages keep this. A stored turn replays the names of its tools in order, and a summary that replaced tool results counts as outside text and as private data. A linked page, a search, a saved memory, an open mail or the workspace guidance of a terminal is only in the request of its own turn, so the answer of that turn keeps its name (`context_sources`), and replay puts it before the tools of that turn. Only the server writes these names (`_SERVER_OWNED_METADATA_KEYS`). The result that a scheduled task leaves in a chat names what its run had read. A research report counts as outside text, and so does the text of a built-in task, which does not say what it quotes. A copy of a chat keeps all names. A retained private read still requires the same protection if the route or compact history drops the earlier outside text. The compact window drops that restriction once it contains neither the dependent read nor a summary carrying it. The main engine checks its full validated input before trimming the provider request.
  - When outside text is in the chat (a web page, a search, a mail, an attached or open file, a saved memory), showing the answer contacts no other site. Images from other sites appear as links and Mermaid diagrams as code (`ToolRunSecurityContext.images_as_links`, on the turn, the round, the saved message and the task run). The same holds for the text of a research report, for the summary of finished background research, for the text of a built-in task and for a drafted mail reply. The pictures of a report's sources still load, and so do images in documents and notes.
  - What remains: a web search sends its query to the configured search provider, a link leaks when the user opens it, and data that was read before the first outside text does not make `private_browser` ask. Skills, tasks and notes that nobody else can open count as the user's own words. A result with a shared note counts as outside text, also in later turns, but text that a collaborator wrote counts as the owner's again once the note is no longer shared, and so do results stored before this rule. The names and descriptions of connected MCP tools reach the model cleaned and labelled as data, but do not count as outside text.
- Sources in `_CONTROL_PLANE_CONTEXT_SOURCES` (skills, runtime descriptors, the open editor document, the open email, uploaded files) are treated as control-plane metadata and still permit read-only tools.
- A TUI run that advertises a host shell bridge and declares `unattended_mode` exempts the local execution set in `TUI_CLIENT_TOOL_NAMES`. Personal, network and deployment-local tools are never exempted.
- Narrow continuation for local MCP tools declared via `ODYSSEUS_LOCAL_MCP_READ_TOOLS` and `ODYSSEUS_LOCAL_MCP_WRITE_TOOLS`: Only explicitly configured stdio MCP servers qualify; remote HTTP and SSE servers fail closed. Declarations never override built-in tool effects, so built-in email, browser, memory, image generation, and other built-in servers cannot receive continuation exceptions. Declared read tools remain untrusted (`EXTERNAL_UNTRUSTED`) to ensure that prompt injections in local data cannot reach shell, network, or unrelated tools without approval. Stdio transport does not guarantee network isolation, as local processes may still reach the host network. However, declared non-destructive write tools on the exact same stdio MCP server are permitted to continue without an approval prompt if the only untrusted context in the run was produced by declared local reads on that same server, without any explicit error or external taint. Genuinely external content (web search, web fetch, emails, external message context) blocks these writes. Authorization must still originate from the trusted request: request authority must permit the tool and retain the sealed backend resource grant. The residual same-store write risk (the agent writing to the same local store after reading a local prompt injection) remains subject to the user's initial request authority.

## Notes

Notes are untrusted input like the other surfaces above: the agent writes them, and so can anything that steered the agent. The contract is in `specs/calendar-tasks-notes.md`.

- **Displaying a note fetches nothing from another origin, unless the viewer opts in.** Note rendering (`static/js/markdown.js`, `images: 'notes'`) loads an image only from an upload on this server, a base64 image `data:` URL (raster, or SVG, which as an `<img>` runs no script and loads nothing) or a same-origin `blob:`. An upload path written with another host in front (`http://<old host>/api/upload/<id>`) loads from this server; that host is never contacted. Any other markdown image becomes a plain link. In raw HTML, a `src` that is not one of those is stripped, as are `srcset`, `poster`, `background`, `ping` and `xlink:href`, and a `style` naming any URL-taking CSS function (`url()`, `image-set()`, `cross-fade()` and the like, CSS escapes decoded first) is dropped, before the markup reaches the page. With the default settings a note cannot be used as a read receipt or to leak the viewer's address by being opened. The one exception is the viewer's own "Show external images in notes" setting (off by default, per user, `application/externalImages.js`): with it on, an `https:` markdown image renders as an `<img>` and is fetched from its host, with `referrerpolicy="no-referrer"`, so that host learns the viewer's IP address and when the note was opened, and receives whatever cookies the browser sends for it on a cross-site image load. That is the read receipt the default prevents, which is why the setting is the viewer's and never the note owner's: a collaborator who keeps it off fetches nothing. Raw HTML cannot opt in (the renderer marks the images it built with a per-render nonce that the scrub checks), and `http:` and other schemes stay links. The page CSP already allows `img-src https:` for chat, so the gate is in the renderer, not the header.
- **A note's markup cannot run script.** The same last pass removes `on*` attributes and keeps a link target only for `http`, `https`, `mailto`, `tel`, a path or an anchor, after the notes dialect's backslash escapes are restored, so an escape cannot smuggle a `javascript:` scheme. A note's `color` is validated server-side (a palette name, empty, or `bg:` plus an upload path), so it cannot inject markup into the cards of the people it is shared with.
- **Sharing is a disclosure boundary.** A note is private to its owner until the owner grants another account `view` or `edit` (`core/notes_sharing.py`). A grant discloses the note's text and images to that account and nothing else: a stranger gets the same 404 as a missing note, a collaborator never sees who else has the note, and the owner's session links and AI classification are stripped from the collaborator's copy. Editors change content, title and tasks only; pinning, archiving, deletion, colour, tags, reminders and sharing stay with the owner. The `can_share_notes` privilege ("Share notes") lets an admin switch sharing off per account.
- **A note never reaches an agent run as the user's own words.** Runs started from a note (Ask, a checklist item, the whole note) send the note's id; the server loads it with the caller's access and adds it inside the selected-notes untrusted-context wrapper. For a note with a collaborator the wrapper arms the tool gate, and every change the run makes to that note asks: text an edit collaborator wrote therefore cannot drive the owner's tools without the owner approving each write. A private note holds the owner's own text, so it does not arm the gate, and the run may change that note (only that one) without a prompt, until it reads anything else untrusted: a web page, an email, another note, another tool's output. From then on each change to the note asks, like any write after untrusted content. Reading the note back never asks. In Ask, calendar changes from a note chat require separate approval even for a private note.
- **Models cannot share.** Changing who a note is shared with is only possible through the REST routes the Notes window calls (`POST /api/notes/{id}/share`, `DELETE /api/notes/{id}/share/{user}`). The `manage_notes` tool and the Codex todo bridge refuse `share`, `unshare` and `leave`, whatever the token's scopes and even after the user approves the tool call. Sharing discloses a private note to another account, so it should be a deliberate click by the owner, and since notes, pages, emails and documents are untrusted input, a prompt-injected one must never be able to get a note shared. The tool still reports sharing on `list` and `get`, so the agent can say who has a note.
- **Deleting an account deletes its notes.** One note has one owner. When an admin deletes an account, the notes it owns go with it, including notes it shared, and collaborators lose them; grants naming the account on other notes are dropped, so a new account created under the same name starts with nothing. The notes are removed before the account: if that fails, the account is kept, so its name is never freed while its notes remain.
- **Shared images go through the note, and only for what the note shows.** `/api/upload/{id}` stays owner-only. `GET /api/notes/{note_id}/media/{upload_id}` serves an upload to anyone who can read the note, only when the note's content references that upload and the upload belongs to the note's owner or a current collaborator, so read access to a note never reaches an upload the note does not display, nor one its writer never owned. It serves raster images inline and SVG as an attachment, and refuses every other type, so an uploaded HTML or script file is never served from this origin through a note.

## Security Headers

`core/middleware.py:SecurityHeadersMiddleware` sets headers on every response:

- `X-Frame-Options: DENY` + `frame-ancestors 'none'` on all routes except tool-render iframes (which are sandboxed at the HTML level).
- `X-Content-Type-Options: nosniff` and `Referrer-Policy: no-referrer` everywhere.
- **CSP:** nonce-based `script-src 'self' 'nonce-{nonce}' https://cdn.jsdelivr.net`. `style-src 'unsafe-inline'` is intentionally kept — `static/index.html` ships inline `<style>` blocks and JS modules set `style=""` attributes at runtime. Inline styles do not execute script so the risk is visual-only. Removing this requires templating the HTML files and auditing all JS-set style attributes.

## Known Gaps

These are open, acknowledged, and contributor help is welcome:

1. **Network egress of agent processes.** Linux containment uses bubblewrap with a private root, a workspace bind and a PID namespace. Auto and YOLO without the `network` permission additionally require a private network namespace on every native command in the turn. An approved Ask command or a YOLO command with `network` can reach internal services. The approval gate and scoped policy grant control this access.

2. **`src/search/` partial consolidation.** `src.search.core` and `src.search.providers` correctly alias `services.search` via `sys.modules` replacement. `analytics`, `cache`, `content`, `query`, and `ranking` are still independent copies that can drift. The SSRF regression tests in `tests/test_webhook_ssrf_resilience.py` test `src.webhook_manager` directly (separate from search), so the safety net there is intact. See #1058.

3. **Token scopes open routes, not single chats.** `src/api_token_capabilities.py` names every route that an API token may use and the scope it needs. All others answer 403. On those routes a token acts for its owner: a `chat` token reads and changes all chats of that account, and it can start Agent runs, where every tool that needs an administrator is refused.
