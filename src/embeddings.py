"""
embeddings.py

Embedding clients for RAG and memory vector search.

Priority order:
  1. HTTP API (Ollama / vLLM / llama.cpp) — set EMBEDDING_URL in .env
  2. Local fastembed (ONNX, ~50MB) — zero config fallback

Set EMBEDDING_URL in .env, e.g.:
  EMBEDDING_URL=http://localhost:11434/v1/embeddings   (ollama)
  EMBEDDING_URL=http://localhost:8000/v1/embeddings    (vllm / llama.cpp)
"""

import os

from src.constants import FASTEMBED_CACHE_DIR, EMBEDDING_ENDPOINT_FILE

# Windows: force HuggingFace/fastembed to COPY model files rather than symlink
# them. On a network-share/UNC cache dir Windows can't follow HF's symlinks
# ([WinError 1463] "symbolic link cannot be followed"), so ONNX fails to load the
# model and semantic memory dies. huggingface_hub reads this flag at import time,
# so it must be set before huggingface_hub is first imported — hence module-top.
# (app.py sets the same guard for the server entrypoint.)
if os.name == "nt":
    os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS", "1")
    os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")

import logging
import threading
import numpy as np
import httpx
from typing import List, Optional

from src.runtime_paths import get_app_root
from src.url_safety import SafeSyncTransport, embedding_block_private, validate_outbound_url

logger = logging.getLogger(__name__)

_DEFAULT_MODEL = "all-minilm:l6-v2"
_DEFAULT_FASTEMBED_MODEL = "sentence-transformers/all-MiniLM-L6-v2"


def embedding_model(model: str | None = None) -> str:
    return model or os.getenv("EMBEDDING_MODEL", _DEFAULT_MODEL)


def _environment_embedding_url() -> str:
    return os.getenv("EMBEDDING_URL") or f"http://{os.getenv('LLM_HOST', 'localhost')}:11434/v1/embeddings"


def _origin(url: str) -> tuple[str, str, int | None]:
    parsed = httpx.URL(url)
    return parsed.scheme, parsed.host, parsed.port


class EmbeddingClient:
    """Drop-in replacement for SentenceTransformer.encode() using an HTTP API."""

    def __init__(self, url: Optional[str] = None, model: Optional[str] = None, api_key: Optional[str] = None):
        block_private = embedding_block_private()
        environment_url = _environment_embedding_url()
        self.url = validate_outbound_url(url or environment_url, block_private=block_private)
        self.model = embedding_model(model)
        self.api_key = api_key
        explicit_environment_url = os.getenv("EMBEDDING_URL")
        if (api_key is None and explicit_environment_url
                and _origin(self.url) == _origin(explicit_environment_url)):
            self.api_key = os.getenv("EMBEDDING_API_KEY")
        self._dim: Optional[int] = None
        # Short connect timeout so a DOWN embedding endpoint (e.g. Ollama not
        # running on :11434) fast-fails to the local FastEmbed fallback instead
        # of stalling startup ~30s per probe. Read stays generous for a real
        # endpoint (embedding a short string returns in well under a second).
        # Match the endpoint probe: pin each new connection, preserve verified
        # CA selection, and never let an ambient proxy resolve the destination.
        self._client = httpx.Client(
            transport=SafeSyncTransport(block_private=block_private),
            trust_env=False,
            follow_redirects=False,
            timeout=httpx.Timeout(connect=3.0, read=10.0, write=5.0, pool=3.0),
        )
        self._batch_size = max(1, int(os.getenv("EMBEDDING_BATCH_SIZE", "8")))
        self._max_chars = max(200, int(os.getenv("EMBEDDING_MAX_CHARS", "900")))

    def get_sentence_embedding_dimension(self) -> int:
        """Probe the endpoint for embedding dimension if not yet known."""
        if self._dim is not None:
            return self._dim
        # Embed a single word to discover the dimension
        vec = self.encode(["hello"])
        self._dim = vec.shape[1]
        logger.info(f"Embedding dimension: {self._dim} (model={self.model})")
        return self._dim

    def encode(
        self, texts: List[str], normalize_embeddings: bool = True
    ) -> np.ndarray:
        """Encode texts via the API. Returns (N, dim) float32 array."""
        if not texts:
            return np.array([], dtype="float32")

        all_vecs = []
        for i in range(0, len(texts), self._batch_size):
            batch = texts[i : i + self._batch_size]
            all_vecs.extend(self._embed_batch(batch))

        vecs = np.array(all_vecs, dtype="float32")

        if normalize_embeddings and vecs.size > 0:
            norms = np.linalg.norm(vecs, axis=1, keepdims=True)
            norms = np.where(norms == 0, 1, norms)
            vecs = vecs / norms

        if self._dim is None and vecs.size > 0:
            self._dim = vecs.shape[1]

        return vecs

    def _embed_batch(self, batch: List[str]) -> List[List[float]]:
        try:
            return self._post_embeddings(batch)
        except httpx.HTTPStatusError as e:
            status = e.response.status_code if e.response is not None else None
            if status != 400:
                raise
            if len(batch) > 1:
                vecs = []
                for text in batch:
                    vecs.extend(self._embed_batch([text]))
                return vecs
            text = batch[0]
            trimmed = text[: self._max_chars]
            if trimmed != text:
                logger.warning(
                    "Embedding input exceeded endpoint context; retrying with %d chars",
                    len(trimmed),
                )
                return self._post_embeddings([trimmed])
            raise

    def _post_embeddings(self, batch: List[str]) -> List[List[float]]:
        resp = self._client.post(
            self.url,
            headers={"Authorization": f"Bearer {self.api_key}"} if self.api_key else {},
            json={"input": batch, "model": self.model},
        )
        resp.raise_for_status()
        data = resp.json()

        # OpenAI format: {"data": [{"embedding": [...], "index": 0}, ...]}
        embeddings = data.get("data", [])
        embeddings.sort(key=lambda e: e.get("index", 0))
        return [emb["embedding"] for emb in embeddings]


