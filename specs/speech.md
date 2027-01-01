# Speech

Last updated: dev | 2026-12-31

## Scope

This spec covers text-to-speech (TTS) in:

- app service initialization and route registration in `app.py`;
- `services/tts/tts_service.py`;
- `routes/tts_routes.py`;
- settings defaults/cache in `src/settings.py`;
- settings routes in `routes/auth_routes.py`;
- model endpoint cleanup in `routes/model_routes.py`;
- settings/tool aliases in `src/agent_tools/admin_tools.py`;
- frontend modules `static/js/tts-ai.js`, `static/js/research-tts.js`, `static/app.js`, `static/js/chat.js`, `static/js/chatRenderer.js`, `static/js/slashCommands.js`, `static/js/keyboard-shortcuts.js`, `static/js/settings.js`, `static/js/settings/speech.js`, `static/js/settings/ttsVoices.js`, and `static/index.html`;
- speech-to-text packages in `requirements.txt` and optional local text-to-speech in `requirements-optional.txt`;
- runtime cache path `data/tts_cache/`;
- tests covering speech service toggles, TTS providers (custom, xAI native, OpenRouter GPT Audio, local Kokoro), SSRF outbound checks, speed/cache, settings scrubbing, model endpoint cleanup, read-along highlighting, wave analyser, and voice picker filtering.

## Current Call Sites Include

- chat message read-aloud buttons (with amplitude-reactive wave playback indicator and in-place word read-along highlighting) and streaming TTS queueing;
- research report/story listen buttons via `static/js/research-tts.js`;
- `/tts` slash command playback;
- keyboard shortcut TTS activation;
- admin/settings API writes and `manage_settings` aliases;
- model endpoint deletion cleanup for `endpoint:<id>` speech providers.

## TTS

`services.tts.TTSService` owns text-to-speech provider behavior, speed parsing, cache behavior, and local/provider-specific synthesis. `routes/tts_routes.py` owns `/api/tts/stats`, `/api/tts/synthesize`, and cache clearing. `static/js/tts-ai.js` owns frontend playback, client object-URL caching, browser TTS, queueing, in-place read-along highlighting, Web Audio wave bar analysis, and streaming button state.

Provider runtime:

- `disabled` returns unavailable and avoids provider calls;
- `browser` is client-side only through `speechSynthesis`;
- `local` uses local Kokoro-82M and requires `torch`, `kokoro`, `soundfile`, and CUDA/import availability;
- `endpoint:<id>` resolves a `ModelEndpoint` and posts to `/audio/speech`, except xAI/Grok endpoints, which use the native `/v1/tts` contract, and OpenRouter GPT Audio models, which use `/chat/completions` with `modalities`/`audio` streaming (`pcm16`) and wrap accumulated PCM into WAV;
- `custom` posts to the URL in `tts_endpoint_url` with optional `tts_api_key`, model, voice, and speed. A base URL or a full `/audio/speech` URL is accepted. URLs pointing at xAI (or carrying xAI/Grok hints) use native `/v1/tts`; OpenRouter URLs with `gpt-audio` models use chat-completions audio; all other URLs use the OpenAI-compatible `/audio/speech` contract. This also covers local OpenAI-compatible servers;
- the TTS settings UI lists only speech-capable endpoints/models: OpenAI TTS, xAI, OpenRouter GPT Audio, and custom/local OpenAI-compatible providers. Text-only endpoints such as DeepSeek are omitted, and `google/lyria-*` music models are never treated as speech;
- unknown or non-string `tts_provider` values are treated as unavailable rather than being parsed as endpoint strings.

Route behavior:

- `/api/tts/synthesize` supports binary `audio` responses and JSON `base64` responses;
- binary responses choose WAV or MP3 MIME by audio magic bytes;
- synthesis input is passed to the service as submitted and capped there;
- malformed or nonpositive `tts_speed` falls back to `1.0`;
- provider unavailable returns 503; `TTSError` from custom/endpoint synthesis returns 502 with an actionable message for admins (redacted of the configured key) and a generic message for non-admin members so upstream URLs are not leaked;
- native xAI requests send `text`, `voice_id`, `language`, `output_format`, and a speed clamped to xAI's `0.7`-`1.5` range, and return raw audio bytes from `/v1/tts`.

## Settings, Endpoints, And Cache

Speech providers are global settings under `data/settings.json`, with defaults in `src/settings.py`. TTS uses `tts_enabled`, `tts_provider`, `tts_model`, `tts_voice`, `tts_speed`, `tts_endpoint_url`, `tts_api_key`, and server-managed `tts_api_key_endpoint`. Settings reads are scrubbed for non-admin callers, writes are admin-only, and `manage_settings` can change non-secret speech settings through aliases. `tts_api_key` is secret-shaped, masked by `src/settings_scrub.py`, bound server-side to its canonical `tts_endpoint_url` destination across all `save_settings` writes (requiring a fresh key when changing destination and supporting explicit clearing), and omitted alongside `endpoint_url` from non-admin `GET /api/tts/stats` responses.

