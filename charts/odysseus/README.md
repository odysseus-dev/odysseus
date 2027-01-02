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
  default. Its CRDs are vendored in `charts/odysseus/crds/`, so a fresh-cluster
  install creates the CRDs before the `Certificate` and `ClusterIssuer` in the
  same release. Set `cert-manager.enabled=false` if your cluster already runs
  cert-manager (existing CRDs are reused).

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

## StorageClass and reclaim policy

By default the chart creates its own cluster-scoped StorageClass and uses it for
all chart-created PVCs:

```yaml
storageClass:
  create: true
  name: ""                              # defaults to "<fullname>-local-path"
  provisioner: rancher.io/local-path
  reclaimPolicy: Retain
  volumeBindingMode: WaitForFirstConsumer
  parameters: {}
  mountOptions: []
```

The default `reclaimPolicy: Retain` protects data: when a PVC is deleted
(including during `helm uninstall`), the dynamically provisioned PV moves to
`Released` instead of being deleted, and its backing data stays on disk. The
chart does not delete retained PVs; remove them manually once the data is no
longer needed.

## NFS PersistentVolumes

For data that must outlive `helm uninstall`/`helm upgrade --install` cycles,
enable the chart's static NFS PVs. Each chart-created PVC is bound directly (by
`volumeName`) to a dedicated static PV pointing at the NFS export; the chart's
local-path StorageClass is then not created. The data itself lives on the NFS
server, so deleting and recreating the release (and its PV/PVC objects) leaves
models, databases, and other files intact.

NFS mode is only used when `nfs.enabled: true` is set explicitly; setting
`nfs.server`/`nfs.path` alone does not enable it.

```yaml
nfs:
  enabled: true
  server: 192.168.1.10
  # Base path; each component gets <path>/<namespace>/<fullname>/<component>.
  path: /exports/odysseus
  paths: {}          # optional per-component absolute path overrides
  reclaimPolicy: Retain
  accessModes:       # must include each component's accessMode (default RWO)
    - ReadWriteMany
    - ReadWriteOnce
  mountOptions: []
```

Example per-component paths when the NFS directories already exist:

```yaml
nfs:
  enabled: true
  server: 192.168.1.10
  path: /exports/odysseus
  paths:
    data: /exports/odysseus/data
    logs: /exports/odysseus/logs
    chromadb: /exports/odysseus/chromadb
    searxng: /exports/odysseus/searxng
    ntfy: /exports/odysseus/ntfy
```

Install/upgrade flag form:

```sh
helm upgrade --install ody charts/odysseus \
  --namespace odysseus --create-namespace \
  --set nfs.enabled=true \
  --set nfs.server=192.168.1.10 \
  --set nfs.path=/exports/odysseus
```

The NFS server/export and any per-component subdirectories (when not using
`paths`) must exist and be writable by the component UIDs/GIDs (Odysseus
1000:1000, SearXNG 977:977). The chart creates five PVs by default, named
`<fullname>-<component>-nfs` (`data`, `logs`, `chromadb`, `searxng`, `ntfy`),
with `nfs.reclaimPolicy: Retain`. `nfs.enabled=true` overrides the
StorageClass/dynamic-provisioning path for chart-created PVCs; components using
`persistence.<component>.existingClaim` are left untouched.

When enabled, `helm uninstall` still removes the chart's PVCs and PV objects (as
well as the other release resources); only the NFS export itself remains.
Reinstalling the same release name/namespace re-creates the PVs with the same
paths and the new PVCs bind back to the same NFS data.

Set `storageClass.create=false` to omit the chart-managed StorageClass and fall
back to the cluster default or per-component `persistence.storageClass`. On
clusters without the k3s/RKE `local-path` provisioner, set `storageClass` or a
per-component `persistence.storageClass` to the provisioner/class your cluster
provides (prefer a `Retain` class). A per-component `persistence.storageClass`
always overrides the chart-managed class.

If you are upgrading an existing release whose PVCs are bound to another
StorageClass, Kubernetes does not allow changing `spec.storageClassName` on a
bound PVC. Patch the existing PVs to `reclaimPolicy: Retain` before deleting
any PVC, then migrate/recreate the PVCs onto the new class; a plain in-place
`helm upgrade` of those PVCs will be rejected.

