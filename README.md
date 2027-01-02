<p align="center">
  <img src="assets/branding/odysseus-wordmark.png" alt="Odysseus" width="248">
</p>

<p align="center">
  A self-hosted AI workspace for chat, agents, web browsing, research, documents, photo editing, email, notes, calendar, and local model workflows.
</p>

<p align="center">
  <a href="#quick-start">Quick Start</a> ·
  <a href="website/setup.md">Setup Guide</a> ·
  <a href="CONTRIBUTING.md">Contributing</a> ·
  <a href="ROADMAP.md">Roadmap</a>
</p>

<p align="center">
  <a href="https://repology.org/project/odysseus-ai/versions"><img src="https://repology.org/badge/vertical-allrepos/odysseus-ai.svg" alt="Packaging status"></a>
</p>

<p align="center">
  <img src="assets/branding/odysseus-browser.jpg" alt="Odysseus interface">
</p>

---

## Features

<table>
<tr>
<td width="50%" valign="top">
  <img src="assets/branding/feature-cookbook.webp" alt="Cookbook in Odysseus"><br>
  <strong>Cookbook</strong><br>
  Find, download and serve models all in one place.
</td>
<td width="50%" valign="top">
  <img src="assets/branding/feature-browser.webp" alt="Browser in Odysseus"><br>
  <strong>Browser</strong><br>
  Use a browser or let your agent take over live.
</td>
</tr>
<tr>
<td width="50%" valign="top">
  <img src="assets/branding/feature-photostop.webp" alt="Photostop in Odysseus"><br>
  <strong>Photostop</strong><br>
  Edit photos with layers and masks, or let AI do the retouching.
</td>
<td width="50%" valign="top">
  <img src="assets/branding/feature-email.webp" alt="Email in Odysseus"><br>
  <strong>Email</strong><br>
  Write your emails, and sort, organize and summarize your inbox.
</td>
</tr>
</table>

**Also included**

- **Chat and agents:** local or API models, with tools, MCP, files, shell, skills and memory.
- **Deep Research:** searches the web, reads the sources and writes a report.
- **Compare:** test models side by side without seeing which is which.
- **Documents:** a writing-first editor with AI edits and suggestions.
- **Notes:** checklists and reminders, with sharing and version history.
- **Calendar and tasks:** CalDAV sync, reminders and scheduled agents.
- **And more:** image gallery, themes, web search, presets and 2FA.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/branding/ajax-logo.png">
  <img src="assets/branding/ajax-logo-dark.png" alt="Ajax" width="170">
</picture>

### Your own model, built for Odysseus

A 9B model we fine-tuned for agent work in Odysseus: searching, reading files and using tools. It runs on your own hardware, with versions for NVIDIA GPUs, Apple Silicon and llama.cpp.

Download and start Ajax directly in Odysseus! It can also use the Ajax Router, a small helper model that picks the right tool at each step.