`static/js/settings/speech.js` owns TTS settings initialization and provider selectors; the Settings coordinator imports those initializers. The TTS settings card is visible (read-only for non-admin members). It filters the provider/model list to TTS-capable choices (including model names containing `tts` or `audio` such as `xtts_v2`), shows an empty-state hint only after an authoritative admin endpoint fetch returns zero TTS endpoints, keeps local Kokoro selectable with `af_heart` default and preserved custom Kokoro voices, and never auto-saves `tts_provider: "disabled"` on Settings open (keeping any unavailable saved endpoint selectable).

`routes.model_routes` clears `tts_provider` references when a referenced model endpoint is deleted.

TTS cache behavior:

- server cache lives under `data/tts_cache/`;
- cache keys include provider, model, voice, safe speed, and text (custom URLs are part of the provider namespace);
- cache files are stored as MP3 or WAV;
- route stats expose global cache state;
- cache clear is global;
- frontend TTS has a separate object-URL cache.

`ODYSSEUS_TTS_CACHE_MAX_BYTES` bounds server cache growth and is forwarded by all Compose variants. The default is 500 MiB; invalid integers fall back to that default and values at or below zero disable eviction. After a cache write, enforcement scans only `.mp3`/`.wav`, ignores files that disappear or cannot be stated, and when over limit removes oldest-by-mtime entries toward 80% of the ceiling. Sort/stat/unlink failures are logged and do not fail synthesis.

## Security And Provenance

Speech routes rely on app-wide authentication and do not implement route-local admin or scope checks. API tokens are refused, because `src.api_token_capabilities` lists no speech route.

All outbound TTS HTTP requests (custom OpenAI-compatible, native xAI, OpenRouter GPT Audio streaming, and `ModelEndpoint` requests) run through `src/url_safety.py` (`safe_httpx_request` and `SafeSyncTransport`) with `follow_redirects=False` and `trust_env=False`. Non-HTTP(S) schemes, cloud metadata and link-local ranges, multicast/reserved/unspecified addresses, and DNS-rebinding TOCTOU pivots are blocked. Setting `TTS_BLOCK_PRIVATE_IPS=true` or `MODELENDPOINT_BLOCK_PRIVATE_IPS=true` additionally blocks private and loopback addresses.

Endpoint providers send assistant text to configured `ModelEndpoint` or custom URLs with optional bearer keys. Endpoint lookup is by configured endpoint ID and currently does not enforce per-request owner filtering. `ModelEndpoint.api_key` is encrypted at rest and forwarded only process-side.

The provider can read the assistant text that is sent to TTS.

TTS cached audio can contain sensitive assistant text rendered as speech. The cache is global, has no owner partition or TTL, and is served inline/base64 by POST responses without a dedicated generated-file route.

## Degraded Behavior

- Optional local speech packages may be absent.
- Local TTS/Kokoro extras are declared as `kokoro==0.9.4` plus `soundfile` only for Python 3.11-3.12; Python 3.13+ intentionally skips them because Kokoro excludes those runtimes. Even where installed, local Kokoro remains unavailable without a CUDA-capable torch build/GPU.
- External endpoint providers can be offline or misconfigured and may only fail at request time. xAI/Grok endpoints use native `/v1/tts`; OpenRouter GPT Audio models use streaming `/chat/completions`; other providers must implement OpenAI-compatible `/audio/speech` or be reached through a compatible proxy. Failures return a clear HTTP error rather than a fabricated voice.
- Browser `speechSynthesis` can be absent.
- Docker GPU overlays are passthrough-only and do not install speech engines by themselves.

## Testing Coverage

Coverage includes speech service toggles, local Kokoro preservation, custom/xAI/OpenRouter GPT Audio providers, outbound URL safety/SSRF pinning, malformed/non-string TTS provider and speed handling, cache stats plus configured eviction/disable/file filtering/error handling, model routes, settings scrubbing, and frontend voice picker, provider filtering, read-along, think-block stripping, and wave analyser behavior.

Missing coverage includes auth/API-token behavior, endpoint owner isolation, TTS request-size/no-store/cache privacy behavior, and degraded optional dependency paths.

## Current Gaps

- Endpoint speech providers need owner-isolation or explicit global-settings documentation.
- TTS cache needs privacy policy: owner partition, TTL, no-store response headers, or accepted global cache semantics.
