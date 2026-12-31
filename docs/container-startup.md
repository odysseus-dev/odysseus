# Container startup and volume migration

The Odysseus image starts its entrypoint as root by default to select the service account and align dedicated directory roots. The entrypoint runs setup and the server under the service UID/GID. The host Docker socket overlay grants access to the host daemon and requires a separate deployment decision.

## Upgrade existing Compose storage

The CPU and standalone GPU configurations use `APP_COOKBOOK_DIR` (default
`./cookbook-data`) for SSH keys, model downloads and installed tools. Use a
dedicated host directory outside `APP_DATA_DIR`, logs and every other writable
container mount. Only its three subdirectories are mounted. Keep a custom
location outside the checkout and Docker build context.

Older versions kept these folders inside `APP_DATA_DIR`. The first start of this
version takes them over, once:

- `ssh` and `local` move to `APP_COOKBOOK_DIR`.
- `huggingface` stays where it is and is linked, because models can be hundreds
  of GB. Do not delete it from the data directory.

Back up the data directory before you upgrade. The move needs free space for a
second copy of `local`. If it is interrupted, it goes on at the next start. If
the start stops with a message, fix the cause and start this version again. Do
not start the older version in between: it no longer finds what has already moved.

The entrypoint stops before the move if an old folder is a link or if both
folders already hold files. Stop the stack and back up both locations before
making changes. If both folders hold files:

- For `ssh` or `local`, keep the files you need in one folder and empty the other.
- For `huggingface`, **do not empty `APP_DATA_DIR/huggingface`**. The entries in
  `APP_COOKBOOK_DIR/huggingface` may be links to the only copies of your models.
  Move the entries in `APP_COOKBOOK_DIR/huggingface` aside, including any
  downloaded models, without following links. Start again to recreate the links.
  Check for name conflicts before restoring any additional models.

When the move goes on after an interruption, it deletes an old file or folder
only if the new one holds the same content. Otherwise it stops, names the path
and leaves both copies as they are. In that message, `/app/data` is
`APP_DATA_DIR`, and `/app/.ssh` and `/app/.local` are `ssh` and `local` in
`APP_COOKBOOK_DIR`. Stop the stack and copy both versions somewhere safe. Then:

- to keep the version in the data directory, first delete the corresponding
  entry in `APP_COOKBOOK_DIR`. If it is a link, remove only the link. Then use
  `cp -a` to copy the version from the data directory to that now vacant path.
- to keep the version in `APP_COOKBOOK_DIR`, delete the one in the data directory.

Start again. An SSH key is a pair: make the same choice for `id_ed25519` and
`id_ed25519.pub`.

To move the models too, stop the stack, delete the links in
`APP_COOKBOOK_DIR/huggingface` and move the contents of
`APP_DATA_DIR/huggingface` there.

The in-container paths remain `/app/.ssh`, `/app/.cache/huggingface` and
`/app/.local`. Direct Docker launches with independent mounts are unchanged.

## Prepare application volumes

Compose defaults to `PUID=1000` and `PGID=1000`. Set both to the desired positive numeric IDs in the deployment environment. Use dedicated locations for data, logs, SSH state, Cookbook-installed packages and Hugging Face model content. Dedicated mounts at the fixed writable directory roots `/app/.cache`, `/app/.npm`, `/app/.config`, `/app/bin`, `/app/llama.cpp`, and `/app/services/cache/search` are also supported. A custom mount over the application source or over a protected image-owned parent directory is unsupported. The runtime treats `/app/.env` as image-provided defaults. Set operator-specific configuration through Compose or an explicit configuration mount.

Fresh Compose bind directories created by Docker and fresh named volumes can be initialized. The entrypoint may change the ownership of a small number of known image directories and the directory inode at an explicit supported mount root. It never changes ownership of persistent files or descends into volume contents. A readable read-only Hugging Face model mount can be used without changing its owner. No directory under this cache is walked.

An existing volume whose contents are already accessible to the service can be reused without changing another owner's volume. If a dedicated volume rejects an ownership change because of filesystem or storage policy, startup proceeds to a non-root access check, not directly to the server. Required writable roots must support reading, creating, writing and removing a temporary file as the service identity. Failure stops startup. Read-only Hugging Face model mounts retain their separate read-access contract. For older deployments with root-owned files or when changing IDs, stop all writers first. Back up the volume and record numeric owners, groups and modes, including any nested mounts. Prepare just the application-owned files and directories offline with host or storage tooling. Inspect linked files and nested mount boundaries before doing any recursive operation. Avoid recursive ownership changes on broad directories or shared model caches. Provide the required read or write access for model data independently.

For direct startup, pass both IDs, for example `--user 1000:1000`. Docker then runs the entire entrypoint without root privileges, so provision any mounted paths before starting. The container refuses startup when it cannot verify a required root, access required state, or complete setup. Its diagnostic identifies paths or directory roots already changed. Correct the deployment permissions and retry. Ownership changes on separate roots are not transactional. Use the recorded ownership and backup to restore a previous deployment, since changing image tags alone does not restore volume metadata.

The image redirects CUDA JIT caching and Triton's home/cache defaults into `/app/.cache` (`CUDA_CACHE_PATH`, `TRITON_HOME`, `TRITON_CACHE_DIR`). Default cache directories are initialized by the service user, not root. Operators who override these environment variables must provision their selected paths. This does not change ownership of the protected HOME itself.

## First administrator and recovery

When the web UI is published on loopback only (`APP_BIND=127.0.0.1`, the Compose default) and `ODYSSEUS_ADMIN_PASSWORD` is not set, no account is created at startup. Open Odysseus in a browser and the first page asks you to create the administrator. Whoever opens it first becomes the administrator, so create the account before putting a reverse proxy or tunnel in front of it.

When `APP_BIND` is any other address, or is not passed to the container, `docker/container_setup.py` invokes `setup.setup_container()` under the non-root service UID/GID and generates a one-time administrator password in `data/.initial_admin_password` (mode `0600`, written and fsynced with `O_NOFOLLOW` before `data/auth.json` is committed). Retrieve it through an authorized terminal as that identity, for example `docker compose exec --user 1000:1000 odysseus cat /app/data/.initial_admin_password` when using the default IDs and data path. Substitute the configured IDs and path where applicable. The file is intended for initial login and is removed automatically after first administrator login or password rotation. Keep the file out of backups, logs, and support transcripts.

Alternatively, set `ODYSSEUS_ADMIN_USER` and a strong `ODYSSEUS_ADMIN_PASSWORD` through the deployment environment before first boot; pre-seeded credentials are committed directly to `data/auth.json` without creating `data/.initial_admin_password` (and any stale regular `.initial_admin_password` from an interrupted run is removed). The entrypoint passes all setup errors back to Docker and does not start the server after failed initialization. Correct the error and restart with the same volume. Changing the environment password does not reset an existing admin account.

## Health probes

Bridge networking probes container port 7000. The host-network overlay probes the configured port and address. The healthcheck maps wildcard IPv4 `0.0.0.0` to `127.0.0.1` and tries both loopbacks for wildcard IPv6 `::`. It brackets specific IPv6 literals and bypasses HTTP proxy settings.