## GPU access

GPU passthrough is disabled by default. Enable it for a node that exposes an
NVIDIA GPU through the NVIDIA device plugin or GPU Operator (`nvidia.com/gpu`)
and provides an `nvidia` RuntimeClass backed by the NVIDIA Container Runtime:

```sh
helm upgrade --install ody charts/odysseus \
  --namespace odysseus --create-namespace \
  --set odysseus.secrets.ODYSSEUS_ADMIN_PASSWORD=<password> \
  --set odysseus.gpu.enabled=true
```

The chart then sets `runtimeClassName: nvidia` and adds `nvidia.com/gpu: 1` to
both the pod's requests and limits. Adjust with `odysseus.gpu.count`,
`odysseus.gpu.resourceName`, and `odysseus.gpu.runtimeClassName` if your cluster
uses a different GPU resource name or RuntimeClass; leave `runtimeClassName`
empty when the cluster's default runtime already supports GPU injection. An
explicit `odysseus.resources` map is preserved while the GPU entry is merged
into its requests and limits.

Verify the pod sees the device:

```sh
kubectl -n odysseus exec deploy/ody-odysseus -- nvidia-smi -L
```

The Odysseus image is intentionally slim: GPU passthrough provides the device
and driver libraries, not an inference engine. Install CUDA-enabled engines or
llama.cpp builds through **Cookbook → Dependencies** (persisted in `/app/.local`)
before starting GPU model servers. See the
[setup guide](../../website/setup.md) for the same
passthrough-versus-CUDA-userspace distinction.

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
- The solver renders `waitInsteadOfSelfCheck: 30s` by default. This skips
  cert-manager's HTTP-01 self-check and asks the ACME server to validate 30
  seconds after presenting the challenge, which avoids failures behind NAT
  loopback or split-horizon DNS where cert-manager pods cannot reach the public
  hostname that Let's Encrypt resolves. It requires cert-manager >= v1.21 (the
  bundled dependency is v1.22.0). Set
  `letsencrypt.waitInsteadOfSelfCheck=""` to restore cert-manager's self-check,
  or raise the duration (for example `1m`) if your ingress needs longer to
  propagate the temporary solver route.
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

### cert-manager CRDs

The chart contains the cert-manager v1.22.0 CRDs under `charts/odysseus/crds/`
and sets `cert-manager.crds.enabled=false` so the subchart does not render a
second copy. Helm installs top-level `crds/` files before rendering templates,
which is why `Certificate` and `ClusterIssuer` work in the same fresh install:

```sh
# Fresh cluster, single command (no separate cert-manager install):
helm upgrade --install ody charts/odysseus \
  --namespace odysseus --create-namespace \
  --set odysseus.secrets.ODYSSEUS_ADMIN_PASSWORD=<password> \
  --set ingressRoute.enabled=true \
  --set 'ingressRoute.hosts[0]=odysseus.example.com' \
  --set letsencrypt.createClusterIssuer=true \
  --set letsencrypt.email=you@example.com
```

Helm behavior to keep in mind:

- CRDs in `crds/` are installed only on initial release creation and are
  skipped when the CRD already exists. Helm does **not** upgrade or delete
  `crds/` resources on `helm upgrade` or `helm uninstall`. Before upgrading the
  chart across a cert-manager CRD version bump, apply the updated files
  manually, for example `kubectl apply -f charts/odysseus/crds/`.
- If you disable the subchart with `cert-manager.enabled=false`, the `crds/`
  files still install on a fresh release (Helm skips them if the cluster
  already has them). This is harmless when reusing an existing cert-manager and
  required when the CRDs are not present yet.
- Do not also set `cert-manager.crds.enabled=true`; the subchart's templated
  CRDs would conflict with the CRDs bundled in `crds/`.

### Webhook readiness and hook lifecycle

Creating a cert-manager `Certificate` or `ClusterIssuer` invokes cert-manager's
validating webhook, which is not reachable until its Pod/Service are ready. To
avoid a failed first install, both resources are rendered as Helm
`post-install,post-upgrade` hooks with weight `5`:

