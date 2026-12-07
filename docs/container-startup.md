# Container startup and volume migration

The Odysseus image starts its entrypoint as root by default to select the service account and align dedicated directory roots. The entrypoint runs setup and the server under the service UID/GID. The host Docker socket overlay grants access to the host daemon and requires a separate deployment decision.

## Prepare application volumes

Compose defaults to `PUID=1000` and `PGID=1000`. Set both to the desired positive numeric IDs in the deployment environment. Use dedicated locations for data, logs, SSH state, Cookbook-installed packages and Hugging Face model content. A custom mount over the application source or over an image-owned parent directory is unsupported. The runtime treats `/app/.env` as image-provided defaults. Set operator-specific configuration through Compose or an explicit configuration mount.

Fresh Compose bind directories created by Docker and fresh named volumes can be initialized. The entrypoint may change the ownership of a small number of known image directories and the directory inode at an explicit supported mount root. It never changes ownership of persistent files or descends into volume contents. A readable read-only Hugging Face model mount can be used without changing its owner. No directory under this cache is walked.

An existing volume whose contents are already accessible to the service can be reused. For older deployments with root-owned files or when changing IDs, stop all writers first. Back up the volume and record numeric owners, groups and modes, including any nested mounts. Prepare just the application-owned files and directories offline with host or storage tooling. Inspect linked files and nested mount boundaries before doing any recursive operation. Avoid recursive ownership changes on broad directories or shared model caches. Provide the required read or write access for model data independently.

For direct startup, pass both IDs, for example `--user 1000:1000`. Docker then runs the entire entrypoint without root privileges, so provision any mounted paths before starting. The container refuses startup when it cannot verify a required root, access required state, or complete setup. Its diagnostic identifies paths or directory roots already changed. Correct the deployment permissions and retry. Ownership changes on separate roots are not transactional. Use the recorded ownership and backup to restore a previous deployment, since changing image tags alone does not restore volume metadata.

## First administrator and recovery

For fresh container startup without `ODYSSEUS_ADMIN_PASSWORD`, `docker/container_setup.py` invokes `setup.setup_container()` under the non-root service UID/GID and generates a one-time administrator password in `data/.initial_admin_password` (mode `0600`, written and fsynced with `O_NOFOLLOW` before `data/auth.json` is committed). Retrieve it through an authorized terminal as that identity, for example `docker compose exec --user 1000:1000 odysseus cat /app/data/.initial_admin_password` when using the default IDs and data path. Substitute the configured IDs and path where applicable. The file is intended for initial login and is removed automatically after first administrator login or password rotation. Keep the file out of backups, logs, and support transcripts.

Alternatively, set `ODYSSEUS_ADMIN_USER` and a strong `ODYSSEUS_ADMIN_PASSWORD` through the deployment environment before first boot; pre-seeded credentials are committed directly to `data/auth.json` without creating `data/.initial_admin_password` (and any stale regular `.initial_admin_password` from an interrupted run is removed). The entrypoint passes all setup errors back to Docker and does not start the server after failed initialization. Correct the error and restart with the same volume. Changing the environment password does not reset an existing admin account.

## Health probes

Bridge networking probes container port 7000. The host-network overlay probes the configured port and address. The healthcheck maps wildcard IPv4 `0.0.0.0` to `127.0.0.1` and tries both loopbacks for wildcard IPv6 `::`. It brackets specific IPv6 literals and bypasses HTTP proxy settings.
