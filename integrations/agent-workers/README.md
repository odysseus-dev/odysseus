# Agent Workers

**Using Odysseus with Docker Compose or a native installation? Start with the [portable Agent Workers guide](../../docs/agent-workers.md).** It covers the bundled manager, startup commands and Docker volumes. The instructions below describe the separate Linux CLI and its optional systemd services.

A worker gives an agent and its operator a shared Chromium browser, a web terminal and an application on a private Docker network. Each launch creates a separate Compose project. Start one from the command line or let an MCP client launch it.

## Choose your 64-bit Linux setup

Install **Python 3.11 or newer** (including `venv` and `pip`), **Docker Engine** and **Docker Compose v2**. Follow your Linux distribution's installation instructions. Use a local Docker Unix socket because workers mount files from this host. Check that your operator account can run `docker info` and `docker compose version`. Choose images that support your CPU architecture. The browser container has a 3 GB memory limit. Allow several GB of disk space for the first image pull and unpacking.

- **Standalone CLI and direct viewer** work without systemd, Tailscale or Odysseus. You can connect a local or remote MCP client.
- **Optional Odysseus portal** adds the Workers panel beside chat. It requires systemd, Tailscale and a local Odysseus installation. [Start with the service installation](#optional-odysseus-portal) if you plan to use it.

Keep the same installation directory and operator account throughout. Commands below use `./worker` from that directory. For a root-owned service installation, run those commands with `sudo`. Treat Docker access as host administration and protect `.workers/` and `backups/`.

## Standalone CLI and direct viewer

If you already have a trusted source checkout, change into its Agent Workers directory. For a release archive, extract a fresh copy first.

```sh
mkdir agent-workers
tar -xzf agent-workers-linux.tar.gz --strip-components=1 -C agent-workers
cd agent-workers
```

Setup defaults to `python3`. To choose another interpreter, use `PYTHON=python3.12 sh setup.sh` instead of the first command.

```sh
sh setup.sh
./worker smoke
./worker start guestbook
```

Setup creates a local virtual environment, installs Python dependencies, verifies or downloads the panel libraries, runs offline tests and checks the built-in Compose configurations. The optional smoke test starts a disposable Guestbook, submits a note through Chromium and verifies it in the worker shell before removing the test project. The final command starts a separate worker you can keep.

### Open the viewer

Run `./worker list` in a private terminal to see local viewer URLs and sign-in details. On the Docker host, open the printed loopback URL directly. For a remote server, replace `PORT` with the viewer port and `USER@SERVER` with your SSH destination. Keep the tunnel open while you work.

```sh
ssh -N -L 127.0.0.1:PORT:127.0.0.1:PORT USER@SERVER
```

Open `http://127.0.0.1:PORT/` on your computer and sign in with the viewer details. Use **Browser**, **Split view** or **Terminal**. Keep the viewer bound to loopback.

The browser and terminal both run in [AIO Sandbox](https://github.com/agent-infra/sandbox). The app runs in another container. Open `http://app.test:8000/` **inside the worker browser**, submit a note, then run `curl -fsS http://app.test:8000/notes.json` in the web terminal. The hostname exists only on that project's Docker network. The terminal opens a shell inside the worker.

Closing the browser or disconnecting SSH leaves the project running. Run `./worker storage` to find the full worker ID, then `./worker stop ID` to free resources while keeping saved files.

## Connect an MCP client

The chat client supplies the model and the agent. This package supplies the browser, shell and lifecycle tools. No model keys are required by the bridge.

**For a client on the same Linux host**, run `./worker client-config` and copy its command and argument list into an administrator-configured stdio MCP server. For [Odysseus](https://github.com/odysseus-dev/odysseus), use the MCP server settings in your administrator account. Its [tool approval rules](https://github.com/odysseus-dev/odysseus/blob/main/THREAT_MODEL.md) apply.

**For a client elsewhere**, use SSH with a verified server host key and noninteractive authentication. Replace `USER@SERVER` and `INSTALL_DIR` with your operator's SSH destination and a simple absolute path without spaces. Use an account that can run the bridge directly. Test from the environment where the MCP client runs.

```json
{
  "mcpServers": {
    "agent-workers": {
      "command": "ssh",
      "args": ["-T", "-o", "BatchMode=yes", "USER@SERVER", "cd INSTALL_DIR && ./worker mcp"]
    }
  }
}
```

Use a dedicated SSH key restricted to the bridge command for the agent. Use your normal SSH login for the viewer tunnel. Keep the Docker socket out of your chat and worker containers.

After caching the images, try this prompt.

> Start a fresh guestbook workspace. Discover its browser tools, open the returned app URL and add the note “A test note” through the form. Check /notes.json with curl in the worker shell. Give me the workspace ID and leave the browser open so I can inspect it.

| Tool | Purpose |
| --- | --- |
| `app_templates` | List installed templates. |
| `worker_list` | Find a workspace ID, app URL, pause and network status. |
| `worker_browser` | Open the app, navigate, inspect elements, click, fill forms, read text or take a screenshot. |
| `worker_start` | Launch a project and return its ID, local viewer address and internal app URL. |
| `worker_tools` | List the worker's tools. Pass a search string such as `navigate` to see matching input schemas. |
| `worker_call` | Send a tool name and arguments to that workspace, for example `browser_navigate` with the internal URL. |
| `worker_stop` | Stop processes and keep saved files for later. |
| `worker_resume` | Resume a stopped project. |

The direct viewer, the Workers sidebar and Browser's Worker apps mode all connect to the same worker. Use the matching workspace ID.

## Optional Odysseus portal

Use this setup for a private Workers panel on a **systemd** host running Odysseus. Finish Odysseus administrator setup first, keep authentication enabled and disable localhost bypass. The server must be a user-owned Tailscale node with MagicDNS and HTTPS. Check `sudo tailscale serve status` and make sure port 8444 is available.

Install a trusted copy in a fresh, root-owned directory outside home and temporary directories. Use a simple absolute path without spaces, such as `/opt/agent-workers` or `/srv/agent-workers`. Root must own the installation and its parent directories. Group and other users must have no write access. The following example uses `/opt/agent-workers`. For a different interpreter, substitute `sudo env PYTHON=python3.12 sh setup.sh` on the last line.

```sh
sudo mkdir -m 0755 /opt/agent-workers
sudo tar --no-same-owner --strip-components=1 -xzf agent-workers-linux.tar.gz -C /opt/agent-workers
cd /opt/agent-workers
sudo sh setup.sh
```

Choose **one** connection method from that directory. The relay gives the selected Odysseus process access to worker tools. Only connect a trusted instance.

**Dockerized Odysseus** must run on this Docker host with a writable `/app/data` mount. The portal defaults to `http://127.0.0.1:7011`. If needed, select the container with `sudo ./worker connect --container NAME` and adjust the port with `sudo ./worker serve --upstream-port 7011`, replacing the example port.

```sh
sudo ./worker connect
sudo ./worker serve
```

**Native Odysseus** uses the local service account. Replace `USER` with the account running Odysseus. The default upstream for `--native` is `http://127.0.0.1:7000`.

```sh
sudo ./worker connect --native USER
sudo ./worker serve --native --upstream-port 7000
```

The portal listens on a root-only Unix socket behind [Tailscale Serve](https://tailscale.com/docs/reference/tailscale-cli/serve). It checks the Tailscale owner and Odysseus administrator session. A separate systemd socket connects the MCP relay to the host bridge. The installer leaves the original Odysseus listener in place and keeps Docker's socket out of Odysseus and the workers. A portal restart requires a new login.

### Open Workers in Odysseus

On a device signed in to Tailscale as the server's owner, open the HTTPS address printed by `sudo tailscale serve status` for **port 8444**. Log in as your Odysseus administrator.

1. Choose **Workers** in the sidebar. The **Connect agent** button appears if the local MCP tools still need registration. It registers a stdio integration using your Odysseus administrator session. Existing Odysseus tool approval rules still apply.
2. Pick a worker or click **New**. The **Browser**, **Terminal** and **Split view** layouts share that worker. **Open app** navigates its browser to the local app. **Pause agent** blocks new tool actions for that worker. In-flight tasks and processes already running can continue.
3. In the built-in Browser, switch from **Web** to **Worker apps**. You can also enter `worker://WORKSPACE_ID` or an app root such as `http://app.test:8000/`. If multiple projects use the same port, choose the worker. Normal Web mode keeps its private-network restrictions.
4. Copy the worker ID and include it in your prompt. For example, ask the agent to use `worker_browser` in that workspace to open the app, add a guestbook note through the form and verify it with the shell. The underlying agent and human both operate AIO Chromium.

## Web application templates

Use `./worker start TEMPLATE` after preparing the runtime below, or choose **Workers → New** in the optional portal. The two web templates have separate frontend, API and PostgreSQL containers. Each new worker starts with its own source tree, generated database credentials and an empty database. Edit `/workspace/frontend/src.jsx` and `/workspace/backend/main.py` from the shared terminal or ask the agent to edit those files. Browser requests to `./api/` go to FastAPI. Keep browser URLs relative so the same app can run under its own public path.

| Template | Development and release workflow |
| --- | --- |
| **Modern Web** (`modern-web`) | Glide is a task list. Vite and FastAPI reload edits in the worker at `http://app.test:5173/`. **Deploy** builds the standalone React frontend. Backend changes are live immediately. |
| **Internal Tools** (`internal-tools`) | Relay is a team task board with queued report snapshots and CSV export. **Deploy** builds React offline, switches the Caddy site and restarts the API and job worker. Preview at `http://app.test:8080/`. |

Internal Tools caches task lists in Valkey for up to 60 seconds, invalidates them on edits and can read directly from PostgreSQL during a cache outage. PostgreSQL owns both the application data and the durable report queue. A separate worker claims jobs, retries failures and recovers abandoned jobs. Keep `GET /api/health` working. A failed build leaves the active release intact. If the new API fails its health check, the earlier code is reactivated. This cannot reverse database migrations. Back up first and use compatible schema changes.

The frontend and Python packages are preinstalled in host-built images. Editing a requirements file alone does not install a new dependency. Update trusted dependencies on the host and rebuild the runtime for future workers. Build containers have no network and can write only temporary files and their build output. No template exposes the Docker socket, a public database or a public cache.

Before starting a web worker, run the pull command for its template. Docker downloads packages and builds the runtime images during this step. From the CLI, `./worker deploy ID` performs the same release step as **Deploy** in the portal.

```sh
./worker pull modern-web
./worker pull internal-tools
```

Try this in a connected agent chat.

> Create an internal-tools worker for an equipment request tracker. Reuse the existing PostgreSQL connection and add request status, assignee and due dates. Add a queued report for overdue requests. Edit the source under /workspace. Tell me when to click Deploy. After I deploy, test creating a request and running a report in the shared browser.

## Create and extend templates

A worker combines `compose.yaml` (browser, terminal, proxy and network) with the stack in `apps/STACK.yaml` and storage settings. On first creation, the manager copies the parent stack's source into the worker's persistent `/workspace`. A custom starter replaces matching files and adds any new ones. Each worker gets a separate copy. Editing a worker leaves the template and other workers unchanged.

[Team Inbox](examples/team-inbox/) is a working example. It replaces the Modern Web frontend and keeps the existing FastAPI endpoints and PostgreSQL tables. To make a version of your own, copy the example into a writable folder and change its ID and title in `template.json`.

```sh
cp -R examples/team-inbox "$HOME/requests-v1"
```

Use a unique lowercase ID. Choose `modern-web` for live development or `internal-tools` for the cache, job queue and coordinated release. This example uses the Modern Web task API.

```json
{
  "id": "requests-v1",
  "title": "Equipment requests",
  "description": "Track requests from staff.",
  "extends": "modern-web"
}
```

Edit `frontend/src.jsx` and `frontend/style.css` in the copy. Optionally add `backend/main.py` or other files under `frontend/` and `backend/`. Keep the parent's API contract or update the callers too. Keep `/api/health`, the existing ports and the parent runtime dependencies. Never include secrets or data from a running worker. Validate the folder, install a snapshot and check the combined Compose configuration.

```sh
./worker check-template "$HOME/requests-v1"
./worker install-template "$HOME/requests-v1"
./worker check requests-v1
./worker templates
```

The new option appears in `./worker templates`, **Workers → New** and the agent's `app_templates` tool. Try asking “Create a worker with template `requests-v1`, open it in the shared browser and test submitting an equipment request.” Only the host operator can install templates. Installation reads files without running them. Review all code and images before launching a worker. If runtime images are missing, run `./worker pull requests-v1` first.

- The optional manifest field `"services": {"helper": {"image": "your-registry/helper:1"}}` can add up to eight internal containers. Each gets its own service name on the private lab network, UID 1000, a read-only root, a temporary /tmp and a 256 MiB memory limit. Use trusted, compatible images. These services get no host ports, persistent mounts, raw Compose options or additional web proxy settings.
- A starter can contain up to 16 MiB and 512 entries. Use ordinary files with portable names. Links, hidden files, `node_modules`, arbitrary Compose and install scripts at the root are rejected.
- Install a new ID such as `requests-v2` for revisions. Keep the installed `apps/custom/ID/` snapshot while workers use it. Back up your template source separately and reinstall the matching version before restoring a worker.

## Run another application

For a two-service example, run `./worker pull wordpress` before asking the agent to launch the `wordpress` template. Or use `./worker start wordpress` yourself. Open `http://app.test/` inside the worker. The installer connects to a private MariaDB container with generated credentials.

For a different runtime on the standalone Linux installation, a host administrator can author a trusted Compose file directly in `apps/`. This has full Docker privileges and is separate from the restricted `install-template` format. For example, save the following as `apps/nginx.yaml` and run `./worker start nginx --port 80`. An agent can launch it with `worker_start(template="nginx", app_port=80)`.

```yaml
services:
  app:
    image: nginx:alpine
    mem_limit: 128m
    pids_limit: 64
```

The base Compose file assigns the `app` service its `app.test` alias. Configure the app to listen on all container interfaces. Add any databases or side services to `networks: [lab]`. Relative paths resolve from the project root. Keep the template installed until all its workspaces have been deleted. Custom templates get the worker's `/workspace` mount automatically. Configure durable app-specific mounts and restart policies for extra services separately.

## Manage workers and storage

Each worker gets a stable name such as **Maple Fox** and a separate app label such as **Guestbook**. Choose **Rename** to change either label. Leave a field empty to restore its default. Worker names must be unique. App labels can repeat. Renaming leaves the app configuration, ID and storage path unchanged. Ask the agent to look up a worker by name with `worker_list`.

| Action | What happens |
| --- | --- |
| **Pause agent** | Keep the app, shell and browser running while blocking new agent actions. |
| **Stop worker** | End the project's processes and free their CPU and RAM. Containers and saved files stay on disk. Save open work first. |
| **Resume worker** | Start the same project again with its previous names, files, pause state and internet setting. Browser tabs, terminal sessions and running processes may be lost. |
| **Delete** | Permanently remove that project including its managed storage. |

The CLI equivalents are `./worker stop ID` and `./worker resume ID`. Stopped workers stay stopped across server restarts. Running containers with Docker's `unless-stopped` policy restart with the daemon. If an app does not come back, run `./worker resume ID` to bring up its services.

### Where to save files and how to back up

Save work to **`/workspace`** inside a new worker. Run `./worker storage` to see the worker and app names, IDs and paths without passwords. The managed root is `.workers/data/ID/`. It is private to the server. Each service can access only its own mounted subdirectory.

| Host subdirectory | Stored content |
| --- | --- |
| `workspace/` | Files saved in the worker's `/workspace`, including frontend and backend sources for both web templates. |
| `app/` | Guestbook's last 50 notes in `notes.json` or the WordPress tree from `/var/www/html`. |
| `database/` | MariaDB files for WordPress, or PostgreSQL 17 data and any queued reports for web templates. |
| `release/` | Compiled site and backend snapshots for Modern Web and Internal Tools. |

For a consistent backup, **stop** the worker first. Replace `ID` with its full ID. Run only the backup commands you need.

```sh
./worker stop ID
./worker backup ID             # All managed files, worker metadata and credentials
./worker backup ID workspace   # Only files saved in /workspace
./worker backup ID app         # Only Guestbook or WordPress app files
./worker backup ID database    # Only the database directory
./worker resume ID
```

The operator's private archives live under `backups/`. Each filename includes the name, ID, selection and UTC timestamp. Backups survive **Delete**. Keep an encrypted copy on another device. Full backups include credentials and omit internet grants and app access policies. Use the full option for a WordPress site. Raw database files need a compatible version of MariaDB or PostgreSQL. For portable SQL exports, use the database's own dump tool. Backups exclude Docker images, packages, browser profiles, files outside the managed directories and data stored by custom external services.

For recovery, inspect a trusted full archive with `tar -tzf ARCHIVE.tar.gz`. Restore only to a clean installation with the matching templates and images, with no existing worker of that ID. Extract under the installation's private `.workers/` directory, preserving ownership and permissions. Run `./worker resume ID` to create missing containers and reconnect storage. The preserved pause flag still applies. Verify files and app contents before discarding the original. For a partial archive, restore individual files to a stopped worker with matching ownership.

**Older workers** marked as legacy container storage do not have those mounts. Their Guestbook notes are in memory. Before stopping, run `curl -fsS http://app.test:8000/notes.json > ~/guestbook-notes.json` in that worker's terminal. Copy files off the worker before deleting it. On the host, locate the worker container with `docker ps -a --filter label=com.docker.compose.project=aw-ID --filter label=com.docker.compose.service=worker` and copy a chosen file with `docker cp CONTAINER:/absolute/path/to/file ./`. First-generation projects may need manual startup after a server reboot.

### Delete a worker

Select the worker and click **Delete**. Check both names, the template and full ID in the confirmation dialog. **Delete worker** permanently removes the project's containers, networks, Docker volumes, managed data folder, credentials and access settings. Other workers, backups, shared images, templates and unrelated host files stay in place.

The operator can delete paused workers. Closing the panel or choosing **Cancel** keeps the worker running. If Docker fails during removal, the record stays available for a retry. From the CLI, use `./worker delete WORKSPACE_ID` with the full ID. This command takes effect immediately.

### Approve web access

New workers start offline. Run `./worker approval-code` to read your private operator code. Keep it out of chat and the sandbox. Choose **Turn on** in the Workers panel and enter the code. Access stays on across stops and restarts until you turn it off or delete the worker. **Turn off** needs no code, even while stopped. The host also accepts `./worker internet ID on` and `./worker internet ID off`. An explicit 1–60 minute CLI grant is still available. Previous timed grants expire on schedule. Agent Workers exposes no MCP tools to switch internet access, rename, back up or delete workers. Odysseus's own search and browsing tools run separately.

The per-project proxy permits public HTTP on port 80 and CONNECT tunnels on 443 during approval. It checks resolved addresses, rejects private and tailnet IPs and closes ongoing connections on expiry or revocation. The browser and proxy-aware command-line programs can use it. Other protocols and direct external routes are unavailable. CONNECT traffic is opaque. Approve only when you trust the destination and the workload. Cached pages can remain visible offline. Older workspaces marked **Offline · legacy** require a new workspace for this feature.

## Optional app links and the shared gateway

After installing the private portal, run `sudo ./worker apps-serve` from the same installation directory to enable the app link service. Confirm Tailscale Serve port 8699 is available first. Guestbook, Modern Web, Internal Tools and their web extensions support app links.

Choose **Workers → App access** in the portal before enabling **App link**. Set access for each app individually. This controls standalone links. The trusted worker browser and terminal still reach the internal development app.

- **App password** requires a separate password of 15–128 characters. You can change it here any time. The gateway stores a salted password hash. For existing apps migrated with generated passwords, the server operator can run `sudo ./worker app-passwords` privately to see the initial values. Changing access removes the initial copy. Later passwords can only be reset.
- **App’s own login** skips the gateway password. Anyone who can reach the link can reach the app and API, including through Funnel when enabled. Confirm this only after checking that the app enforces sign-in and authorization on the server. None of the included web starters implements a user login.
- **Public** allows anyone to reach a linked app and its API without a gateway login. Confirm only if the content and actions are meant for everyone. This setting does not disable authentication implemented by the app itself.

Saving an access setting invalidates that app's existing sessions. The agent has no tool to change access or enable a link. Disable the link to withdraw it. Stopping a worker takes it offline without changing its bookmark. The first published app name determines the readable link. Subsequent renames keep that path. Publishing is separate from the worker's outbound internet switch.

| Address on the server's Tailscale hostname | Access |
| --- | --- |
| `:8444/` | Private Odysseus and worker management. Requires the tailnet owner and an Odysseus admin login for worker actions. |
| `:8699/` or `:8444/apps/` | Private catalog. Ports 8700–8899 are private app origins allocated automatically. |
| `/` and `/_workers/` on HTTPS port 443 | With `--workers`, sign in once as an Odysseus admin to open chat, worker management, browsers and terminals. |
| `/apps/` on port 443 | The same Odysseus admin session opens the catalog in this mode. |
| `/apps/APP-NAME/` on port 443 | Share this link directly. Only the app's access setting applies. |

### Sign in once through Funnel

The optional admin mode uses the existing Odysseus administrator account. Before enabling it, verify that Odysseus authentication is enabled, public sign-up is disabled and the administrator uses a strong, unique password. Anyone on the internet can reach the sign-in form. The gateway checks admin status on the server and limits login attempts. It keeps the upstream session cookie in memory. The private portal checks admin status again before handling worker changes over a root-only Unix socket. A worker browser or terminal closes on logout and periodically rechecks authorization.

Use `sudo ./worker public-gateway --workers` to select this mode. When upgrading an earlier installation, first restart `agent-workers-portal.service` to start the local action socket. The gateway restarts and its users sign in again. The private Tailscale routes remain available. To restore the separate owner sign-in and remove public worker management, use `sudo ./worker public-gateway` without the flag. Only that mode needs the owner password in `.workers/public-password`.

These commands leave Tailscale routing alone. Check `sudo tailscale serve status` first. Only if port 443 is free and public access is intended, direct Funnel to `unix:/run/agent-worker-public/public.sock` using `sudo tailscale funnel --bg --https=443 unix:/run/agent-worker-public/public.sock`. Never direct Funnel to the private admin socket, Docker network or a worker viewer. To close just this Funnel after confirming the target, use `sudo tailscale funnel --https=443 off`. Private links keep working.

### Share an individual app

Each app fills the browser window with its own interface. Open `/apps/` separately for the catalog. Share only the named address in the address bar. Keep the temporary sandboxed frame URL private. Refresh after an hour to renew the frame. App sessions last up to eight hours.

To end one app's session in this browser, append `_access/logout` to its link, for example `/apps/team-inbox/_access/logout`, and choose **End app session**. You can bookmark this page. Opening it alone keeps you signed in. Signing out of Odysseus through the single-login Funnel also revokes public app sessions presented by that browser.

The gateway holds backend cookies in memory per app session. Use relative asset and API URLs, backend session cookies or app-provided bearer tokens. The public frame does not support browser storage, external OAuth redirects or WebSockets. Optional LAN Basic authentication occupies the Authorization header. Test the actual app with a signed-out browser before sharing it. App access settings and initial passwords are excluded from worker backups. Reconfigure access after restore.

### Optional LAN access

The server still needs the private Tailscale portal and `apps-serve`. LAN clients can connect without Tailscale. With `ip` and `openssl` installed on the server, run `sudo ./worker lan-apps ADDRESS/PREFIX` using the server's assigned private IPv4 address and prefix. This enables a separate password-protected catalog on HTTPS port 8699 and listeners for linked apps on that IP. Verify the self-signed certificate against the printed SHA-256 fingerprint before entering the separate credentials from `.workers/lan-apps/credentials.conf`. Reconfiguring rotates the certificate and password. Use `sudo ./worker lan-apps off` to withdraw LAN listeners.

## Operating limits and troubleshooting

- This starter is for one trusted operator. Only the host bridge runs Compose. It accepts installed template names, never arbitrary Compose text from the model. Protect the project directory and `.workers/`, which holds the credentials needed to reconnect. Anyone with Docker privileges can control the host. See [Docker's security guidance](https://docs.docker.com/engine/security/).
- The app and worker share an [internal network](https://docs.docker.com/reference/compose-file/networks/#internal). Plan for offline use and build required dependencies into your images. Each workspace shares the host kernel. Use a dedicated VM for untrusted code or mutually untrusted users.
- Each direct viewer binds to IPv4 loopback. Keep it there. The optional Tailscale portal uses port 8444. The standalone stdio bridge has no TCP listener.
- For portal diagnostics, use `sudo systemctl status agent-workers-portal.service agent-workers-mcp.socket` and `sudo tailscale serve status`. The original Odysseus URL remains available independently of the portal. If a future Odysseus update changes the Browser markup, the **Workers** panel is also available at `/_workers/` on the private portal.
- To disable the private portal, verify that the HTTPS 8444 handler still targets `unix:/run/agent-workers/portal.sock`, then run `sudo tailscale serve --bg --https=8444 off` and `sudo systemctl disable --now agent-workers-portal.service`. To disconnect the MCP integration, remove Agent Workers in Odysseus and run `sudo ./worker connect --disconnect`. Workspaces continue running until you stop them.
- For a slow first launch, prefetch images with `./worker pull`. If the browser is still starting, refresh the viewer. For a failed project, replace ID in `docker ps -a --filter label=com.docker.compose.project=aw-ID` and inspect the affected container with `docker logs CONTAINER`. Logs may contain secrets.
- Chromium needs user namespaces. A [worker-specific seccomp profile](third-party/README.md) permits the relevant calls. If the host disables them, check its policy before deploying. There is no need for a privileged worker or a mounted Docker socket.
- Run `./worker test` for offline lifecycle and MCP protocol tests. Run `./worker smoke` for a disposable end-to-end test with Docker.
