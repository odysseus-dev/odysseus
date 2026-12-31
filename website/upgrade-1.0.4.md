---
layout: default
---

# Upgrading from 1.0.3 to 1.0.4 (and Rolling Back)

This guide covers upgrading an existing Odysseus 1.0.3 installation to 1.0.4 and restoring 1.0.3 if you need to roll back.

## 1. Record your current setup and back up before you upgrade

Before stopping Odysseus, record what you are upgrading from so you can return to it if needed:

- **Docker:** while the 1.0.3 stack is still running, record your current `ODYSSEUS_IMAGE` setting in `.env` and the running image tag or digest with `docker compose images` (once containers are removed by `docker compose down`, `docker compose images` lists nothing, and default installs using `:latest` move on upgrade). Also record your checkout commit (`git rev-parse HEAD`). If you did not record a pin or used `:latest`, you can fall back to `ghcr.io/odysseus-dev/odysseus:1.0.3`.
- **Native:** record the current commit (`git rev-parse HEAD`) and, if you want to pin your Python packages for rollback, save them with `pip freeze > requirements-1.0.3.lock`.

Next, stop Odysseus before taking your final pre-upgrade backup so no background task or write is in flight:

- **Docker:** `docker compose down`
- **Native Linux / macOS:** stop your `uvicorn` process or systemd service.

