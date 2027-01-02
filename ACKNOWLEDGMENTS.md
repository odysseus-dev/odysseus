# Acknowledgments

Odysseus stands on the shoulders of a lot of open-source work. This file
credits the projects whose code, assets, or designs are included in or
adapted by this repository, and notes their licenses.

If you believe something here is mis-attributed or missing, please open an
issue — it will be corrected promptly.

---

## Adapted / borrowed code

Portions of this project were adapted from other open-source repositories.
Their original authors retain copyright over the adapted portions, under the
licenses noted below.

The sources below are under permissive licenses (MIT / Apache-2.0), which permit
this use as long as their original copyright and license notices are preserved.
The full license texts are kept in [`licenses/`](licenses/).

- **[opencode](https://github.com/anomalyco/opencode)** — open-source AI coding
  agent (originally [opencode-ai/opencode](https://github.com/opencode-ai/opencode),
  archived Sep 2025; now maintained at `anomalyco/opencode`). Copyright © the
  opencode authors. **MIT License.** Adapted for agent-loop / tool-execution
  patterns and UI concepts.
- **[llmfit](https://github.com/AlexsJones/llmfit)** by **Alex Jones** — the
  engine behind the Cookbook's model download / serve / "What Fits?" feature.
  Copyright © Alex Jones. **MIT License.** Adapted in `services/hwfit/`
  (hardware detection, quant-aware fit scoring, model catalog),
  `routes/cookbook_*.py`, `routes/hwfit_routes.py`, `static/js/cookbook*.js`,
  and `scripts/odysseus-cookbook`.
- **[Tongyi DeepResearch](https://github.com/Alibaba-NLP/DeepResearch)** by
  **Alibaba-NLP / Tongyi Lab** — the multi-step deep-research agent pipeline.
  Copyright © Alibaba-NLP / Tongyi Lab. **Apache-2.0.** Adapted for Odysseus's
  Deep Research feature (`services/research/`, `src/research_handler.py`,
  `routes/research_routes.py`, `services/search/`). Full text in
  [`licenses/DeepResearch-Apache-2.0.txt`](licenses/DeepResearch-Apache-2.0.txt).

The WhatsApp feature follows the original by **pewds** in
[#7436](https://github.com/odysseus-dev/odysseus/pull/7436), which set what it does
and how it looks. This version is written again around separate user accounts.

---

## Bundled via Docker Compose

These services are pulled as images by the project's `docker-compose.yml`
and run alongside Odysseus on `docker compose up`. They are not modified —
just composed.

| Service | Image | Purpose | License |
|---|---|---|---|
| [SearXNG](https://github.com/searxng/searxng) | `searxng/searxng:2026.9.25-12f8b6515` (pinned tag; see compose) | Default metasearch backend | AGPL-3.0 |
| [ChromaDB](https://github.com/chroma-core/chroma) | `chromadb/chroma:1.5.9` (pinned digest; see compose) | Vector store for memory / RAG | Apache-2.0 |
| [ntfy](https://github.com/binwiederhier/ntfy) | `binwiederhier/ntfy:v2.32.0` (pinned digest; see compose) | Push notifications (self-hosted reminders) | Apache-2.0 / GPL-2.0 |

## Bundled front-end libraries

Vendored in `static/lib/` and served directly:

| Library | Purpose | License |
|---|---|---|
| [highlight.js](https://github.com/highlightjs/highlight.js) v11.9.0 | Code syntax highlighting | BSD-3-Clause ([full notice](licenses/highlightjs-BSD-3-Clause.txt)) |
| [SheetJS / xlsx](https://github.com/SheetJS/sheetjs) v0.20.3 (`xlsx.full.min.js`) | Spreadsheet (`.xlsx`) read/write | Apache-2.0 ([full notice](licenses/SheetJS-Apache-2.0.txt)) |
| [docx](https://github.com/dolanmiu/docx) v8.5.0 (`docx.umd.min.js`) | Generate `.docx` documents | MIT and bundled permissive notices ([full notices](licenses/docx-8.5.0-NOTICES.txt)) |
| [mammoth.js](https://github.com/mwilliamson/mammoth.js) v1.8.0 | Convert `.docx` → HTML | BSD-2-Clause and bundled permissive notices ([full notices](licenses/mammoth-1.8.0-NOTICES.txt)) |
| [KaTeX](https://github.com/KaTeX/KaTeX) v0.16.22 (`katex/katex.min.{js,css}` + `katex/fonts/*.woff2`) | Math typesetting | MIT ([`licenses/KaTeX-MIT-LICENSE.txt`](licenses/KaTeX-MIT-LICENSE.txt)) |
| [Mermaid](https://github.com/mermaid-js/mermaid) v11.16.1 (`mermaid.min.js`) | Diagrams from text | MIT ([`licenses/Mermaid-MIT-LICENSE.txt`](licenses/Mermaid-MIT-LICENSE.txt)) |
| [DOMPurify](https://github.com/cure53/DOMPurify) v3.5.1 (`dompurify/purify.es.mjs`) | HTML sanitization | Apache-2.0 OR MPL-2.0 (used under Apache-2.0; [`licenses/DOMPurify-Apache-2.0.txt`](licenses/DOMPurify-Apache-2.0.txt)) |

KaTeX and Mermaid are loaded on first use by `static/js/markdown.js` rather than
from `index.html`, so a session that renders no math and no diagram never fetches
either. Only the `.woff2` KaTeX fonts are shipped, matching `static/fonts/`; the
`.woff` and `.ttf` variants its stylesheet also lists are never requested by a
browser that supports `woff2`. The bundles are the published npm artifacts,
unmodified — `.gitattributes` turns the whitespace check off for `static/lib/`
so they can stay byte-identical to upstream.

Exact artifact hashes, upstream archive members, local filename mappings and
notice sources are recorded in [THIRD_PARTY_PROVENANCE.json](THIRD_PARTY_PROVENANCE.json).
SheetJS copyright and attribution are preserved in its full distribution license;
highlight.js attribution is Copyright 2006 Ivan Sagalaev.
Browser printing supplies the client Print / save PDF flow. 2FA QR images are
generated by the Python qrcode dependency listed below.

## Front-end libraries loaded at runtime (CDN)

Referenced from `cdn.jsdelivr.net` / `cdnjs.cloudflare.com` at runtime — not vendored:

| Library | Purpose | License |
|---|---|---|
| [Pyodide](https://github.com/pyodide/pyodide) 0.27.5 | In-browser Python runtime | MPL-2.0 |
| [PDFObject](https://github.com/pipwerks/PDFObject) 2.1.1 | Inline PDF embedding | MIT |

## Fonts

Bundled in `static/fonts/`:

| Font | License | Author |
|---|---|---|
| [Fira Code](https://github.com/tonsky/FiraCode) 6.2 | SIL Open Font License 1.1 ([full notice](licenses/FiraCode-OFL-1.1.txt)) | Nikita Prokopov & contributors |
| [Inter](https://github.com/rsms/inter) 4.1 (hinted WOFF2) | SIL Open Font License 1.1 ([full notice](licenses/Inter-OFL-1.1.txt)) | Rasmus Andersson |
| [OpenDyslexic](https://opendyslexic.org/) (`fonts/OpenDyslexic-{Regular,Bold}.woff2`) | SIL Open Font License 1.1 ([`licenses/OpenDyslexic-OFL.txt`](licenses/OpenDyslexic-OFL.txt)) | Abbie Gonzalez |
| [Bebas Neue](https://github.com/dharmatype/Bebas-Neue) | SIL Open Font License 1.1 ([full notice](licenses/BebasNeue-OFL-1.1.txt)) | Ryoichi Tsunekawa (Dharma Type) |
| [Bungee](https://github.com/djrrb/Bungee) | SIL Open Font License 1.1 ([full notice](licenses/Bungee-OFL-1.1.txt)) | David Jonathan Ross |
| [Fraunces](https://github.com/undercasetype/Fraunces) | SIL Open Font License 1.1 ([full notice](licenses/Fraunces-OFL-1.1.txt)) | Undercase Type, Phaedra Charles, Flavia Zimbardi |
| [Instrument Serif](https://github.com/Instrument/instrument-serif) | SIL Open Font License 1.1 ([full notice](licenses/InstrumentSerif-OFL-1.1.txt)) | Rodrigo Fuenzalida, Jordan Egstad |
| [Lobster](https://github.com/impallari/The-Lobster-Font) (complete [Google Fonts](https://github.com/google/fonts) file, compressed to WOFF2) | SIL Open Font License 1.1 ([full notice](licenses/Lobster-OFL-1.1.txt)) | Impallari Type |
| [Playfair Display](https://github.com/clauseggers/Playfair-Display) (complete [Google Fonts](https://github.com/google/fonts) file, compressed to WOFF2) | SIL Open Font License 1.1 ([full notice](licenses/PlayfairDisplay-OFL-1.1.txt)) | Claus Eggers Sørensen |
| [Roboto](https://github.com/googlefonts/roboto-classic) | SIL Open Font License 1.1 ([full notice](licenses/Roboto-OFL-1.1.txt)) | Christian Robertson, ParaType, Font Bureau |
| [Roboto Mono](https://github.com/googlefonts/robotomono) | SIL Open Font License 1.1 ([full notice](licenses/RobotoMono-OFL-1.1.txt)) | Christian Robertson |
| [Space Grotesk](https://github.com/floriankarsten/space-grotesk) | SIL Open Font License 1.1 ([full notice](licenses/SpaceGrotesk-OFL-1.1.txt)) | Florian Karsten |
| [Syne](https://gitlab.com/bonjour-monde/fonderie/syne-typeface) | SIL Open Font License 1.1 ([full notice](licenses/Syne-OFL-1.1.txt)) | Bonjour Monde, Lucas Descroix, George Triantafyllakos |

## WhatsApp bridge (npm)

Installed from `whatsapp_bridge/package-lock.json`, not vendored:

| Package | License |
|---|---|
| [Baileys](https://github.com/WhiskeySockets/Baileys) 7.3.1 (`@whiskeysockets/baileys`, with `baileys-core` and `protococktail`) | MIT |
| [libsignal](https://github.com/WhiskeySockets/Baileys) 7.0.1 | MIT |

Their own dependencies are under MIT, BSD-3-Clause, Apache-2.0, ISC, 0BSD and
BlueOak-1.0.0. Baileys is an unofficial library and is not affiliated with WhatsApp.

## Python dependencies

Core (`requirements.txt`) and optional (`requirements-optional.txt`):

| Package | License |
|---|---|
| FastAPI | MIT |
| Uvicorn | BSD-3-Clause |
| python-multipart | Apache-2.0 |
| python-dotenv | BSD-3-Clause |
| HTTPX | BSD-3-Clause |
| Pydantic / pydantic-settings | MIT |
| SQLAlchemy | MIT |
| pypdf | BSD-3-Clause |
| BeautifulSoup4 | MIT |
| charset-normalizer | MIT |
| NumPy | BSD-3-Clause |
| fastembed | Apache-2.0 |
| youtube-transcript-api | MIT |
| markdown | BSD-3-Clause |
| icalendar | BSD-2-Clause |
| caldav | GPL-3.0-or-later OR Apache-2.0 (dual; used under Apache-2.0) |
| cryptography | Apache-2.0 / BSD-3-Clause |
| bcrypt | Apache-2.0 |
| MCP (Model Context Protocol SDK) | MIT |
| pyotp | MIT |
| qrcode\[pil] | BSD-3-Clause |
| croniter | MIT |
| pytest / pytest-asyncio | MIT / Apache-2.0 |
| ddgs | MIT |
| aiohttp | Apache-2.0 AND MIT |
| certifi | MPL-2.0 |
| httpcore | BSD-3-Clause |
| pypdfium2 | BSD-3-Clause / Apache-2.0, plus the licenses of the bundled PDFium and its dependencies |
| Pillow | MIT-CMU |
| pdfplumber | MIT |
| soupsieve | MIT |
| grpcio | Apache-2.0 |
| yt-dlp | Unlicense |
| nh3 | MIT |
| python-dateutil | BSD-3-Clause |
| psycopg2-binary | LGPL-3.0-or-later with OpenSSL exception |
| python-docx | MIT |
| matplotlib | Matplotlib license (BSD-compatible) |
| rapidocr | Apache-2.0 |
| onnxruntime | MIT |
| faster-whisper | MIT |
| av / PyAV | BSD-3-Clause (the binary wheels also bundle FFmpeg, under its own licenses) |
| kokoro (optional) | Apache-2.0 |
| soundfile (optional) | BSD-3-Clause |
| psd-tools | MIT |
| markitdown (Office/EPUB text extraction) | MIT |
| **PyMuPDF** *(optional — form-filling only)* | **AGPL-3.0** — see note below |

## Companion services (interoperated with, not bundled)

Odysseus talks to these over the network/API. They are **not** distributed
with this project; their licenses do not bind this codebase, but they deserve
credit:

- [Ollama](https://github.com/ollama/ollama) — local model serving (MIT)
- [Radicale](https://github.com/Kozea/Radicale) — CardDAV/CalDAV server (GPL-3.0)
- [Dovecot](https://www.dovecot.org/) — IMAP server
- [isync / mbsync](https://isync.sourceforge.io/) — IMAP mailbox sync (GPL-2.0)
- [tmux](https://github.com/tmux/tmux) — terminal multiplexer; Cookbook shells out to it on Linux/macOS for background model downloads and serves (ISC)
- [OpenSSH](https://www.openssh.com/) (`ssh`, `ssh-keygen`, `ssh-copy-id`) — Cookbook shells out to it to manage remote model servers and provision keys (BSD-style permissive)
- [FFmpeg](https://ffmpeg.org/) (`ffmpeg`, `ffprobe`) - video/audio processing tool installed by the Docker image (`Dockerfile`), Windows launcher (`launch-windows.ps1`, via `Gyan.FFmpeg` on winget), and macOS launcher (`start-macos.sh`, via Homebrew), and invoked as a subprocess by `src/agent_tools/media_tools.py` and `routes/live_browser/live_browser_routes.py` (upstream core is LGPL-2.1-or-later, upgrading to GPL-2.0-or-later or GPL-3.0-or-later when built with optional GPL components; the distributed Debian, `Gyan.FFmpeg`, and Homebrew builds installed here are GPL-2.0-or-later / GPL-3.0-or-later)
- Model/API providers: Anthropic, OpenAI, Google (Gemini), DuckDuckGo

---

### License-compatibility notes (for the repo's own LICENSE choice)

Odysseus is licensed under **AGPL-3.0-or-later** (see [`LICENSE`](LICENSE)).
The third-party components credited here keep their own licenses.

- **PDF text extraction** now uses **`pypdf`** (BSD-3-Clause) and **encoding
  detection** uses **`charset-normalizer`** (MIT). chardet (LGPL-2.1) has been
  removed entirely.
- **PyMuPDF (AGPL-3.0)** is no longer a core dependency. It is **optional** and
  used *only* by the PDF form-filling feature (`src/pdf_forms.py` and the form
  endpoints in `routes/document_routes.py`), lazy-imported and listed in
  `requirements-optional.txt`. Odysseus runs without it. If you install it,
  PyMuPDF's own AGPL-3.0 terms apply to it, including the network clause. A
  commercial PyMuPDF license from Artifex covers PyMuPDF only; it does not
  change the AGPL-3.0-or-later license of Odysseus.
- **`caldav`** (Python lib) is **dual-licensed GPL-3.0-or-later OR Apache-2.0**.
  Odysseus uses it under **Apache-2.0**, which is compatible with AGPL-3.0.
- **`dompurify`** (vendored frontend library) is **dual-licensed MPL-2.0 OR Apache-2.0**.
  Odysseus uses it under **Apache-2.0**, which is compatible with AGPL-3.0.
- **`markitdown`** (Microsoft) is **MIT** and is a core dependency for Office/EPUB text
  extraction (`src/markitdown_runtime.py`), lazy-imported for startup speed. The cloud
  `az-doc-intel` extra is deliberately **not** installed, keeping extraction fully local.
- **`FFmpeg`** upstream is **LGPL-2.1-or-later** by default, or **GPL-2.0-or-later** /
  **GPL-3.0-or-later** when configured with `--enable-gpl` (and `--enable-version3` for
  GPL-3.0-or-later). The Docker image (`ffmpeg` Debian package), Windows (`Gyan.FFmpeg` via
  `winget`, GPL-3.0), and macOS (`ffmpeg` via Homebrew, GPL-3.0-or-later) installers provide
  GPL builds. Odysseus invokes `ffmpeg` and `ffprobe` as external CLI subprocesses
  (`src/agent_tools/media_tools.py` and `routes/live_browser/live_browser_routes.py`), and all of these licenses are compatible with
  Odysseus's AGPL-3.0-or-later license.

---

## Thanks to

- Friends, for helping me debug.
