---
layout: default
---

# Odysseus Setup Guide

This page keeps the detailed install, deployment, troubleshooting, and configuration notes out of the front README.

## Quick Start

> **Branch note:** `dev` is the default branch and contains the latest development changes, but it may be unstable. For the more stable curated branch, use [`main`](https://github.com/odysseus-dev/odysseus/tree/main).

Defaults work out of the box: clone, run, then configure models/search/email
inside **Settings**. Only edit `.env` for deployment-level overrides like
`APP_BIND`, `APP_PORT`, `AUTH_ENABLED`, `DATABASE_URL`, or a pre-seeded admin password.

On first boot with the default loopback bind (`APP_BIND=127.0.0.1`, used by
Docker Compose, `start-macos.sh`, and `launch-windows.ps1`) and no
`ODYSSEUS_ADMIN_PASSWORD` set, no account is created at startup: open Odysseus
in your browser and create the administrator account on the first page (do this
before placing a reverse proxy or tunnel in front of it). If you set
`ODYSSEUS_ADMIN_PASSWORD` (and optional `ODYSSEUS_ADMIN_USER`, default `admin`),
that account is created automatically at startup. When `APP_BIND` is set to a
non-loopback address (such as `0.0.0.0`) or omitted in a direct Docker run
without `ODYSSEUS_ADMIN_PASSWORD`, non-interactive startup writes a one-time
password to `data/.initial_admin_password` (mode `0600`, never printed to logs;
read it with `docker compose exec --user 1000:1000 odysseus cat /app/data/.initial_admin_password`),
while running `python setup.py` in an interactive terminal prompts for a
username and password. See `docs/container-startup.md` for recovery details.

Contributing? See [CONTRIBUTING.md](https://github.com/odysseus-dev/odysseus/blob/dev/CONTRIBUTING.md) for setup, testing, and pull request guidelines.

### Docker (recommended)
```bash
git clone -b main https://github.com/odysseus-dev/odysseus.git
cd odysseus
cp .env.example .env       # optional, but recommended for explicit defaults
docker compose up -d --build
```
To include optional extras in the image (PDF viewer; AGPL PyMuPDF), build with `docker compose build --build-arg INSTALL_OPTIONAL=true` before `up`.

**Official Docker images.** The compose files reference the official multi-arch image `ghcr.io/odysseus-dev/odysseus`, which CI (the `ci / docker publish` workflow) publishes on every push to `main` and `dev`. When the image is reachable, Compose pulls it instead of building — so the same files work on hosts without a build toolchain (Portainer stacks, Coolify, etc.). `--build` forces a local build regardless.

Tag scheme:

| Tag | Meaning |
| --- | --- |
| `:latest`, `:X.Y.Z` | Latest curated build from `main`. **Mutable** — re-pushed on every push to `main`, even without a version bump. |
| `:X.Y.Z-<sha>` | Immutable build pin (e.g. `1.0.2-7c8070f`). One tag, one build, forever. **Use this in production.** |
| `:dev`, `:X.Y.Z-dev.<sha>` | Rolling `dev` branch builds; the `<sha>` form is also immutable. |

For production, pin the immutable tag by overriding the image in `.env` (or the stack's environment variables):

```bash
ODYSSEUS_IMAGE=ghcr.io/odysseus-dev/odysseus:1.0.2-7c8070f
```

Browse current tags at <https://github.com/odysseus-dev/odysseus/pkgs/container/odysseus>. The images are public, so no login is needed to pull them.

Open `http://localhost:7011` when the containers are healthy and create your
account in the browser. Docker Compose binds the web UI to `127.0.0.1` on host
port `7011` by default (container port `7000`). If `7011` is taken, set
`APP_PORT=7012` in `.env` and recreate the container. Set `APP_BIND=0.0.0.0`
only when you intentionally want LAN/reverse-proxy access.

> **On Apple Silicon (M-series) Macs:** Docker can't reach the Metal GPU, so
> Cookbook serves local models on CPU only. For GPU-accelerated model serving,
> run natively instead — see [Apple Silicon](#apple-silicon) below.

### Kubernetes (Helm)
A Helm chart in [`charts/odysseus`](../charts/odysseus) deploys Odysseus and its
bundled services (ChromaDB, SearXNG, ntfy) into a single namespace. It defaults
to the GHCR image published by CI (`ghcr.io/odysseus-dev/odysseus:latest`) and
declares cert-manager as a Helm dependency and vendors its CRDs in the parent
chart's `crds/` directory, so a single install works on a fresh cluster. Build
the dependency first when installing from a git checkout:

```bash
helm repo add jetstack https://charts.jetstack.io
helm dependency build charts/odysseus
helm install ody charts/odysseus \
  --namespace odysseus --create-namespace \
  --set odysseus.secrets.ODYSSEUS_ADMIN_PASSWORD=<password>
```

For production, pin an immutable image tag (`odysseus.image.tag` / `odysseus.image.digest`)
or build and push your own image and override the repository/tag:

```bash
docker build -t <registry>/odysseus:<tag> .
docker push <registry>/odysseus:<tag>
# ...then add to the install:
#   --set odysseus.image.repository=<registry>/odysseus --set odysseus.image.tag=<tag>
```

If you omit `ODYSSEUS_ADMIN_PASSWORD`, first boot writes a one-time password to
`/app/data/.initial_admin_password` (the app is published on `0.0.0.0`). Read it
with `kubectl -n odysseus exec deploy/ody-odysseus -- cat /app/data/.initial_admin_password`.

Reach the app with `kubectl -n odysseus port-forward svc/ody-odysseus 7000:7000`
(then open `http://localhost:7000`). The chart replaces Kubernetes `Ingress`
with Traefik `IngressRoute` and cert-manager `Certificate` resources. Enable
HTTPS with a chart-managed Let's Encrypt issuer, for example:

```bash
helm upgrade --install ody charts/odysseus \
  --namespace odysseus --create-namespace \
  --set odysseus.secrets.ODYSSEUS_ADMIN_PASSWORD=<password> \
  --set ingressRoute.enabled=true \
  --set 'ingressRoute.hosts[0]=odysseus.example.com' \
  --set letsencrypt.createClusterIssuer=true \
  --set letsencrypt.email=you@example.com
```

On a fresh cluster, Helm installs the vendored cert-manager CRDs from
`charts/odysseus/crds/` first, then cert-manager's startup check waits for its
webhook before the chart's `Certificate`/`ClusterIssuer` hooks are applied, so
no separate cert-manager install is needed. The chart's HTTP-01 solver also
sets `waitInsteadOfSelfCheck: 30s` by default so issuance works behind NAT
loopback or split-horizon DNS, where cert-manager pods cannot reach the public
hostname that Let's Encrypt resolves; this requires cert-manager >= v1.21 (the
bundled dependency is v1.22.0), and
`--set letsencrypt.waitInsteadOfSelfCheck=` restores the self-check. Helm does
not upgrade or delete `crds/` resources on later `helm upgrade`/`helm
uninstall`. The chart's post-delete cleanup hook removes hook-created
`Certificate`/`ClusterIssuer` resources, cert-manager's `startupapicheck` hook
resources, and generated ACME/webhook Secrets on `helm uninstall`, along with
the chart's normal Deployments, Pods, Jobs, PVCs, and StorageClass. The TLS
Secret is retained so reinstalls reuse the existing certificate instead of
requesting a new one from Let's Encrypt. The
chart also creates a StorageClass with `reclaimPolicy: Retain` for its PVCs by
default, so the retained PVs and their data remain on disk after uninstall;
delete those PVs manually when the data is no longer needed. For storage that
survives uninstall/reinstall, enable the static NFS PV option
(`nfs.enabled=true`, `nfs.server`, `nfs.path`); each component PVC binds to its
own NFS PV and the data stays on the NFS export. See
[`charts/odysseus/README.md#storageclass-and-reclaim-policy`](../charts/odysseus/README.md#storageclass-and-reclaim-policy).
Apply updated CRD
manifests manually if the chart's cert-manager version changes. Set
`cert-manager.enabled=false` if the
cluster already has cert-manager, and set `certificate.issuerRef.name` to use an
existing issuer instead of letting the chart create a `ClusterIssuer`. `.env`
variables map to chart values — non-secret ones under `odysseus.config`,
secrets under `odysseus.secrets`. GPU passthrough is off by default; on a node
with the NVIDIA device plugin and an `nvidia` RuntimeClass, set
`odysseus.gpu.enabled=true` (see
[`charts/odysseus/README.md#gpu-access`](../charts/odysseus/README.md#gpu-access)).
See [`charts/odysseus/README.md`](../charts/odysseus/README.md) for routing/TLS
options, persistence, and scaling notes.

### Native Linux / macOS
```bash
git clone -b main https://github.com/odysseus-dev/odysseus.git
cd odysseus
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
python setup.py
python -m uvicorn app:app --host 127.0.0.1 --port 7000
```
Requirements: Python 3.11.5+. Cookbook also needs `tmux` for background model
downloads and serves. The app itself is lightweight; local model serving is the
heavy part and depends on the model, runtime, GPU, and VRAM, so small hosts can
connect to API or remote model servers instead. Use `--host 0.0.0.0` only when you intentionally want LAN/reverse-proxy access.

**Ubuntu 22.04 and Debian 12:** the system Python is too old (3.10 and 3.11.2;
check yours with `python3 --version`), so `pip install -r requirements.txt`
stops with `No matching distribution found` for Pillow or soupsieve. Create
the venv from a newer interpreter instead, for example with
[uv](https://docs.astral.sh/uv/):

```bash
uv venv venv --python 3.12
source venv/bin/activate
uv pip install -r requirements.txt
```

Ask for 3.12 or newer, not `3.11`: uv can satisfy `--python 3.11` with the
system 3.11.2. A pyenv-built 3.11.5+ works too.

### Apple Silicon
Docker on macOS cannot use the Metal GPU. For GPU-accelerated Cookbook on an
M-series Mac, run Odysseus natively:

```bash
git clone -b main https://github.com/odysseus-dev/odysseus.git
cd odysseus
./start-macos.sh
```

It launches at `http://127.0.0.1:7860`. To expose it to your phone over a trusted LAN/VPN such as Tailscale, bind all interfaces:

```bash
ODYSSEUS_HOST=0.0.0.0 ./start-macos.sh
# then open http://<tailscale-ip>:7860
```

The script also reads `.env` at startup, so `APP_BIND=0.0.0.0` and `APP_PORT`
set there are picked up automatically without a command-line override each run.

Keep `AUTH_ENABLED=true` (the default) before binding outside loopback. Do not
expose this port directly to the public internet. To build a clickable app wrapper:

```bash
./build-macos-app.sh
```

<details>
<summary>Cookbook, GPU, Ollama, and troubleshooting notes</summary>

**Docker bundled services.** Compose starts Odysseus, ChromaDB, SearXNG, and
ntfy. Odysseus and the bundled service ports bind to `127.0.0.1` by default, so
they are reachable from the host but not exposed to your LAN/public internet
unless you opt in.

**Cookbook storage in Docker.** Back up your data before upgrading an existing
Compose stack. Odysseus then moves the old SSH keys and tools to
`APP_COOKBOOK_DIR` (default `./cookbook-data`) at the first start and keeps using
the models where they are. See `docs/container-startup.md`.
Downloads live in `./cookbook-data/huggingface`
(`~/.cache/huggingface` in the container). Cookbook-installed Python CLIs and
serve engines live in `./cookbook-data/local` (`~/.local` in the container), so they
survive container recreation.

**Model download folder.** Cookbook saves Hugging Face models in
`~/.cache/huggingface/hub` (on Windows, in your user folder on `C:`). To use another
folder or drive, click **Change** under the download box, or open **Cookbook ->
Settings -> Servers**. Under **Model Directory**, click **+ Add**, enter a full path
such as `D:\models`, then click the new folder so it is checked. New downloads go to
its `hub` subfolder; models you already have stay where they are and are still listed.
Each server has its own setting. Ollama keeps its own folder (set `OLLAMA_MODELS`). In Docker, the
path is inside the container, so mount the folder first, or move `./cookbook-data`
and point `APP_COOKBOOK_DIR` in `.env` at its new place.

**Remote servers.** In **Cookbook -> Settings -> Servers**, generate the
Odysseus SSH key and add the public key to the remote server's
`~/.ssh/authorized_keys`. From the host you can also run:

```bash
ssh-copy-id -i cookbook-data/ssh/id_ed25519.pub user@server
```

**Who can reach a model server.** A model that Cookbook starts on this computer
only accepts connections from this computer (`--host 127.0.0.1`). To use it from
other devices as well, change the address in the start command to
`--host 0.0.0.0`. These servers have no login of their own, so do that only on a
network you trust. A model started on a remote server listens on that server's
network, because Odysseus has to reach it from here.

**Serve commands.** Cookbook uses POSIX-style quoting even for Windows targets.
Use forward slashes or single-quote Windows paths (including UNC paths) to
preserve backslashes. Direct operator launches support target-side HOME,
MODEL_FILE and the existing bounded GGUF discovery templates. Agent tools and
scheduled launches require explicit literal model paths and activation paths;
resolve them first and approve the concrete command. Exact tool approvals do
not authorize path values discovered later in a target shell.

**Letting Odysseus work on your own files in Docker.** In Docker, Odysseus sees
only its own folders. To share one of yours, open Settings > Agent > Access to this computer, choose
**Share a folder of this computer** and run the command it shows. To do it by
hand, add this to `.env` with your folder's full path, then run
`docker compose up -d` again:

```bash
COMPOSE_FILE=docker-compose.yml:docker/host-workspace.yml
ODYSSEUS_HOST_WORKSPACE_DIR=/Users/you/Projects
```

On Windows, put `;` instead of `:` between the two files. New chats then start in
that folder, and the agent can read, change and delete everything in it. If
`COMPOSE_FILE` is already set, add `docker/host-workspace.yml` to the end of it.
Commands still run inside the container: for an agent that uses your computer's
own programs, install Odysseus without Docker instead.

**Host Docker access (explicit opt-in).** Default Docker Compose intentionally
does not mount `/var/run/docker.sock`. You can still connect Odysseus to
existing Ollama, vLLM, and other OpenAI-compatible endpoints without Docker
socket access.

Cookbook/local Docker-daemon management requires the opt-in overlay below. Raw
Docker socket access is high-trust because it can effectively grant broad
control over the host Docker daemon. Remote server Docker workflows over SSH
remain preferred.

Place these values in `.env`, or export them in the shell before running
`docker compose`:

```bash
COMPOSE_FILE=docker-compose.yml:docker/host-docker.yml
DOCKER_GID=<host docker group gid>
```

Combine host Docker access with a GPU overlay when both are intentionally
required:

```bash
COMPOSE_FILE=docker-compose.yml:docker/gpu.nvidia.yml:docker/host-docker.yml
# or
COMPOSE_FILE=docker-compose.yml:docker/gpu.amd.yml:docker/host-docker.yml
```

**Docker GPU overlays.** CPU-only users can skip this section. Cookbook can
only detect GPUs that Docker exposes to the container — if the host runtime or
device passthrough is not configured, Cookbook sees the iGPU, another card, or
CPU instead of your intended GPU.

For NVIDIA, `scripts/check-docker-gpu.sh` diagnoses GPU passthrough and can
optionally install the host runtime or update `.env`.

```bash
# Read-only diagnostic (default — installs nothing, never edits .env):
scripts/check-docker-gpu.sh

# Print OS-specific install commands without running them:
scripts/check-docker-gpu.sh --print-install-commands

# Install NVIDIA Container Toolkit on Ubuntu/Debian (requires sudo):
scripts/check-docker-gpu.sh --install-nvidia-toolkit

# Write COMPOSE_FILE to .env (only when GPU passthrough is confirmed working):
scripts/check-docker-gpu.sh --enable-nvidia-overlay

# Full assisted setup — install toolkit, then enable overlay if passthrough works:
scripts/check-docker-gpu.sh --install-nvidia-toolkit --enable-nvidia-overlay
```
#### Arch Linux NVIDIA Docker notes

On Arch Linux, verify the host NVIDIA driver and Docker GPU passthrough before enabling the Odysseus NVIDIA overlay.

Install the required packages:

```bash
sudo pacman -Syu
sudo pacman -S docker docker-compose nvidia-container-toolkit nvidia-utils
sudo systemctl enable --now docker
```

Configure Docker to use the NVIDIA container runtime:

```bash
sudo nvidia-ctk runtime configure --runtime=docker
sudo systemctl restart docker
```

Verify the host GPU:

```bash
nvidia-smi
```

Verify Docker GPU passthrough:

```bash
docker run --rm --gpus all nvidia/cuda:12.9.0-base-ubuntu22.04 nvidia-smi
```

Then enable the Odysseus NVIDIA compose overlay:

```env
COMPOSE_FILE=docker-compose.yml:docker/gpu.nvidia.yml
```

Rebuild and verify the GPU inside the Odysseus container:

```bash
docker compose up -d --build
docker compose exec odysseus nvidia-smi -L
```

For first-time local model testing on 8 GB laptop GPUs, start with GGUF/Q4 models on llama.cpp before trying GPTQ/AWQ models on vLLM or SGLang. This keeps the first run simpler while confirming GPU passthrough works.

**WSL2 + snap Docker.** If the NVIDIA check fails with this error, Docker may be
installed via snap:

```text
failed to fulfil mount request: open /usr/lib/wsl/lib/libdxcore.so: no such file or directory
```

Check with `snap list docker` or:

<!-- {% raw %} -->
```bash
docker info --format '{{.DockerRootDir}}'
```
<!-- {% endraw %} -->

A Docker root under `/var/snap/docker/` means snap confinement can prevent
Docker from seeing WSL2's `/usr/lib/wsl/lib` GPU libraries even when the files
exist on the host. Reinstalling or reconfiguring `nvidia-container-toolkit` will
not fix that. Remove snap Docker, install the official apt-based Docker Engine
([Docker docs](https://docs.docker.com/engine/install/ubuntu/)), then configure
the NVIDIA runtime again:

```bash
sudo snap remove docker
sudo nvidia-ctk runtime configure --runtime=docker
sudo systemctl restart docker
```

Then re-run `scripts/check-docker-gpu.sh`.

Safety notes:
- The app never installs host GPU runtime automatically.
- The app never edits `.env` automatically.
- `.env` is only modified when `--enable-nvidia-overlay` is explicitly passed,
  and only after GPU passthrough succeeds. `--yes` skips prompts but does not
  bypass the passthrough gate.
- `.env.bak.*` backups created by `--enable-nvidia-overlay` are ignored by
  Git and the Docker build context.

To enable manually without the script, add this to `.env`:

```bash
COMPOSE_FILE=docker-compose.yml:docker/gpu.nvidia.yml
```

**AMD / ROCm.** AMD setup is read-only diagnostic plus manual `.env` edit. Run:

```bash
scripts/check-docker-amd-gpu.sh
```

Then add the reported values to `.env`, replacing `RENDER_GID` with your host's
numeric render group id:

```bash
COMPOSE_FILE=docker-compose.yml:docker/gpu.amd.yml
RENDER_GID=989
```

For NVIDIA/AMD GPU support, also read the comments in the selected overlay file: docker/gpu.nvidia.yml or docker/gpu.amd.yml.

**Stack-management UIs (Portainer, Coolify, Dockhand, etc.).** These tools
often accept only a single Compose file and do not reliably honor `COMPOSE_FILE`
or multiple `-f` overlays. CLI users should keep using the `COMPOSE_FILE`
overlay workflow above. For stack UIs, point the stack at one of the standalone
files instead, which bundle the base stack plus the GPU settings:

- `docker-compose.gpu-nvidia.yml` — still requires the NVIDIA Container Toolkit
  on the host.
- `docker-compose.gpu-amd.yml` — still requires host ROCm/kfd/DRI setup, the
  `video`/`render` group membership, and `RENDER_GID` when needed.

The base `docker-compose.yml` plus the `docker/gpu.*.yml` overlays remain the
source of truth; the standalone files mirror them for single-file deployments.

Verify after enabling either overlay:

```bash
docker compose exec odysseus nvidia-smi -L   # NVIDIA
docker compose exec odysseus sh -lc 'test -e /dev/kfd && test -d /dev/dri && ls -l /dev/kfd /dev/dri/renderD*'  # AMD
```

> **GPU passthrough ≠ llama.cpp CUDA.** `nvidia-smi` passing inside the
> container confirms Docker GPU access, but llama.cpp also needs `cudart` and
> the CUDA Toolkit at runtime. If Cookbook logs show `Unable to find cudart
> library`, `Could NOT find CUDAToolkit`, `CUDA Toolkit not found`, or
> tensors/layers assigned to CPU, that is a Cookbook/llama.cpp build issue —
> not a Docker passthrough failure. **Install** next to `llama_cpp` in
> **Cookbook → Dependencies** does not fix it, because it installs a CPU-only
> build by default. If no `llama-server` is installed yet, **Launch** first tries
> to download a prebuilt one that matches your GPU.
>
> The same split applies to AMD/ROCm: seeing `/dev/kfd` and `/dev/dri` inside
> the container confirms device passthrough, not ROCm userspace or a
> ROCm-enabled vLLM/llama.cpp build. `rocm-smi` and `rocminfo` are not expected
> inside the slim Odysseus image.

**Ollama with Docker.** If Ollama runs on the host, add this endpoint in
Settings:

```text
http://host.docker.internal:11434/v1
```

Ollama must listen outside its own loopback interface:

```bash
OLLAMA_HOST=0.0.0.0:11434 ollama serve
```

This connects Odysseus in Docker to an Ollama server that is already running on
your host machine; it does not start Ollama inside the container.
`host.docker.internal` is Docker's hostname for the host machine from inside the
container. Cookbook **Serve** is a separate workflow for serving downloaded
models through Odysseus/llama.cpp, so Windows users with an existing Ollama
install usually only need to add the endpoint in Settings.

**Tool calls not firing with a local model.** Agent mode sends the tools as
function schemas. If the server refuses them (a model without the `tools`
capability in `ollama show <model>`, vLLM without a tool parser, llama.cpp
without `--jinja`), Odysseus describes the tools in the prompt instead and
reads the calls from the reply. Some models accept function schemas but answer
with broken calls. For those, open **Settings > Add Models** and switch the
**Tools** button of the endpoint to **Off**: the tools are then always
described in the prompt.

**Useful checks.**

```bash
docker compose ps
docker compose logs --tail=120 odysseus
docker compose logs odysseus | grep -E 'ChromaDB|MemoryVectorStore|DEGRADED'
```

**macOS details.** `start-macos.sh` installs Homebrew deps, creates the venv,
runs setup, and starts uvicorn on port `7860` because AirPlay often holds
`7000`. Cookbook serves local models on Metal with MLX (`mlx-lm` / `mlx-vlm`),
llama.cpp, or Ollama, including the two MLX versions of Ajax (`Ajax-9B-MLX-4bit`
and `Ajax-9B-MLX-8bit`). vLLM and SGLang are CUDA/ROCm-only and do not run on
macOS.

</details>

### Native Windows

**One-command launcher** (creates the venv, installs deps, runs setup, starts the
server; safe to re-run):

```powershell
git clone -b main https://github.com/odysseus-dev/odysseus.git
cd odysseus
powershell -ExecutionPolicy Bypass -File .\launch-windows.ps1
```

Or do it by hand:

```powershell
git clone -b main https://github.com/odysseus-dev/odysseus.git
cd odysseus
py -3.11 -m venv venv
venv\Scripts\Activate.ps1
pip install -r requirements.txt
python setup.py
python -m uvicorn app:app --host 127.0.0.1 --port 7000
```

If `python` points at an older interpreter, use `py -3.12` (or another installed
3.11.5+ version) for the venv step.

**Exposing on a LAN/Tailscale (Windows):** the launcher binds to `127.0.0.1` and
does **not** read `APP_BIND` / `ODYSSEUS_HOST` from `.env`, so editing `.env`
alone leaves the native Windows server on loopback. Pass the launcher's
`-BindHost` flag instead:

```powershell
powershell -ExecutionPolicy Bypass -File .\launch-windows.ps1 -BindHost 0.0.0.0
```

The manual `uvicorn` command takes the same address as `--host 0.0.0.0`. Bind
outside loopback only for a trusted LAN/VPN such as Tailscale: keep
`AUTH_ENABLED=true` and do not expose the port directly to the public internet.

**Requirements:** Python 3.11.5+. The core app (chat, agent, memory, documents,
email, calendar, deep research) runs fully native. For full **Cookbook** background
model downloads, also install
[Git for Windows](https://git-scm.com/download/win) (provides `bash.exe`).
It also provides the agent's Bash tool.

**No sandbox on native Windows and macOS:** in a signed-in administrator's chat, the
agent's Bash and Python run as your own user and can reach all your files, including
Odysseus's own data and logins. To turn them off, use **Settings > Agent Tools > Agent >
Run commands without a sandbox**. In the Docker install they run in a sandbox
instead, except on Linux systems whose kernel offers none, such as Unraid: there the same switch decides.

The launcher also starts a local ChromaDB for memory and document search and opens
your browser; set `ODYSSEUS_NO_OPEN=1` to skip the browser.
Local GPU *serving* of vLLM/SGLang needs Linux/WSL2. On native Windows, Cookbook
can download and serve local GGUF models (including Ajax) directly with
llama.cpp (Cookbook installs `llama-server` automatically on first launch). It
needs Git for Windows both to download and to launch models. You can also use
[Ollama](https://ollama.com/download) and point Odysseus at
`http://localhost:11434/v1` in Settings.

Open `http://localhost:7000`, create your account, and configure everything else inside **Settings**.

#### Windows desktop app installer

The repo also includes a PyInstaller portable build and an Inno Setup installer.
On Windows, run:

```powershell
powershell -ExecutionPolicy Bypass -File .\build-windows-installer.ps1
```

This creates `dist\Odysseus\Odysseus.exe` and
`dist\installer\Odysseus-Setup-<version>.exe`. The installer is per-user (no
admin prompt), adds Start Menu and optional desktop/startup shortcuts, and can
be uninstalled from Windows Settings. It launches Odysseus in a Chromium/Edge
app window when available, so it behaves like a desktop app while the local
server runs in the tray.

Requires Python 3.11.5+ and
[Inno Setup 6](https://jrsoftware.org/isinfo.php). If Inno Setup is missing, the
script can install it through winget:

```powershell
powershell -ExecutionPolicy Bypass -File .\build-windows-installer.ps1 -InstallInno
```

Use `-SkipBuild` to recompile only the installer from an existing
`dist\Odysseus` bundle. The portable folder can still be built alone with
`build-windows-portable.ps1`.

## Run Ajax

Ajax is Odysseus's local 9B agent model. Cookbook handles downloading, starting
the serving engine, and starting the tool router for you.

### 1. Pick the right install

- **NVIDIA GPU with Docker (Linux or WSL2):** Enable Docker GPU passthrough
  first so Cookbook can see your card:
  ```bash
  scripts/check-docker-gpu.sh
  scripts/check-docker-gpu.sh --enable-nvidia-overlay
  ```
  On Ubuntu/Debian without the NVIDIA Container Toolkit, add
  `--install-nvidia-toolkit`. Then start or recreate the stack with
  `docker compose up -d` and open `http://localhost:7011`.
- **Apple Silicon Mac:** Use the [native macOS install](#apple-silicon)
  (`./start-macos.sh`, at `http://localhost:7860`). Docker on macOS cannot use
  the Metal GPU.
- **Windows:** Use [Native Windows](#native-windows) (`launch-windows.ps1`, at
  `http://localhost:7000`, with [Git for Windows](https://git-scm.com/download/win)
  installed, which Cookbook needs to download and launch models) to run GGUF
  versions of Ajax with llama.cpp. If you have a 24 GB+ NVIDIA GPU and want vLLM (`GPTQ 4-bit` or
  `Full size`), use Docker inside WSL2 with the NVIDIA step above instead.

### 2. Download and launch Ajax in Cookbook

1. Create your admin account in the browser, then click **Open Cookbook** on the
   welcome screen (or open **Cookbook** from the left sidebar).
2. On the **Ajax** card at the top of Cookbook (`Ajax is out, built for Odysseus. Try it out!`),
   pick a version from the dropdown (Cookbook scans your hardware and marks the
   best fit first) and click **Download**.
3. When the download finishes, click **Launch** on the finished download row. This
   opens Ajax in the **Launch** tab but does not start it yet. Click **Launch**
   there to start it. Cookbook installs the serving engine automatically if it is
   not installed yet.
4. Wait for Ajax to finish loading. Cookbook registers the endpoint, selects
   Ajax in the chat model picker automatically, and minimizes Cookbook. If the
   switch next to the message box is on **Chat**, change it to **Agent**, then
   send your first message.

On NVIDIA GPUs and Apple Silicon, **Router** defaults to **On** in the Launch
panel, so clicking **Launch** starts [Ajax Router](https://huggingface.co/pewdsiepie/Ajax-Router)
automatically alongside Ajax (its first start downloads a 1.7 GB helper model
and registers it for you). Without an NVIDIA GPU or Apple Silicon, Router
defaults to **Off** because it would be too slow, and Odysseus selects tools
itself.

### 3. Versions and hardware

Download sizes match Cookbook's dropdown and include the required 0.35 GB
adapter (and the 0.9 GB vision file for GGUF).

| Version | Size | Hardware | Engine |
|---|---|---|---|
| [GGUF 4-bit](https://huggingface.co/pewdsiepie/Ajax-9B-GGUF) (`Q4_K_M`) | 7 GB (5.8 GB model) | Macs and most GPUs | llama.cpp |
| [GGUF 8-bit](https://huggingface.co/pewdsiepie/Ajax-9B-GGUF) (`Q8_0`) | 11 GB (9.8 GB model) | Macs and most GPUs | llama.cpp |
| [GPTQ 4-bit](https://huggingface.co/pewdsiepie/Ajax-9B-GPTQ-Int4) | 12 GB (11.9 GB model) | NVIDIA, 24 GB card (Linux / WSL2) | vLLM |
| [Full size](https://huggingface.co/pewdsiepie/Ajax-9B) | 20 GB (19.3 GB model) | NVIDIA, 48 GB card (Linux / WSL2) | vLLM |
| [MLX 4-bit](https://huggingface.co/pewdsiepie/Ajax-9B-MLX-4bit) | 8 GB (7.5 GB model) | Apple Silicon, 16 GB RAM only with other apps closed (native macOS) | MLX |
| [MLX 8-bit](https://huggingface.co/pewdsiepie/Ajax-9B-MLX-8bit) | 11 GB (10.4 GB model) | Apple Silicon, 32 GB+ RAM (native macOS) | MLX |

## Troubleshooting & Advanced Setup

### Upgrading native installs to remove `chromadb-client` and `orjson`
Odysseus now talks directly to ChromaDB's `/api/v2` HTTP API using its built-in `httpx` client (`src/chroma_http.py`) and no longer depends on the third-party `chromadb-client` or `chromadb` Python packages (which pulled in vulnerable `orjson`). Do **not** run `pip install chromadb` or `pip install chromadb-client` in the Odysseus virtual environment.

- **Docker deployments:** Rebuild or pull the updated image (`docker compose up -d --build`). Existing `chromadb-data` volumes stay intact and require no data migration; the pinned `chromadb/chroma:1.5.9` sidecar is a standalone Rust binary with no Python or `orjson`.
- **macOS (`./start-macos.sh`) and Windows (`launch-windows.ps1`):** Re-running the launcher automatically detects stale `chromadb`/`chromadb-client`/`orjson` in the app-managed `venv`, cleanly recreates `venv` while retaining `.env`, `data/`, and `logs/`, and verifies the new environment with `scripts/check_no_orjson.py --installed`. Both launchers provision the verified standalone Rust `chroma` CLI (`cli-1.4.4`) into `data/bin` against your existing `data/chroma` store.
- **Manual Python virtual environments:** `pip install -r requirements.txt` does not remove previously installed packages from an existing venv. Recreate your virtual environment (retaining `.env`, `data/`, and `logs/`) and verify removal:
```bash
rm -rf venv
python3 -m venv venv
./venv/bin/pip install --require-hashes --only-binary=:all: --no-deps -r requirements-bootstrap.txt
./venv/bin/pip install -r requirements.txt
./venv/bin/python scripts/check_no_orjson.py --installed
```
- **Rollback note:** ChromaDB storage format and collections are unchanged, so rolling back Odysseus to a prior revision works against the same ChromaDB volume without data migration. However, **rolling back to a revision that installs `chromadb-client` or `chromadb` reintroduces vulnerable `orjson`**, so rollback should be treated as emergency-only.

### HTTPS + LAN/Tailscale exposure
To expose Odysseus on a local network or Tailscale with HTTPS:
1. Change the bind address to `0.0.0.0` in `.env` (`APP_BIND=0.0.0.0` or `ODYSSEUS_HOST=0.0.0.0`).
2. Generate a locally-trusted cert for your LAN/Tailscale IPs using [mkcert](https://github.com/FiloSottile/mkcert):
   ```bash
   mkcert -install
   mkcert -cert-file cert.pem -key-file key.pem 192.168.1.100 tailscale-ip
   ```
3. Run `uvicorn` with the generated certs:
   ```bash
   python -m uvicorn app:app --host 0.0.0.0 --port 7000 --ssl-certfile=cert.pem --ssl-keyfile=key.pem
   ```
4. Install the `mkcert` CA on any other device you want to access Odysseus from (e.g., for iOS, email the `rootCA.pem` to yourself, install the profile, and trust it in Certificate Trust Settings).

### Common self-host traps (30-second fixes)
A grab-bag of small gotchas that otherwise turn into long debugging sessions.

- **`AUTH_ENABLED=false` is ignored / you're still forced to log in (Windows).** If you edited `.env` in Notepad it may have saved a UTF-8 **BOM**, turning the first key into `﻿AUTH_ENABLED` so it is never matched. Odysseus loads `.env` with `encoding="utf-8-sig"` to tolerate a leading BOM, but the safe fix is to re-save `.env` as **UTF-8 without BOM** (VS Code: *Save with Encoding → UTF-8*).
- **macOS: the app isn't at `http://localhost:7000`.** macOS AirPlay Receiver usually holds port `7000`, so the macOS start script serves on **`7860`** instead — open `http://localhost:7860`. To use `7000`, free it (System Settings → General → AirDrop & Handoff → turn off *AirPlay Receiver*) and set `APP_PORT=7000`.
- **Copy buttons do nothing over a plain-HTTP Tailscale/LAN URL.** Browsers only expose the clipboard API (`navigator.clipboard`) on **secure origins** — HTTPS, or `localhost`. Over `http://100.x.y.z:7860` it is blocked. Serve over HTTPS (see *HTTPS + LAN/Tailscale exposure* above); `localhost` is exempt, so copy still works on the host itself.
- **Self-hosted ntfy reminders don't reach your phone.** Two things: (1) the bundled ntfy binds to loopback by default — to reach it from your phone set `NTFY_BIND` to your host/Tailscale IP and `NTFY_BASE_URL` to the same server URL in `.env`, then recreate the ntfy container (see the `NTFY_*` block in `.env.example`); (2) in the ntfy **Android** app, subscribe to the topic with **Instant delivery** enabled — non-`ntfy.sh` servers don't get instant push otherwise.
- **Local mail (Dovecot) login fails: "Plaintext authentication disallowed on non-encrypted connections."** Your IMAP/SMTP server is refusing cleartext auth over an unencrypted link. Prefer enabling TLS on the mail server; on a trusted LAN only, you can allow cleartext (Dovecot: `disable_plaintext_auth = no`).
- **Calendar/contacts (Radicale) won't sync.** Point Odysseus at the **full collection URL** with its trailing slash — e.g. `http://host:5232/<user>/<collection-id>/` — not just the server root. Radicale shows this address for each calendar/address book in its web UI.

### Optional Dependencies
`requirements-optional.txt` contains packages that unlock extra features. It is not installed by default.

| Package | Feature unlocked |
|---------|-----------------|
| `kokoro`, `soundfile` | Local Kokoro-82M text-to-speech on a CUDA GPU. The pinned Kokoro release supports Odysseus installs on Python 3.11-3.12; these packages are intentionally skipped on Python 3.13+ (including the Python 3.14 container image). |
| `PyMuPDF` | PDF page rendering in the side viewer panel and form-filling. (Note: AGPL-3.0) |

Install the optional set only when you need these features:

```bash
pip install -r requirements-optional.txt
```

The default Docker image currently uses Python 3.14, while Kokoro 0.9.4 declares Python `>=3.10,<3.13`. Odysseus itself continues to support Python 3.11.5+, but this pinned optional local-TTS feature requires a native Python 3.11 or 3.12 environment. Kokoro declares `torch`, but the local provider only activates when that torch build has CUDA and a GPU is visible; install the CUDA build appropriate for your host. Browser and configured endpoint TTS remain available on Python 3.13+ and in the container image.

### Faster, reproducible installs with uv (optional)
[uv](https://docs.astral.sh/uv/) works as a drop-in replacement for the
venv + pip steps in the native install guides, no project changes are needed but this change results in faster installs along with a lockfile for reproducible environments. After [installing `uv`](https://docs.astral.sh/uv/getting-started/installation/), use:

```bash
uv venv venv --python 3.13
uv pip install -r requirements.txt
# then continue as usual: python setup.py, uvicorn, ...
```

`requirements.txt` is intentionally unpinned, so two installs at different times can produce different package versions. If you want a reproducible environment (e.g. across your own machines, or to roll back after a bad upgrade), snapshot and restore exact versions with:

```bash
uv pip compile requirements.txt -o requirements.lock   # snapshot current resolution
uv pip sync requirements.lock                          # reproduce it exactly later
```

`requirements.lock` is gitignored and platform-specific (compile it on the OS you deploy to). Regenerate it deliberately when you want to take upgrades. The plain `uv pip install -r requirements.txt` keeps following the unpinned requirements like pip does.

### Outlook / Office 365 email
Odysseus email accounts currently use IMAP/SMTP username-password auth. Outlook
and Microsoft 365 generally require OAuth instead, so normal Microsoft mailbox
passwords will fail. See [the Outlook email guide](email-outlook.md) for the
current limitation and the planned integration direction.

## Security Notes
Odysseus is a self-hosted workspace with powerful local tools: shell access, file uploads, model downloads, web research, email/calendar integrations, and API tokens. Treat it like an admin console.

- Keep `AUTH_ENABLED=true` for any network-accessible deployment.
- Keep `LOCALHOST_BYPASS=false` outside local development.
- Leave `SECURE_COOKIES` unset unless you need to override it: session cookies are marked `Secure` whenever the request arrives over HTTPS. Use `SECURE_COOKIES=true` to force it on for a proxy whose scheme Odysseus cannot see, or `SECURE_COOKIES=false` to force it off while you still serve plain HTTP alongside HTTPS.
- Do not expose it directly to the public internet without HTTPS and a trusted reverse proxy or private access layer.
- Keep `.env`, `data/`, `logs/`, databases, uploads, generated media, backups, auth/session files, API keys, and model/provider tokens out of Git and private shares. They are ignored by default.
- Review `data/auth.json` after first boot: disable open signup unless you intentionally want it, make only your own account admin, and keep demo/test accounts non-admin.
- Non-admin users do not get shell/Python/file read/write by default, and admin-only routes/tools such as MCP management, API tokens, webhooks, model/cookbook serving, backup/vault, and app settings are admin-gated. Other features are controlled by per-user privileges, so review each user's privileges before exposing a deployment. "Share notes" is on for every account by default and lets a user share their notes with other accounts on the instance; switch it off under Settings → Users for accounts that should not. Removing a user deletes the notes that account owns, including the ones it shared, so collaborators lose them too. Images in those notes are left on disk until an admin runs the upload cleanup (`POST /api/upload/cleanup`), which removes unreferenced uploads older than 30 days.
- Rotate any API keys or tokens that were ever pasted into a shared chat, demo, screenshot, or log.
- If you enable API tokens or webhooks, create a separate token for each integration. Give API tokens only the scopes they need and delete unused tokens.
- To work on Odysseus with Odysseus, choose a separate clone as the workspace. Tools can read the files of the running installation and cannot change them.
- Prefer binding manual development runs to `127.0.0.1`; bind to `0.0.0.0` only when you intentionally want LAN/reverse-proxy access.
- Keep ChromaDB, SearXNG, ntfy, Ollama, vLLM, llama.cpp, databases, and raw model/provider APIs internal-only. Expose only the authenticated Odysseus web/API entrypoint through your trusted proxy or private access layer.
- Before publishing a fork, run `git status --short` and confirm no private files from `.env`, `data/`, `logs/`, uploads, backups, or local databases are staged.

> **Upgrading an existing install:** `SECURE_COOKIES` used to default to
> `false`, so an install set up before scheme derivation may still carry
> `SECURE_COOKIES=false` in its own `.env`. That explicit value stays
> authoritative, so HTTPS logins keep getting a non-`Secure` session cookie.
> Pulling this change updates the tracked Compose files, but nothing rewrites
> your `.env` — drop the line from it unless you deliberately serve plain HTTP
> alongside HTTPS and want the escape hatch.

### Private or proxied deployments
Odysseus serves plain HTTP on its app port. Docker Compose binds Odysseus and the bundled services to `127.0.0.1` by default, so a typical production/private setup is:

1. Keep Odysseus on localhost, for example `127.0.0.1:7011` (Docker Compose default) or `127.0.0.1:7000` (native Linux and Windows).
2. Terminate HTTPS at a trusted reverse proxy or private access gateway.
3. Put the authenticated Odysseus web/API entrypoint behind that layer.
4. Keep raw service and model ports internal-only.

Cloudflare Access, Tailscale, Caddy, nginx, and Traefik can all fit this pattern; none are required by Odysseus. If your access layer reaches Odysseus on the same host, proxy to `http://127.0.0.1:7011` for Docker Compose, or `http://127.0.0.1:7000` for a native Linux or Windows install, and keep `AUTH_ENABLED=true` and `LOCALHOST_BYPASS=false`. Any proxy that forwards `X-Forwarded-Proto: https` gets `Secure` session cookies without configuration, so `SECURE_COOKIES` only needs setting when you want to override that — force it on for a proxy that forwards no scheme at all, or off while you still serve plain HTTP.
On Kubernetes (Helm), the chart keeps every Service `ClusterIP` (internal-only) by default; expose the app through Traefik `IngressRoute` (`ingressRoute.enabled=true`, with a cert-manager `Certificate` and optional Let's Encrypt `ClusterIssuer`) or `kubectl port-forward`, not the raw service/model ports. The same hardening applies — set `odysseus.config.SECURE_COOKIES=true` when terminating HTTPS at Traefik and keep `AUTH_ENABLED=true`, `LOCALHOST_BYPASS=false`.
`ALLOWED_ORIGINS` lists exact permitted origins for cross-origin browser/API clients; ordinary same-origin reverse-proxy access usually does not need a special CORS entry.

#### Faster over the network: HTTP/2

The frontend is raw ES modules with no bundler, so a page load is a few hundred
small same-origin requests. Over HTTP/1.1 browsers typically allow only a small
number of concurrent connections per host (commonly around six), so many of
those requests are serialized across multiple round trips. On localhost that
costs almost nothing. Over a LAN, VPN, or remote link it can become a major
part of load time, especially as latency increases.

HTTP/2 multiplexes them onto one connection and the serialisation disappears.
Odysseus needs no changes for this — uvicorn keeps speaking HTTP/1.1 on
loopback and the proxy speaks HTTP/2 to the browser. Mainstream browsers
negotiate HTTP/2 for normal web pages over TLS; they do not use the cleartext
h2c mode here, so browser-facing HTTP/2 requires a certificate. The
`--ssl-certfile` route in *HTTPS + LAN/Tailscale exposure* above gives you
HTTPS but not HTTP/2 — uvicorn does not speak it.

**1. Install Caddy.** See the [install docs](https://caddyserver.com/docs/install)
for your platform; on macOS, `brew install caddy`.

**2. Write a `Caddyfile`.** Pick the block that matches how you reach the
machine. The examples use `7011`, the Docker Compose default. Replace it if
Odysseus listens elsewhere: native Linux and Windows installs use `7000`, and the
macOS start script uses `7860`.

Public domain, Caddy obtains and renews the certificate itself:

```
odysseus.example.com {
	reverse_proxy 127.0.0.1:7011
}
```

Tailscale, no public DNS needed — `tailscale cert` issues a browser-trusted
certificate for a tailnet name and writes `<domain>.crt` and `<domain>.key`:

```bash
tailscale cert myhost.tailnet-name.ts.net
```

```
myhost.tailnet-name.ts.net {
	tls /path/to/myhost.tailnet-name.ts.net.crt /path/to/myhost.tailnet-name.ts.net.key
	reverse_proxy 127.0.0.1:7011
}
```

LAN with your own certificate — same shape, your own files:

```
odysseus.lan {
	tls /path/to/cert.pem /path/to/key.pem
	reverse_proxy 127.0.0.1:7011
}
```

Give `tls` absolute paths: a service starts in a working directory you did not
choose. If port 443 is already taken, append a port to the site address
(`odysseus.example.com:8443`) and use it in the URL. That alone does not free
port 80 — Caddy still binds it for the HTTP-to-HTTPS redirect, and fails to
start with `listen tcp :80: bind: address already in use` if something else
holds it. Turn the redirect off with a global block at the top of the file:

```
{
	auto_https disable_redirects
}
```

**3. Run it in the foreground first:**

```bash
caddy run --config ./Caddyfile
```

Once that works, run it as a service:

```bash
brew services start caddy          # macOS — reads $(brew --prefix)/etc/Caddyfile, not ./Caddyfile
sudo systemctl enable --now caddy  # Linux, if your package installed the unit
```

Odysseus's own service is unchanged; the proxy runs alongside it. Under Docker,
run the proxy as another container, or on the host pointing at the published
port.

**4. Point Odysseus at the new origin** in `.env`, then restart it.

A proxy that exposes the HTTPS request scheme to Odysseus needs no `SECURE_COOKIES` setting. Only force it on when the proxy cannot expose that scheme:

```bash
# only if the proxy cannot expose the external HTTPS scheme to Odysseus:
SECURE_COOKIES=true
# only if you use remote MCP servers with OAuth:
OAUTH_REDIRECT_BASE_URL=https://odysseus.example.com
```

If the proxy runs in another container or on another machine, name its address,
so that the sign-in and upload limits count each visitor and not the proxy:

```bash
TRUSTED_PROXIES=172.18.0.5   # IPs or CIDRs, separated by commas
```

The proxy must set or extend `X-Forwarded-For` itself. Caddy and Traefik do; in
nginx use `proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;`. Never
pass on the header as the visitor sent it.

Gmail OAuth needs nothing here when the proxy runs on the same host: the
redirect URI is built from the incoming request, and uvicorn rewrites the
scheme from `X-Forwarded-Proto` for proxies it trusts — by default only
`127.0.0.1`. A proxy in a separate container or on another machine is not
trusted, so pin the URI there:

```bash
GOOGLE_OAUTH_REDIRECT_URI=https://odysseus.example.com/api/email/oauth/google/callback
```

(uvicorn's own `FORWARDED_ALLOW_IPS` widens that trust, but it has to be in the
environment uvicorn starts with — `.env` is read by the app afterwards, too
late for it to take effect.)

**5. Confirm HTTP/2 is really on:**

```bash
curl -s -o /dev/null -w '%{http_version}\n' https://odysseus.example.com/
# 2
```

The status code is not the thing to check here — a logged-out request redirects
to the login page, so `curl -I` shows `HTTP/2 302`, and the `HTTP/2` prefix is
the part that matters. The browser reports the same in the Network panel's
Protocol column (`h2`); in Chrome and Firefox that column is hidden until you
enable it by right-clicking the column headers.

Three things bite when moving an existing install behind TLS:

- Leave `SECURE_COOKIES` unset when Odysseus can see the external HTTPS scheme;
  the cookie then follows the request automatically. If your proxy cannot expose
  that scheme, set `SECURE_COOKIES=true` **at the same time** you stop serving
  plain HTTP, not before. An explicit `true` applies to every login, so while an
  HTTP entrypoint is still reachable the browser will reject the `Secure` cookie
  there and login will appear to loop.
- `OAUTH_REDIRECT_BASE_URL` defaults to `http://localhost:7000`. Unlike the
  Gmail redirect URI it cannot be derived from a request — it is registered
  with each MCP authorization server up front — so set it to the external
  origin if you use remote MCP servers over OAuth.
- Odysseus sends `Strict-Transport-Security` once it sees `X-Forwarded-Proto:
  https`. HSTS applies to the whole hostname and ignores the port, so any other
  plain-HTTP service on that same hostname becomes unreachable in browsers that
  have visited Odysseus. Give Odysseus its own hostname, or strip the header at
  the proxy (`header_down -Strict-Transport-Security` in Caddy).

Server-sent events are not buffered by this configuration, so chat streaming
arrives token by token; add `flush_interval -1` inside the `reverse_proxy`
block if you want that pinned explicitly. nginx needs `proxy_buffering off;`
for the same reason.

Changing the external origin also affects state scoped to it. Service workers
and their caches are origin-scoped, so moving to a different origin starts with
a cold load. Cookies follow their own domain/path/security rules rather than
being port-scoped: changing the hostname normally requires a new login, while
changing only the scheme or port does not by itself guarantee that existing
cookies disappear.

Common internal-only ports from the default docs/compose setup:

| Port | Service |
|---|---|
| `7000` | Odysseus raw app port |
| `8080` | SearXNG |
| `8091` | ntfy |
| `8100` | ChromaDB host port for manual/compose access |
| `11434` | Ollama |
| `8000-8020` | Common local model/provider APIs |

## Configuration
Most setup is done inside the app with `/setup` or **Settings**. Use `.env`
for deployment-level defaults and secrets you want present before first boot.
On Kubernetes these same variables are set through the Helm chart instead of
`.env` — non-secret ones under `odysseus.config`, secrets under
`odysseus.secrets`. The chart auto-injects `SEARXNG_INSTANCE` and `CHROMADB_HOST`/`CHROMADB_PORT`
from its in-cluster service names, so leave those unset there.
Key settings:

| Variable | Default | Description |
|---|---|---|
| `LLM_HOST` | `localhost` | Your LLM server (e.g. `llm-host.local:8000`) |
| `LLM_HOSTS` | -- | Comma-separated list for model discovery |
| `OPENAI_API_KEY` | -- | Optional OpenAI key. Prefer adding providers in the app unless pre-seeding. |
| `SEARXNG_INSTANCE` | `http://localhost:8080` | SearXNG URL. Docker overrides this to `http://searxng:8080`. |
| `SEARXNG_SECRET` | generated on first Docker boot | Optional SearXNG cookie/CSRF secret. Leave blank unless you need to pin it. |
| `APP_BIND` | `127.0.0.1` | Docker Compose host bind address for the web UI. Use `0.0.0.0` only for intentional LAN/reverse-proxy access. |
| `APP_PORT` | `7011` | Docker Compose host port for the web UI (native uvicorn defaults to `7000`). |
| `APP_DATA_DIR` | `./data` | Docker Compose host directory for application data volumes. |
| `APP_COOKBOOK_DIR` | `./cookbook-data` | Host parent for the SSH, model cache and tool directories. Keep outside all writable mounts. |
| `APP_LOGS_DIR` | `./logs` | Docker Compose host directory for application logs. |
| `AUTH_ENABLED` | `true` | Enable/disable login |
| `LOCALHOST_BYPASS` | `false` | Development-only auth bypass for loopback requests. Keep false for shared/network deployments. |
| `ALLOWED_ORIGINS` | `http://localhost,http://127.0.0.1` | Comma-separated exact permitted origins for cross-origin browser/API clients. |
| `SECURE_COOKIES` | derived from the request scheme | Marks session cookies `Secure` on HTTPS requests. Set true to force it on, false to force it off. |
| `TRUSTED_PROXIES` | empty | Reverse proxies (IPs or CIDRs) whose `X-Forwarded-For` header names the visitor for the sign-in and upload limits. |
| `DATABASE_URL` | `sqlite:///./data/app.db` | Database connection string |
| `BACKGROUND_TASK_FOREGROUND_GATE` | `true` | Set to `false` to let background work proceed during foreground activity. |
| `BACKGROUND_TASK_QUIET_MS` | `1500` | Milliseconds to wait after an interactive request before starting background work. |
| `BACKGROUND_TASK_MAX_WAIT_SECONDS` | `0` | Maximum time to wait for a quiet window in seconds. Zero means no timeout. |
| `BACKGROUND_TASK_BROWSER_ACTIVE_SECONDS` | `45` | Seconds a browser heartbeat counts as recent activity. |
| `CHROMADB_HOST` | `localhost` | ChromaDB host for vector memory. Docker overrides this to `chromadb`. |
| `CHROMADB_PORT` | `8100` | ChromaDB port for manual host runs. Docker overrides this to `8000`. |
| `EMBEDDING_URL` | -- | OpenAI-compatible embeddings endpoint |
| `ODYSSEUS_CHAT_UPLOAD_MAX_BYTES` | `104857600` | Chat/agent attachment cap in bytes (100 MB). Raise for larger local PDFs or text documents. |
| `ODYSSEUS_GALLERY_UPLOAD_MAX_BYTES` | `104857600` | Gallery image upload cap in bytes (100 MB). |
| `ODYSSEUS_GALLERY_TRANSFORM_UPLOAD_MAX_BYTES` | `26214400` | Gallery transform input cap in bytes (25 MB). |
| `ODYSSEUS_MEMORY_IMPORT_MAX_BYTES` | `10485760` | Memory import file cap in bytes (10 MB). |
| `ODYSSEUS_PERSONAL_UPLOAD_MAX_BYTES` | `26214400` | Writing-style sample document cap in bytes (25 MB). |
| `ODYSSEUS_EMAIL_COMPOSE_UPLOAD_MAX_BYTES` | `26214400` | Email compose attachment cap in bytes (25 MB). |
| `ODYSSEUS_ICS_MAX_BYTES` | `10485760` | Calendar `.ics` import cap in bytes (10 MB). |

All upload-limit vars are validated (must be a positive integer) and optional; an invalid value fails fast at startup.

The table above is the short list. The source tree reads a lot more `ODYSSEUS_*`
variables than this - browser automation, model routing, workspace mounts, media
limits, a few security switches - and the complete list, generated from the code
with the default each one falls back to, is in the
[configuration reference](configuration-reference.md).

### When the agent asks first

This is how a chat in Agent mode behaves by default ("Ask"). You can pick Auto or
YOLO for a chat, which ask less.

A change that you ask for in plain words is made directly. The agent shows a card
and waits for your approval when it wants to do something that your message did
not announce, and when it wants to change, send, download or run something after
it has read text from outside, such as a web page or an email.

Looking something up in your own notes, calendar, contacts, documents, chats and
mail does not ask, also not in scheduled tasks. Passwords and access tokens do.
The agent can also stop model servers and downloads that Odysseus started, after
you approve it on a card.

An answer in Agent mode appears while it is being written. When it is complete,
Odysseus checks what it says against what really happened, for example a note
that the agent says it created, and replaces the text if the two do not match.

### Upgrading with scheduled Cookbook servers

**Before upgrading**, open Cookbook → Active. Record the model, host, session and
end time for each scheduled server. Verify each server on its host, stop it
and confirm it has exited before updating. Pause recurring launches during the upgrade.

**Already upgraded?** Earlier deadlines no longer stop servers. Cookbook → Active
lists unresolved older deadlines. Compare the model, session and host against
the running process before stopping it manually. Check remote hosts too, even
if the browser has lost its task list. Removing a card does not stop a server.
Start a new scheduled run for any remaining window and resume paused schedules.
Odysseus can only automate stops for launches it recorded itself.

### Built-in MCP servers (optional setup)

Odysseus auto-registers a few built-in MCP servers at startup. The npx-based ones (currently the browser server, `@playwright/mcp`) only start when their npm package is already in the local npx cache. If a package isn't cached, that server is skipped with a startup log message explaining what to do, so a fresh install does not block on a multi-minute npm download or hang if Playwright system deps are missing.

To enable the browser MCP (page navigation, screenshots, vision), run once:

```bash
npx -y @playwright/mcp@latest --version
```

That installs `@playwright/mcp` plus Playwright (~300MB total). Restart Odysseus and the server will register at startup.

### Your own MCP servers

Administrators add MCP servers in Settings, Integrations. In Agent mode the model can propose a call to their tools, and each call waits for your approval on a card that names the server, the tool and the arguments.

If you trust a server, open it in Settings, Integrations and turn on "Trust this server's reading tools". Tools marked "reads" can then run without asking in your Agent chats and in scheduled model tasks you create directly. When the Agent creates a task, it can use only the permissions it inherited. Turning on trust later cannot add tools to that task. Other tools still ask. The server declares which tools only read (`readOnlyHint: true`), so enable this only for servers you trust.

After the agent has read a text from outside and then your own data, these tools ask too, because a question to the server could contain that data. A scheduled task cannot ask, so the tool is refused there. Servers that contact nobody else can declare `openWorldHint: false` for a tool, and it then keeps running.

## Architecture
```
app.py                   # FastAPI entry point
core/      auth, database, middleware, constants
src/       llm_core, agent_loop, agent_tools, chat_processor, search/
routes/    chat, session, document, memory, model … endpoints
services/  docs, memory, search, hwfit (Cookbook) …
static/    index.html + app.js + style.css + js/ (modular front-end)
website/   landing page (index.html) + preview clips
```

## Data
All user data lives in `data/` (gitignored): `app.db` (sessions, messages, documents),
`memory.json`, `presets.json`, `uploads/`, `personal_docs/`, `chroma/`, `settings.json`.

To back up or restore everything in `data/`, see the
[Backup & Restore guide](backup-restore.md).

For upgrading from 1.0.3 to 1.0.4 and rolling back, see the
[1.0.4 Upgrade Guide](upgrade-1.0.4.md).

From 1.0.4 or later to 1.0.9 there are no extra steps: make a backup, update the checkout or
the image, and start Odysseus again.

For using Notes (checklists, images, sharing, reminders and agent actions), see
the [Notes guide](notes.md).