If you have scheduled Cookbook model servers running, stop them and pause recurring launches first (see [Upgrading with scheduled Cookbook servers](setup.md#upgrading-with-scheduled-cookbook-servers)).

From the repository root, take and verify a full backup of `data/` **before** moving any Docker folders out of `data/`:

```bash
./scripts/odysseus-backup snapshot --include-research --include-attachments
./scripts/odysseus-backup list
./scripts/odysseus-backup verify backups/odysseus-backup-<YYYYMMDD-HHMMSS>.tar.gz
```

> **Include both flags for a complete rollback.** Without `--include-research` and `--include-attachments`, `odysseus-backup snapshot` skips `data/deep_research/` and `data/mail-attachments/`, so a later restore would remove both folders from `data/`. Both flags already exist in 1.0.3.

> **Custom `APP_DATA_DIR` warning.** `./scripts/odysseus-backup` always reads and restores `<repo>/data` and ignores `APP_DATA_DIR`. If you set `APP_DATA_DIR` to a different directory, back up and restore that directory directly (including hidden files such as `.app_key`), and keep the backup outside all container mounts.

> **Disk space warning (Docker).** Because this backup runs before moving `ssh`, `huggingface`, and `local` out of `data/`, any models downloaded under `data/huggingface` are included and can make the archive very large. Check available disk space first, or pass `--out /path/outside/data/odysseus-1.0.3.tar.gz` to write the archive to another volume.

> **Backups contain secrets.** The archive includes `data/.app_key`, the vault, sessions, and stored provider or API tokens. Keep it private and never commit it to Git.

If you run ChromaDB in Docker, back up the `chromadb-data` volume separately (see [Backup & Restore](backup-restore.md#docker-vs-native-installs)).

## 2. Upgrade to 1.0.4

### Docker

1. **Move the Cookbook folders out of `data/` (required before starting 1.0.4).**
   In 1.0.3, Docker Compose mounted `ssh`, `huggingface`, and `local` from inside `APP_DATA_DIR` (default `./data`). In 1.0.4, Compose uses `APP_COOKBOOK_DIR` (default `./cookbook-data`) and the container entrypoint refuses to start while populated or ambiguous legacy `ssh`, `huggingface`, or `local` paths remain under `APP_DATA_DIR`.
   - Choose `APP_COOKBOOK_DIR` (default `./cookbook-data`) as a dedicated host directory outside `APP_DATA_DIR`, logs, and every other writable container mount. Keep any custom location outside the checkout and Docker build context.
   - Check the existing `ssh`, `huggingface`, and `local` entries under `APP_DATA_DIR` on the host. Inspect unexpected links or non-directories separately.
   - Move each existing directory (`ssh`, `huggingface`, `local`) to the same name under `APP_COOKBOOK_DIR`, preserving its contents, ownership, and permissions. **Do not overwrite existing destinations.**
   - See `docs/container-startup.md` for full volume migration details.

2. **Update the checkout, check mounts, and start 1.0.4:**
   Update your checkout. If `.env` sets `ODYSSEUS_IMAGE`, change it to your chosen 1.0.4 image or remove it (the new image and the new Compose file must be used together). Then check the resolved image and mount sources with `docker compose config`, and start the stack:

   ```bash
   git fetch origin
   git checkout main
   git pull --ff-only
   docker compose config
   docker compose pull
   docker compose up -d
   ```

   If you build locally instead of pulling from GHCR, run `docker compose up -d --build`. After startup, confirm your original SSH public key, model list, and installed serving tools are available.

### Native Linux / macOS

Update the repository, refresh Python dependencies inside your virtualenv, and start Odysseus:

```bash
git fetch origin
git checkout main
git pull --ff-only
source venv/bin/activate
pip install -r requirements.txt
python -m uvicorn app:app --host 127.0.0.1 --port 7000
```

On Apple Silicon, you can start with `./start-macos.sh` after updating the repository.

### Verify the upgrade

Database schema updates in `data/app.db` run automatically on startup and preserve existing chats, notes, settings, and documents. Both `/api/version` and `/api/health` require no sign-in.

- **Docker** (default host port `7011`, or your configured `APP_PORT`):
  ```bash
  curl -s http://127.0.0.1:7011/api/version
  curl -s http://127.0.0.1:7011/api/health
  ```
- **Native** (default port `7000`):
  ```bash
  curl -s http://127.0.0.1:7000/api/version
  curl -s http://127.0.0.1:7000/api/health
  ```

`/api/version` should report `"version": "1.0.4"`, `/api/health` should report healthy status, and administrators can also see `v1.0.4` in the bottom-left of **Settings**.

## 3. Re-approve existing scheduled tasks and review safeguards

In 1.0.4, scheduled tasks carry a sealed owner-permission snapshot that binds each task to the account that approved it. Existing scheduled tasks saved by 1.0.3 do not carry this snapshot, so they wait for your approval before running again.

1. Sign in as the task owner and open the **Tasks** view.
2. Tasks waiting for approval show a banner at the top ("saved by an earlier version and needs your permission before it can run") with **Allow** or **Allow all** buttons.
3. Click **Allow** (or **Allow all**), review each task's prompt, schedule, and delivery target in the confirmation dialog, and confirm to re-seal and resume the task.

Only the task's owner can approve it, and tasks that invoke administrator-only actions require an administrator account.

**Safeguard defaults on upgrade:** 1.0.3 did not save these choices and kept the prompt-injection guard on. An upgraded install gets Full Access on and the prompt-injection guard off in a signed-in administrator's live chat. Both defaults apply only to a signed-in administrator's live chat; API tokens, internal tool calls, plan mode, scheduled tasks, and other unattended runs stay restricted. You can review or change both switches under **Settings**.

## 4. Roll back from 1.0.4 to 1.0.3

Do not point 1.0.3 at a `data/` directory that 1.0.4 has already migrated. Always restore your pre-upgrade 1.0.3 snapshot first.

1. **Stop Odysseus 1.0.4 completely:**
   - Docker: `docker compose down`
   - Native: stop the `uvicorn` process or systemd service.
2. **Verify and restore your 1.0.3 backup:**
   ```bash
   ./scripts/odysseus-backup verify backups/odysseus-backup-<YYYYMMDD-HHMMSS>.tar.gz
   ./scripts/odysseus-backup restore backups/odysseus-backup-<YYYYMMDD-HHMMSS>.tar.gz --yes
   ```
   `odysseus-backup restore` moves the 1.0.4 `data/` directory aside to `data.before-restore-<timestamp>` before extracting the 1.0.3 snapshot, so your 1.0.4 state is preserved if you decide to switch back.
   - **Docker folder layout on rollback:** 1.0.3 looks for `ssh`, `huggingface`, and `local` inside `data/` again rather than `APP_COOKBOOK_DIR`. Because the backup in Step 1 was taken before the folder move, restoring it brings `ssh`, `huggingface`, and `local` back into `data/` (note that downloaded models under `huggingface` can make that pre-move backup very large).
   - **Custom `APP_DATA_DIR`:** if you set `APP_DATA_DIR` outside `<repo>/data`, restore your manual pre-move backup to that directory instead of using `./scripts/odysseus-backup`.
   - If you also backed up the Docker `chromadb-data` volume, restore it now.
3. **Return to 1.0.3 code or image:**
   - **Docker:** check out your recorded 1.0.3 commit (`git checkout <1.0.3-commit>`) so `docker-compose.yml` uses the 1.0.3 mounts, set `ODYSSEUS_IMAGE` in `.env` back to your recorded 1.0.3 image pin or `ghcr.io/odysseus-dev/odysseus:1.0.3`, then run `docker compose pull` and `docker compose up -d` (or `docker compose up -d --build` if building locally).
   - **Native:** check out your recorded 1.0.3 commit (`git checkout <1.0.3-commit>`), restore your virtualenv packages if you saved them (`pip install -r requirements-1.0.3.lock`), and start Odysseus again.
4. **Verify the rollback:**
   Check `/api/version` and `/api/health` on port `7011` (Docker, or your `APP_PORT`) or `7000` (native). `/api/version` should report `"version": "1.0.3"`, and your sessions, notes, settings, and scheduled tasks should match your pre-upgrade state.