class FastEmbedClient:
    """Local embedding client using fastembed (ONNX). No external service needed."""

    def __init__(self, model: Optional[str] = None):
        try:
            from fastembed import TextEmbedding
        except ImportError as e:
            raise RuntimeError(
                "Local fastembed is not installed. Either install it "
                "(pip install fastembed) or point the app at a remote "
                "embeddings server."
            ) from e

        self.model = model or os.getenv("FASTEMBED_MODEL", _DEFAULT_FASTEMBED_MODEL)
        # Persistent cache under data/ so the model survives reboots and so
        # the download lands exactly where the admin panel's _is_downloaded()
        # check looks (both default to this same path).
        cache_dir = FASTEMBED_CACHE_DIR
        os.makedirs(cache_dir, exist_ok=True)
        # Windows self-heal: the HuggingFace-hub cache stores model files as
        # symlinks (snapshots/<rev>/model.onnx -> ../../blobs/<hash>). On a
        # network-share / UNC data dir Windows refuses to follow them
        # ([WinError 1463] "symbolic link cannot be followed because its type is
        # disabled"), and a cache copied between machines can carry dead symlinks
        # too. Either way fastembed tries to load a broken symlink and fails
        # *without* re-downloading, leaving semantic memory degraded. Detect a
        # broken-symlink model in the cache and drop the contaminated hub dir so
        # fastembed re-fetches (it falls back to its CDN tarball of real files,
        # which load fine). Best-effort; only ever removes a verifiably dead link.
        if os.name == "nt":
            try:
                import glob, shutil
                for _onnx in glob.glob(os.path.join(cache_dir, "**", "*.onnx"), recursive=True):
                    if os.path.islink(_onnx) and not os.path.exists(_onnx):
                        _root = _onnx
                        while os.path.basename(_root) and not os.path.basename(_root).startswith("models--"):
                            _parent = os.path.dirname(_root)
                            if _parent == _root:
                                break
                            _root = _parent
                        if os.path.basename(_root).startswith("models--"):
                            logger.warning(
                                "Embedding cache has a broken symlink (%s); clearing %s "
                                "so fastembed re-downloads real files", _onnx, _root,
                            )
                            shutil.rmtree(_root, ignore_errors=True)
            except Exception as _e:
                logger.debug("embedding cache symlink-heal skipped: %s", _e)
        # On the CPU: this model stays loaded in the web process, and a GPU
        # context would hold graphics memory that a served model needs.
        kwargs = {"model_name": self.model, "cache_dir": cache_dir, "cuda": False}
        # Isolated evaluation and worker fleets can run many Odysseus
        # processes on one host.  FastEmbed otherwise lets ONNX Runtime size
        # a thread pool from the whole machine for every process, which can
        # create hundreds of threads per worker and starve inference.  Keep
        # the existing default for normal installs, but allow operators to
        # bound that pool explicitly.
        raw_threads = os.getenv("FASTEMBED_THREADS", "").strip()
        if raw_threads:
            try:
                threads = int(raw_threads)
            except ValueError as exc:
                raise ValueError("FASTEMBED_THREADS must be an integer") from exc
            if not 1 <= threads <= 256:
                raise ValueError("FASTEMBED_THREADS must be between 1 and 256")
            kwargs["threads"] = threads
        self._embedding = TextEmbedding(**kwargs)
        self.threads = kwargs.get("threads")
        self._dim: Optional[int] = None
        self.url = "local://fastembed"
        logger.info(f"FastEmbed loaded model={self.model}")

    def get_sentence_embedding_dimension(self) -> int:
        if self._dim is not None:
            return self._dim
        vec = self.encode(["hello"])
        self._dim = vec.shape[1]
        logger.info(f"Embedding dimension: {self._dim} (model={self.model})")
        return self._dim

    def encode(
        self, texts: List[str], normalize_embeddings: bool = True
    ) -> np.ndarray:
        """Encode texts locally. Returns (N, dim) float32 array."""
        if not texts:
            return np.array([], dtype="float32")

        vecs = np.array(list(self._embedding.embed(texts)), dtype="float32")

        if normalize_embeddings and vecs.size > 0:
            norms = np.linalg.norm(vecs, axis=1, keepdims=True)
            norms = np.where(norms == 0, 1, norms)
            vecs = vecs / norms

        if self._dim is None and vecs.size > 0:
            self._dim = vecs.shape[1]

        return vecs


