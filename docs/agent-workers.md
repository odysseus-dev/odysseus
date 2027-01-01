# Agent Workers

**Workers** puts a shared Chromium browser and terminal beside your Odysseus chat. Each app runs in its own Compose project. An optional manager adds these controls at a second address.

Use a 64-bit Linux host with local Docker Engine 26+ (API 1.45+) and a current Compose plugin (v2.26+ recommended on the host). The same Compose files work across distributions. Docker supplies the runtime, including Python and the manager's Compose plugin for volume subpaths. The Compose setup runs independently of systemd and Tailscale. Check architecture support for the sandbox and all template images before deploying on ARM64.

Run `docker info --format '{{.OSType}}/{{.Architecture}}'` and `docker compose version` from the account that will run the stack. Use a local engine in Linux container mode. For a remote server, run the setup on that server. The default web address is local to that host. To use your own hostname with a reverse proxy, see [Share an app](#share-an-app).

**The manager controls the Docker host.** Only the manager mounts the Docker socket. Set `WORKERS_DOCKER_SOCKET` if its host path differs from `/var/run/docker.sock`. Keep `AUTH_ENABLED=true` and `LOCALHOST_BYPASS=false`. To evaluate Workers without changing production, use an isolated installation with separate data and ports.

## Add Workers to Docker Compose

For assisted setup with Python 3.10+, run `python3 scripts/agent_workers.py` from the repository root. It builds the manager and uses the normal Odysseus image. Add `--source` to build both from the checkout or `--manager-only` to keep existing services running. Add `--check` to validate the configuration without starting containers. On Windows use `py` in place of `python3`. Pass `-p PROJECT` for an existing project name and repeat `-f FILE` for additional overrides, such as `-f docker-compose.gpu-nvidia.yml` or `-f docker-compose.gpu-amd.yml`. The launcher also reads Compose's configured `COMPOSE_FILE`.

Run commands from the repository root. If Odysseus is already running from `docker compose up -d`, build and start just the manager in the same Compose project.

```sh
docker compose -f docker-compose.yml -f docker-compose.workers.yml up -d --build agent-workers
```

For a new installation, start both together. Add `--build` to build Odysseus from this checkout.

```sh
docker compose -f docker-compose.yml -f docker-compose.workers.yml up -d
```

On first boot, open [Odysseus on port 7011](http://localhost:7011) and finish creating your administrator account. Then sign in at **[http://localhost:7090](http://localhost:7090)** with that account. The original address remains available without the Workers panel.

If you open Workers first, follow its setup link and return to **Continue to Workers sign-in**. Remote HTTPS visitors see instructions without a link into the server's private network. Workers accepts an existing Odysseus administrator account. Creating additional users in Odysseus does not grant them access to Workers.

## Use an existing native installation

With Docker running, the shortcut is `python3 scripts/agent_workers.py --native` or `py scripts/agent_workers.py --native`. The launcher selects the Linux host-network overlay on Linux and the Docker Desktop overlay on Windows and macOS. It uses port 7860 for a Mac by default. The native installation stays in place. Use the manual commands below if your engine uses a different networking model.

Complete [native Odysseus setup](../website/setup.md) at its usual address. The manager and workers still run in Docker. Choose one overlay for your host.

**Linux with a local rootful Docker Engine.** The native overlay uses host networking for the manager alone to reach Odysseus at `http://127.0.0.1:7000`. Its web and MCP listeners bind to loopback. Set `WORKERS_NATIVE_PORT` to your native Odysseus port, or use `WORKERS_UPSTREAM` for a complete HTTP(S) origin. A separate Docker VM or rootless network can have its own loopback. Use the Compose installation or the Docker Desktop overlay below if the engine runs in a separate VM.

```sh
docker compose -f docker-compose.workers.yml -f docker-compose.workers-linux.yml up -d --build agent-workers
```

**Windows or macOS with Docker Desktop.** Use Linux containers. The default `http://host.docker.internal:7000` matches the Windows launcher. For the macOS launcher, set `WORKERS_UPSTREAM=http://host.docker.internal:7860` in your local `.env` before starting the manager.

```sh
docker compose -f docker-compose.workers.yml -f docker-compose.workers-native.yml up -d --build agent-workers
```

Open [http://localhost:7090](http://localhost:7090). Keep the agent connection on loopback port 8787 private. For nonstandard ports, adjust `WORKERS_UPSTREAM` for Odysseus and `WORKERS_MCP_PORT` for MCP before startup.

## Try a worker

1. Open **Workers → New**, choose **Guestbook** and select **Start worker**. The first launch can download several GB of images. Web templates also build missing runtime images.
2. Choose **Open app**. Switch between **Browser**, **Terminal** and **Split view**. Save files in `/workspace`. The built-in Browser also has a **Worker apps** view.
3. Select **Connect agent** to register the private MCP integration in Odysseus. Keep its connection URL private. Try asking the agent to open this worker by name, add a guestbook note and verify it in the shared browser.
4. **Pause agent** blocks new agent actions while existing processes continue. **Stop worker** frees resources and keeps saved files. **Resume worker** starts it again. **Delete** permanently removes its managed data.

Outbound web access starts off. Retrieve the approval code in a private operator terminal and enter it in **Workers → Internet access**. Keep it out of chat. Access stays on across stop and resume until you switch it off.

All `exec` and `cp` examples work with either setup. Keep the same Compose project name, including any `-p` option.

```sh
docker compose -f docker-compose.workers.yml exec agent-workers ./worker approval-code
```

## Choose or extend a template

Choose **New** to try another template. The worker selector switches between existing projects without changing their files.

| Template | Workflow |
| --- | --- |
| Guestbook or WordPress | Try a note form or set up a WordPress site inside the worker. |
| Modern Web | Edit React and FastAPI with live reload and PostgreSQL. **Deploy** builds the frontend for an app link. |
| Team Inbox | The preinstalled [example](../integrations/agent-workers/examples/team-inbox/) replaces the Modern Web frontend with a request queue. |
| Internal Tools | A team board with PostgreSQL, Valkey and background jobs. **Deploy** updates the site, API and job worker together. |

For your own starter, copy the Team Inbox folder to `requests-v1`, change its `template.json` ID to `requests-v1` and give it a new title. Edit the files under `frontend/` or `backend/`. Review the source and exclude secrets. Install a new ID for each revision.

```sh
docker compose -f docker-compose.workers.yml cp ./requests-v1 agent-workers:/tmp/requests-v1
docker compose -f docker-compose.workers.yml exec agent-workers ./worker check-template /tmp/requests-v1
docker compose -f docker-compose.workers.yml exec agent-workers ./worker install-template /tmp/requests-v1
docker compose -f docker-compose.workers.yml exec agent-workers ./worker templates
```

## Share an app

For a completely different runtime, an administrator can add a trusted `apps/ID.yaml` file in [the integration](../integrations/agent-workers/) and rebuild the manager. Use an `app` service listening on port 8000, or specify a port with `worker_start`. The base Compose file supplies the private network and the worker browser. Define service storage using named volumes. Bind paths in custom Compose files resolve on the Docker daemon's host. Treat raw Compose files as privileged host code. App links and the Deploy action require a supported template.

For Guestbook and web templates, set **App access** before enabling **App link**. Use **App password** for bundled starters. Choose **App’s own login** only if the app protects its pages and API. **Public** lets anyone who can reach the link use the app without a gateway password. Copy the named link from the admin catalog at `/apps/` and test it in a signed-out browser. Publishing is independent of outbound web access.

The manager binds to loopback by default. For remote access, set `WORKERS_ORIGIN` to the exact external HTTPS origin, for example `https://workers.example.test`, and recreate the manager. Proxy the entire origin to the loopback listener, preserving the original `Host` (including any nonstandard port), `Origin` and WebSocket upgrades. Keep MCP and the Docker socket off the proxy. For a local port conflict, change `WORKERS_PORT` and open the matching localhost address.

## Back up and upgrade

The `worker-state` named volume holds worker records, workspaces, databases, releases and backups. The `worker-templates` volume holds installed starters. Back up your original template sources separately. Keep both volumes and the Compose project name across upgrades. Avoid `down -v`.

For a cold backup, save work and replace `ID` with the full worker ID from `storage`. Replace `ARCHIVE_PATH` with the absolute path printed by `backup`, and `DESTINATION` with a private location outside the checkout.

```sh
docker compose -f docker-compose.workers.yml exec agent-workers ./worker storage
docker compose -f docker-compose.workers.yml exec agent-workers ./worker stop ID
docker compose -f docker-compose.workers.yml exec agent-workers ./worker backup ID
docker compose -f docker-compose.workers.yml cp agent-workers:ARCHIVE_PATH DESTINATION
```

Full archives contain credentials. Encrypt and verify the copy before upgrading. Reconfigure app access and internet grants after a restore. To upgrade the manager, update the checkout and repeat the manager-only `up -d --build agent-workers` command for your setup. Sign back in and resume stopped workers. Rebuilding the manager leaves existing worker containers and data in place.

## App sessions

Sign in once as an Odysseus administrator for chat, `/_workers/` and `/apps/`. Share a named app path only. Each app fills the window in an isolated frame. Open `/apps/` separately for the catalog. To sign out of just one app in this browser, append `_access/logout` to its link, for example `/apps/team-inbox/_access/logout`, and choose **End app session**.

Use relative asset paths and API routes. External sign-in redirects, browser storage and app WebSockets are unsupported inside the frame. Check the real login flow before publishing. The terminal and worker browser use their own authenticated WebSockets.

## Optional Tailscale access

Use a dedicated origin and keep the default loopback bind. Set `WORKERS_ORIGIN=https://YOUR-NODE.YOUR-TAILNET.ts.net` in `.env` using the actual HTTPS name of your node. Recreate the manager after changing it. Check `tailscale serve status` before changing routes. If port 443 is free, use `tailscale serve --bg --https=443 http://127.0.0.1:7090` for private tailnet access. For an intentionally public site, [Tailscale Funnel](https://tailscale.com/docs/features/tailscale-funnel) uses `tailscale funnel --bg --https=443 http://127.0.0.1:7090`. This exposes the Odysseus sign-in page and any published app links to the internet. Choose one route and preserve existing services. Never forward the MCP listener.

## Troubleshooting

- If sign-in fails, check the exact hostname and port, `WORKERS_ORIGIN` and `WORKERS_UPSTREAM`. Set up the first administrator at the original local Odysseus address. Health checks only confirm the manager is listening.
- If the manager cannot launch a container, check `docker compose -f docker-compose.workers.yml logs --tail 60 agent-workers` and confirm the Docker socket is available to the manager. Keep logs private. The MCP registration URL is an access credential. Its separate key persists in the state volume.
- To validate an installation, run `docker compose -f docker-compose.workers.yml exec agent-workers ./worker smoke`. This downloads missing images, starts a disposable guestbook, submits a browser form, reads the result in the shell and deletes the test project.
- Web stacks build missing runtime images from trusted source. For offline use, preload them with `docker compose -f docker-compose.workers.yml exec agent-workers ./worker pull internal-tools` while connected and set `WORKERS_AUTO_BUILD=0`. Set `WORKERS_SANDBOX_IMAGE` for a compatible AIO image. Verify platform support for every custom image.
- Stop or delete individual workers before retiring a manager. They are independent Compose projects and can keep running after the manager stops. Use the same project name and overlay on the next startup to reconnect.
