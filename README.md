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

For native installs, Windows, macOS, GPUs, HTTPS and production setups, see the [setup guide](website/setup.md). If something doesn't start, see the [container startup guide](docs/container-startup.md).

`dev` is the default branch and gets changes first. Use [`main`](https://github.com/odysseus-dev/odysseus/tree/main) for the more curated version.

### Run locally (without Docker)

From the cloned `odysseus` directory, use the launcher for your platform:

**Windows** (Python 3.11+):

```powershell
powershell -ExecutionPolicy Bypass -File .\launch-windows.ps1
```

**macOS**:

```bash
./start-macos.sh
```

The launchers create a virtual environment, install dependencies, run setup, and start the server. Open the URL printed in the terminal (Windows defaults to `http://localhost:7000`; macOS defaults to `http://localhost:7860`).

**Manual Linux / macOS** (Python 3.11+):

```bash
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
python setup.py
python -m uvicorn app:app --host 127.0.0.1 --port 7000
```

For the manual path, open `http://localhost:7000`. Use the admin credentials from setup; if setup generates a temporary password, it prints it in the terminal. Cookbook background jobs also require `tmux`, and vector memory/RAG require a reachable ChromaDB server. See the [native setup instructions](website/setup.md#native-linux--macos) and [Windows notes](website/setup.md#native-windows) for platform details.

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
