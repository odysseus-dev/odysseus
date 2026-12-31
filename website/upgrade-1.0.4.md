---
layout: default
---

# Upgrading from 1.0.3 to 1.0.4 (and Rolling Back)

This guide covers upgrading an existing Odysseus 1.0.3 installation to 1.0.4 and restoring 1.0.3 if you need to roll back.

## 1. Back up before you upgrade

Stop Odysseus before taking your final pre-upgrade backup so no background task or write is in flight.

- **Docker:** `docker compose down`
- **Native Linux / macOS:** stop your `uvicorn` process or systemd service.

If you have scheduled Cookbook model servers running, stop them and pause recurring launches first (see [Upgrading with scheduled Cookbook servers](setup.md#upgrading-with-scheduled-cookbook-servers)).

From the repository root, take and verify a backup of `data/`:

```bash
./scripts/odysseus-backup snapshot
./scripts/odysseus-backup list
./scripts/odysseus-backup verify backups/odysseus-backup-<YYYYMMDD-HHMMSS>.tar.gz
```

> **Backups contain secrets.** The archive includes `data/.app_key`, the vault, sessions, and stored provider or API tokens. Keep it private and never commit it to Git.

Record what you are upgrading from so you can return to it if needed:

- **Docker:** record your current `ODYSSEUS_IMAGE` pin (or image digest from `docker compose images`). If you run ChromaDB in Docker, back up the `chromadb-data` volume separately (see [Backup & Restore](backup-restore.md#docker-vs-native-installs)). If your Compose stack still stores `ssh`, `huggingface`, or `local` inside `data/`, move them to `APP_COOKBOOK_DIR` (default `./cookbook-data`) as described in `docs/container-startup.md`.
- **Native:** record the current commit (`git rev-parse HEAD`) and, if you want to pin your Python packages for rollback, save them with `pip freeze > requirements-1.0.3.lock`.

## 2. Upgrade to 1.0.4

### Docker

Update your checkout (or set `ODYSSEUS_IMAGE` in `.env` to your chosen `1.0.4` image pin) and start the stack:

```bash
git fetch origin
git checkout main
git pull --ff-only
docker compose pull
docker compose up -d
```

If you build locally instead of pulling from GHCR, run `docker compose up -d --build`.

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

Database schema updates in `data/app.db` run automatically on startup and preserve existing chats, notes, settings, and documents. Confirm the running version:

```bash
curl -s http://127.0.0.1:7000/api/version
curl -s http://127.0.0.1:7000/api/ready
```

`/api/version` should report `"version": "1.0.4"`, and administrators can also see `v1.0.4` in the bottom-left of **Settings**.

## 3. Re-approve existing scheduled tasks

In 1.0.4, scheduled tasks carry a sealed owner-permission snapshot that binds each task to the account that approved it. Existing scheduled tasks saved by 1.0.3 do not carry this snapshot, so they wait for your approval before running again.

1. Sign in as the task owner and open the **Tasks** view.
2. Tasks waiting for approval show a banner at the top ("saved by an earlier version and needs your permission before it can run") with **Allow** or **Allow all** buttons.
3. Click **Allow** (or **Allow all**), review each task's prompt, schedule, and delivery target in the confirmation dialog, and confirm to re-seal and resume the task.

Only the task's owner can approve it, and tasks that invoke administrator-only actions require an administrator account. Any previously saved safeguard choices in `data/settings.json` are kept; you can review or change agent safeguards (such as trusted-owner access and the prompt-injection guard) under **Settings**.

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
   `odysseus-backup restore` moves the 1.0.4 `data/` directory aside to `data.before-restore-<timestamp>` before extracting the 1.0.3 snapshot, so your 1.0.4 state is preserved if you decide to switch back. If you also backed up the Docker `chromadb-data` volume, restore it now.
3. **Return to 1.0.3 code or image:**
   - **Docker:** set `ODYSSEUS_IMAGE` in `.env` back to your recorded 1.0.3 image tag or pin (or check out your recorded 1.0.3 commit and run `docker compose up -d --build`), then run `docker compose up -d`.
   - **Native:** check out your recorded 1.0.3 commit (`git checkout <1.0.3-commit>`), restore your virtualenv packages if you saved them (`pip install -r requirements-1.0.3.lock`), and start Odysseus again.
4. **Verify the rollback:**
   Check `/api/version` (should report `"version": "1.0.3"`) and confirm your sessions, notes, settings, and scheduled tasks match your pre-upgrade state.
