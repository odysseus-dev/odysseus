# Odysseus Helm chart

Deploys Odysseus and its sidecars into a **single Kubernetes namespace**, mirroring
`docker-compose.yml`, with Traefik `IngressRoute` and cert-manager TLS support:

| Component | Image | Port | Persistence |
|-----------|-------|------|-------------|
| odysseus  | `ghcr.io/odysseus-dev/odysseus` | 7000 | `data` PVC (`/app/data`, `/app/.ssh`, `/app/.cache/huggingface`, `/app/.local`) + `logs` PVC |
| chromadb  | `docker.io/chromadb/chroma:1.5.9` | 8000 | PVC `/data` |
| searxng   | `docker.io/searxng/searxng:2026.10.24-ef0ec03da` | 8080 | PVC `/etc/searxng` |
| ntfy      | `docker.io/binwiederhier/ntfy:v2.32.0` | 80 | PVC `/var/cache/ntfy` |

The sidecar image tags and digests match the pins in `docker-compose.yml`; bump
them together with upstream. Service discovery (`SEARXNG_INSTANCE`,
`CHROMADB_HOST`/`PORT`) is injected from the in-cluster service names, so the app
always points at what the chart deploys.

## Prerequisites

- Helm 3.8+ and a namespace (`helm install -n <ns>`).
- Kubernetes with Traefik v3 CRDs (`traefik.io/v1alpha1` — `IngressRoute`,
  `Middleware`) when routing is enabled.
- A `ReadWriteOnce` StorageClass (or set `storageClass`/`existingClaim`).
- An Odysseus image. The chart defaults to
  `ghcr.io/odysseus-dev/odysseus:latest`, published by
  `.github/workflows/docker-publish.yml` in the Odysseus repo. For production,
  pin a release/immutable tag or digest (`odysseus.image.tag` /
  `odysseus.image.digest`), or build and push your own:

  ```sh
  docker build -t <registry>/odysseus:<tag> .
  docker push <registry>/odysseus:<tag>
  ```

- `cert-manager` is declared as a chart dependency (`v1.22.0`) and installed by
  default with its CRDs. Set `cert-manager.enabled=false` if your cluster
  already runs cert-manager.

## Install

Build the cert-manager subchart dependency once before installing from a git
checkout (packaged/OCI charts already contain it):

```sh
helm repo add jetstack https://charts.jetstack.io
helm dependency build charts/odysseus
```

Basic install:

```sh
helm upgrade --install ody charts/odysseus \
  --namespace odysseus --create-namespace \
  --set odysseus.secrets.ODYSSEUS_ADMIN_PASSWORD=<password>
```

For a fork image, add
`--set odysseus.image.repository=<registry>/odysseus --set odysseus.image.tag=<tag>`.

Keep secrets out of git by using `--set`, a private values file, or
`odysseus.secrets.existingSecret` to reference a Secret you created.

If you omit `ODYSSEUS_ADMIN_PASSWORD`, the container entrypoint generates a
one-time password on first boot at `/app/data/.initial_admin_password` (because
the app is published on `0.0.0.0`). Read it as the service user and remove it
after login:

```sh
kubectl -n odysseus exec deploy/ody-odysseus -- \
  cat /app/data/.initial_admin_password
```

## Traefik IngressRoute, certificates, and Let's Encrypt

The chart replaces the standard Kubernetes `Ingress` with Traefik
`IngressRoute` resources. When `ingressRoute.enabled=true` it renders:

- an HTTPS `IngressRoute` on `ingressRoute.entryPoints` (default `websecure`)
  routing `ingressRoute.hosts` to the Odysseus Service;
- a cert-manager `Certificate` (`certificate.enabled=true`) for those hosts,
  stored in the TLS Secret used by the `IngressRoute`;
- an HTTP → HTTPS redirect `Middleware` + `IngressRoute` on
  `ingressRoute.redirect.entryPoint` (default `web`, disable with
  `ingressRoute.redirect.enabled=false`);
- optionally a Let's Encrypt `ClusterIssuer` when
  `letsencrypt.createClusterIssuer=true`.

Example with HTTPS and a chart-managed Let's Encrypt production issuer:

