<p align="center">
  <img src="assets/branding/odysseus-wordmark.png" alt="Odysseus" width="248">
</p>

<h1 align="center">Private, optimized, fast AI on your own computer</h1>

<p align="center">
  Run local models, easy and uncompromised.
</p>

<p align="center">
  <a href="#quick-start">Quick Start</a> ·
  <a href="#what-you-get">What You Get</a> ·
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

- **Your choice of model.** Run one on your own computer, or connect an API.
- **Your data stays with you.** Chats, notes and files are stored on your machine. With a local model, your messages to it stay there too.
- **Fast.** Optimized for local models, with tested settings already filled in for Ajax.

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

## What You Get

<table>
<tr>
<td width="33%" valign="top">
  <img src="assets/branding/feature-cookbook.webp" alt="Cookbook in Odysseus"><br>
  <strong>Cookbook</strong><br>
  See which models your computer can run, then download and start one.
</td>
<td width="33%" valign="top">
  <img src="assets/branding/feature-browser.webp" alt="Browser in Odysseus"><br>
  <strong>Browser</strong><br>
  Browse yourself, or let the AI take over while you watch.
</td>
<td width="33%" valign="top">
  <img src="assets/branding/feature-email.webp" alt="Email in Odysseus"><br>
  <strong>Email</strong><br>
  Let the agent help handle your inbox. It writes the draft, you press send.
</td>
</tr>
<tr>
<td width="33%" valign="top">
  <img src="assets/branding/feature-documents.webp" alt="The agent rewriting a paragraph in the document editor"><br>
  <strong>Document editor</strong><br>
  Ask for a change and watch the AI edit your text, or write it yourself.
</td>
<td width="33%" valign="top">
  <img src="assets/branding/feature-search.webp" alt="A web search through SearXNG in Odysseus"><br>
  <strong>Private search</strong><br>
  Search the web through your own SearXNG. It comes built in, with no account or API key.
</td>
<td width="33%" valign="top">
  <img src="assets/branding/feature-ajax.webp" alt="Ajax"><br>
  <strong>Ajax</strong><br>
  Our own 9B model, trained for Odysseus. Start it from Cookbook. <a href="website/setup.md#run-ajax">How to run Ajax</a>
</td>
</tr>
</table>

### Can my computer run Ajax?

| Your computer | Pick this in Cookbook | What to expect |
|---|---|---|
| NVIDIA card, 24 GB (Linux or WSL2) | GPTQ 4-bit | More room for long chats |
| NVIDIA card, 12 GB or more | GGUF 4-bit | Comfortable |
| NVIDIA card, 8 GB | GGUF 4-bit | Tight, so keep chats short |
| Mac with Apple Silicon, 32 GB or more | MLX 8-bit | Comfortable |
| Mac with Apple Silicon, 16 GB | MLX 4-bit | Works with other apps closed |
| Graphics card under 8 GB, or none | GGUF 4-bit | Works, but slow: a web search can take minutes |

The download is 7 to 12 GB, depending on the version. Longer chats need more memory. All versions are in the [setup guide](website/setup.md#run-ajax).

<details>
<summary><strong>Everything else, if you want it</strong></summary>

- **Chat and agents:** local or API models, with tools, MCP, files, shell, skills and memory.
- **Deep Research:** searches the web, reads the sources and writes a report.
- **Compare:** test models side by side without seeing which is which.
- **Documents:** a writing-first editor with AI edits and suggestions.
- **Photostop:** edit photos with layers and masks, or let AI do the retouching.
- **Notes:** checklists and reminders, with sharing and version history.
- **Calendar and tasks:** CalDAV sync, reminders and scheduled agents.
- **And more:** image gallery, themes, web search, presets and 2FA.

Don't need something? Hide it in **Settings → Appearance**.

</details>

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