For step-by-step instructions, versions, and hardware requirements, see [Run Ajax](website/setup.md#run-ajax) in the setup guide.

## Quick Start

You need Docker.

```bash
git clone -b main https://github.com/odysseus-dev/odysseus.git
cd odysseus
cp .env.example .env
docker compose up -d --build
```

Open `http://localhost:7011` when the containers are healthy and create your account.

### Kubernetes (Helm)

A Helm chart lives in [`charts/odysseus`](charts/odysseus). It deploys Odysseus with
ChromaDB, SearXNG, and ntfy into a single namespace, bundles cert-manager as a
Helm dependency (with its CRDs in the parent chart's `crds/` directory), and uses
Traefik `IngressRoute` + cert-manager `Certificate` resources for HTTPS (with
optional Let's Encrypt `ClusterIssuer`).

```bash
helm repo add jetstack https://charts.jetstack.io
helm dependency build charts/odysseus
helm upgrade --install ody charts/odysseus \
  --namespace odysseus --create-namespace \
  --set odysseus.secrets.ODYSSEUS_ADMIN_PASSWORD=<password> \
  --set ingressRoute.enabled=true \
  --set 'ingressRoute.hosts[0]=odysseus.example.com' \
  --set letsencrypt.createClusterIssuer=true \
  --set letsencrypt.email=you@example.com
```

The chart's `crds/` directory makes the single command above work on a fresh
cluster: Helm installs the cert-manager CRDs first, and cert-manager's
`startupapicheck` hook waits for its webhook before the chart's
`Certificate`/`ClusterIssuer` hooks are applied. The HTTP-01 solver sets
`waitInsteadOfSelfCheck: 30s` by default so issuance also works behind NAT
loopback or split-horizon DNS (requires cert-manager >= v1.21; set
`letsencrypt.waitInsteadOfSelfCheck=""` to restore the self-check). Helm does
not upgrade or delete `crds/` resources. The chart's post-delete cleanup hook
removes hook-created `Certificate`/`ClusterIssuer` resources, cert-manager's
`startupapicheck` hook resources, and generated ACME/webhook Secrets on
`helm uninstall`, so the chart's Deployments, Pods, Jobs, PVCs, and
StorageClass are deleted too. The TLS Secret is retained so reinstalls reuse
the existing certificate instead of requesting a new one from Let's Encrypt. The chart also creates its own StorageClass with
`reclaimPolicy: Retain` and uses it for its PVCs, so the retained PVs and
their data remain on disk after uninstall; remove those PVs manually when the
data is no longer needed. For storage that survives uninstall/reinstall, enable
the static NFS PV option (`nfs.enabled=true`, `nfs.server`, `nfs.path`); each
component PVC binds to its own NFS PV and the data stays on the NFS export. See
the [chart README](charts/odysseus/README.md#storageclass-and-reclaim-policy)
for StorageClass, NFS, and retention details.

Set `cert-manager.enabled=false` when the cluster already has cert-manager, or
point `certificate.issuerRef.name` at an existing issuer. GPU passthrough is
disabled by default; on a node with the NVIDIA device plugin and an `nvidia`
RuntimeClass, set `odysseus.gpu.enabled=true` (see
[GPU access](charts/odysseus/README.md#gpu-access)). See the
[chart README](charts/odysseus/README.md) and the
[setup guide](website/setup.md#kubernetes-helm) for all values and TLS options.

For native installs, Windows, macOS, GPUs, HTTPS and production setups, see the [setup guide](website/setup.md). If something doesn't start, see the [container startup guide](docs/container-startup.md).

`dev` is the default branch and gets changes first. Use [`main`](https://github.com/odysseus-dev/odysseus/tree/main) for the more curated version.

## Contributing

Help is welcome. The best entry points are fresh-install testing, provider setup bugs, mobile/editor polish, docs, and small focused refactors. See [CONTRIBUTING.md](CONTRIBUTING.md) and [ROADMAP.md](ROADMAP.md).

## Security

Odysseus is a self-hosted workspace with powerful local tools. Keep auth enabled, keep private data out of Git, and do not expose raw model/service ports publicly.

- Keep `AUTH_ENABLED=true` for any network-accessible deployment.
- Keep `LOCALHOST_BYPASS=false` outside local development.

Deployment details are in the [setup guide](website/setup.md#security-notes).

## Community & Growth

<p align="center">
  <a href="https://trendshift.io/repositories/43167">
      <a href="https://trendshift.io/repositories/43167?utm_source=trendshift-badge&amp;utm_medium=badge&amp;utm_campaign=badge-trendshift-43167" target="_blank" rel="noopener noreferrer"><img src="https://trendshift.io/api/badge/trendshift/repositories/43167/monthly" alt="odysseus-dev%2Fodysseus | Trendshift" width="230"/></a>
  </a>
</p>

<p align="center">
  <a href="https://star-history.dera.page/#odysseus-dev/odysseus&type=date&legend=top-left">
    <picture>
      <source
        media="(prefers-color-scheme: dark)"
        srcset="https://star-history.dera.page/svg?repos=odysseus-dev/odysseus&type=date&theme=dark&legend=top-left"
      />
      <source
        media="(prefers-color-scheme: light)"
        srcset="https://star-history.dera.page/svg?repos=odysseus-dev/odysseus&type=date&legend=top-left"
      />
      <img
        src="https://star-history.dera.page/svg?repos=odysseus-dev/odysseus&type=date&legend=top-left"
        alt="Odysseus GitHub star history"
        width="100%"
      />
    </picture>
  </a>
</p>

## License

AGPL-3.0-or-later -- see [LICENSE](LICENSE) and [ACKNOWLEDGMENTS.md](ACKNOWLEDGMENTS.md).