- The chart keeps `cert-manager.startupapicheck.enabled=true` and overrides
  the hook annotations on its Job, ServiceAccount, Role, and RoleBinding to
  run on both `post-install` and `post-upgrade` (ServiceAccount/RBAC at weight
  `-5`, Job at weight `1`). The Job waits for cert-manager's API/webhook
  before the chart's weight-`5` hooks run, including after upgrades or
  reinstalls where cainjector has not yet injected the webhook CA bundle. Do
  not disable it when using the bundled cert-manager.
- When `cert-manager.enabled=false`, the existing cert-manager webhook is
  expected to be ready; the same hooks still run after other release resources.
- `helm upgrade` re-applies the hooks. Helm's default `before-hook-creation`
  policy deletes and recreates the hook resources before applying them; the TLS
  Secret is left intact by cert-manager's default secret policy, so Traefik
  keeps serving the existing certificate while the `Certificate` reconciles.

### Uninstall and cleanup

Helm does not track hook resources as part of the release manifest and does
not delete them on `helm uninstall`. The chart therefore includes a `post-delete`
cleanup hook (`hooks.cleanup.enabled=true` by default). It runs after Helm has
deleted the release's normal resources (including the cert-manager workloads)
and removes:

- the cert-manager `startupapicheck` Job, Pod, ServiceAccount, Role, and
  RoleBinding (matched by the release's labels);
- the chart-managed `Certificate` and optional `ClusterIssuer`;
- the generated ACME account key Secret and cert-manager webhook CA Secret.

The TLS Secret is intentionally **not** deleted. Cert-manager reuses a valid
existing certificate from that Secret when the `Certificate` is recreated, so
uninstall/reinstall and upgrades do not request a new Let's Encrypt
certificate (and do not consume the per-hostname issuance rate limit). Delete
the TLS Secret manually only if you actually want a new certificate issued.

The cleanup hook runs as a `registry.k8s.io/kubectl` Job with narrowly scoped
RBAC and is itself deleted by Helm after it succeeds
(`helm.sh/hook-delete-policy: hook-succeeded`). With the default `Retain`
StorageClass, `helm uninstall` removes the chart-managed StorageClass, PVCs,
Deployments, Pods, Jobs, Services, application Secrets, `Certificate`, and
`ClusterIssuer`. The only chart-created resources left behind are the released
PVs and their data (with NFS disabled) and the retained TLS Secret; the
namespace and the cert-manager CRDs are not deleted by Helm, by design. With
`nfs.enabled=true`, the local PVs are not created and the release's NFS PV/PVC
objects are deleted too; the data remains on the NFS export and is reused when
the same release is reinstalled.

If you disable the cleanup hook (`--set hooks.cleanup.enabled=false`) or a
release was installed with an older chart version that did not include it, run
`helm upgrade` with the current chart before uninstalling, or clean up manually:

```sh
kubectl -n <namespace> delete job,pod,serviceaccount,role,rolebinding \
  -l app.kubernetes.io/instance=<release>,app.kubernetes.io/component=startupapicheck
kubectl -n <namespace> delete certificate/<release>-<chart>-tls
kubectl delete clusterissuer <letsencrypt.name>
kubectl -n <namespace> delete secret/<letsencrypt.name>-account-key \
  secret/<release>-cert-manager-webhook-ca
```

Keep `secret/<release>-<chart>-tls` unless you want the next install to obtain
a fresh certificate.

Retained local-path PVs from a previous uninstall are intentionally left
behind; delete them manually once their data is no longer needed.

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
  An `init-data` initContainer creates those subdirectories and aligns their
  ownership with `odysseus.puid`/`pgid`, which is required on NFS because
  Kubernetes creates missing subPath directories as root and the in-image
  ownership helper will not chown an NFS mount whose reported root is `/`.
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
- `Chart.lock` pins the cert-manager dependency, and the matching v1.22.0 CRDs
  are vendored in `crds/`. After checkout, add the Jetstack repo and run
  `helm dependency build charts/odysseus` (or use
  `helm dependency update charts/odysseus`); dependency tarballs under `charts/`
  are generated artifacts and are not committed. When bumping the dependency
  version, update the vendored CRDs from the matching cert-manager release.

See also the [setup guide](../../website/setup.md#kubernetes-helm) and
[backup notes](../../website/backup-restore.md#docker-vs-native-vs-kubernetes-installs).