```sh
helm upgrade --install ody charts/odysseus \
  --namespace odysseus --create-namespace \
  --set odysseus.secrets.ODYSSEUS_ADMIN_PASSWORD=<password> \
  --set ingressRoute.enabled=true \
  --set 'ingressRoute.hosts[0]=odysseus.example.com' \
  --set letsencrypt.createClusterIssuer=true \
  --set letsencrypt.email=you@example.com
```

Use the Let's Encrypt staging endpoint while testing to avoid rate limits:

```sh
--set letsencrypt.server=https://acme-staging-v02.api.letsencrypt.org/directory
```

Notes:

- `letsencrypt.createClusterIssuer` creates a cluster-scoped resource, so the
  installing user needs permission for `cert-manager.io/v1` `ClusterIssuer`.
  If your platform team manages issuers, leave it `false` and set
  `certificate.issuerRef.name` (defaults to `letsencrypt.name`, i.e.
  `letsencrypt-prod`).
- The default ACME solver is HTTP-01 through temporary Kubernetes `Ingress`
  resources served by Traefik (`letsencrypt.ingressClassName: traefik`).
- To use a pre-existing TLS Secret instead of cert-manager, set
  `certificate.enabled=false` and `ingressRoute.tls.secretName=<secret-name>`.
- `ingressRoute.middlewares` attaches existing Traefik Middlewares in the
  release namespace to the HTTPS route. `ingressRoute.hosts` accepts multiple
  hostnames and `ingressRoute.pathPrefix` defaults to `/`.

To disable the bundled cert-manager dependency (when it is already installed in
the cluster):

```sh
--set cert-manager.enabled=false
```

## Notes

- `odysseus.replicaCount` stays at 1: SQLite + `ReadWriteOnce` PVCs allow one writer.
  To scale, move `DATABASE_URL` to an external DB and the data dirs to RWX storage.
- The application container starts as root by design — its entrypoint aligns the
  writable volume roots, then drops to `odysseus.puid`/`pgid` via gosu. Don't
  force a non-root `runAsUser` unless you rebuild the image without gosu. Existing
  PVC contents must be readable/writable by that UID/GID (see
  [container startup](../../docs/container-startup.md) in the Odysseus repo).
- The chart keeps the Cookbook directories (`/app/.ssh`, `/app/.cache/huggingface`,
  `/app/.local`) as subPaths of the `data` PVC. It intentionally does not set
  `ODYSSEUS_COMPOSE_SPLIT_STORAGE`, which is the Compose-only layout migration.
- ChromaDB stores vectors under `/data` (current `chromadb/chroma` images). The
  pre-1.0 `/chroma/chroma` path is not used; if you upgrade an old Compose install,
  follow the [migration guide](../../docs/chromadb-volume-migration.md).
- SearXNG runs as the non-root `977:977` user. The chart sets `fsGroup: 977` so
  the kubelet makes the `/etc/searxng` PVC writable; the bootstrap and settings
  migration scripts are copied into `files/` from `docker/searxng/bootstrap.py`
  and `scripts/migrate_searxng_settings.py` — keep them in sync with upstream.
- If `searxng.secretKey` is unset, the bootstrap script generates a secret on
  first boot and stores it in the persistent `settings.yml`. Set it for a fixed,
  managed value.
- All Services remain `ClusterIP` by default; expose the app via
  `ingressRoute.*` or `kubectl port-forward`. Set
  `odysseus.config.SECURE_COOKIES=true` when terminating HTTPS at Traefik and
  add hosts to `odysseus.config.ALLOWED_ORIGINS` if you use cross-origin clients.
- The application health checks use `GET /api/health`; SearXNG uses
  `GET /healthz`; ntfy uses `GET /v1/health`.
- `Chart.lock` pins the cert-manager dependency. After checkout, add the
  Jetstack repo and run `helm dependency build charts/odysseus` (or use
  `helm dependency update charts/odysseus`); dependency tarballs under `charts/`
  are generated artifacts and are not committed.

See also the [setup guide](../../website/setup.md#kubernetes-helm) and
[backup notes](../../website/backup-restore.md#docker-vs-native-vs-kubernetes-installs).