_shared_fastembed_lock = threading.Lock()
_shared_fastembed = None  # (key, client)


def get_shared_fastembed_client():
    """Return the process-wide FastEmbed client, loading it once.

    ONNX Runtime keeps a private copy of the weights per session, so a client
    per embedding lane multiplies the model's memory use. Changing the model or
    thread settings replaces the client; a failed load is not remembered.
    """
    global _shared_fastembed
    key = (FastEmbedClient, os.getenv("FASTEMBED_MODEL"), os.getenv("FASTEMBED_THREADS"))
    with _shared_fastembed_lock:
        if _shared_fastembed is None or _shared_fastembed[0] != key:
            _shared_fastembed = (key, FastEmbedClient())
        return _shared_fastembed[1]


def fastembed_resident_info() -> dict:
    """What this process is carrying, for the admin Embedding panel.

    The duplication in #6510 was only visible by grepping app.log for
    "FastEmbed loaded model"; this makes it a number. One client is kept.
    """
    with _shared_fastembed_lock:
        client = _shared_fastembed[1] if _shared_fastembed else None
        return {
            "clients": 1 if client else 0,
            "model": getattr(client, "model", None),
            "threads": getattr(client, "threads", None),
            "cache_size": 1,
        }


def _load_persisted_endpoint() -> dict:
    """Load the custom embedding endpoint saved from the admin panel."""
    from core.optional_json import read_optional_json
    data = read_optional_json(EMBEDDING_ENDPOINT_FILE, store="embedding")
    return data if data.get("url") else {}


def configured_embedding_endpoint() -> dict:
    """Resolve the selected endpoint and its own credential together."""
    saved = _load_persisted_endpoint()
    if saved:
        from src.secret_storage import decrypt

        encrypted = saved.get("api_key")
        return {
            "url": saved["url"],
            "model": embedding_model(saved.get("model")),
            "api_key": decrypt(encrypted) if encrypted else "",
        }
    url = os.environ.get("EMBEDDING_URL", "")
    return {
        "url": url,
        "model": embedding_model(),
        "api_key": os.environ.get("EMBEDDING_API_KEY", "") if url else "",
    }


_http_embed_down = False  # process-level latch: skip re-probing a dead endpoint


def reset_http_embed_state():
    """Clear the 'HTTP embedding endpoint is down' latch so the next
    get_embedding_client() re-probes. Call this when the embedding endpoint
    setting changes (e.g. the user starts Ollama and saves the endpoint) —
    otherwise a latch tripped at startup would keep us on FastEmbed for the
    whole process even after the endpoint comes back."""
    global _http_embed_down
    _http_embed_down = False


def get_embedding_client():
    """Factory: try HTTP API first, fall back to local fastembed."""
    global _http_embed_down

    endpoint = configured_embedding_endpoint()
    # Try the HTTP embedding API — unless we already found it down this process
    # (avoids paying the connect timeout again on every RAG/memory/tool probe).
    if not _http_embed_down:
        try:
            client = EmbeddingClient(**endpoint) if endpoint["url"] else EmbeddingClient()
            client.get_sentence_embedding_dimension()  # health check
            logger.info(f"Using HTTP embedding API: {client.url} model={client.model}")
            return client
        except Exception as e:
            _http_embed_down = True
            logger.warning(f"HTTP embedding API unavailable ({e}); using local FastEmbed for the rest of this process")

    # Fall back to local fastembed
    try:
        client = get_shared_fastembed_client()
        client.get_sentence_embedding_dimension()
        logger.info(f"Using local FastEmbed: model={client.model}")
        return client
    except ImportError:
        logger.error("fastembed not installed — run: pip install fastembed")
    except Exception as e:
        logger.error(f"FastEmbed init failed: {e}")

    return None
