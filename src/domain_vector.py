"""
domain_vector.py

ChromaDB-backed domain alias index for fast navigational lookups.
"""

from __future__ import annotations

import hashlib
import logging
import re
import threading
import time
from typing import Any, Dict, Iterable, List, Optional, Tuple
from urllib.parse import urlsplit

from services.search.url_guard import clean_public_http_url
from src.embedding_lanes import (
    LANE_CUSTOM,
    LANE_FASTEMBED,
    build_embedding_lanes,
    dedupe_results,
    lane_count,
    migrate_legacy_collection,
)

logger = logging.getLogger(__name__)

COLLECTION_NAME = "odysseus_domains"
MIN_MATCH_SCORE = 0.45

_SEED_DOMAINS: Tuple[Tuple[str, str, str, Tuple[str, ...]], ...] = (
    ("Google", "https://www.google.com/", "Google", ("google search", "search google", "google.com")),
    ("Google Maps", "https://www.google.com/maps", "Google Maps", ("maps", "google maps", "map directions", "directions")),
    ("Gmail", "https://mail.google.com/", "Gmail", ("gmail", "google mail", "gmail login")),
    ("Google Drive", "https://drive.google.com/", "Google Drive", ("google drive", "drive", "gdrive")),
    ("Google Docs", "https://docs.google.com/", "Google Docs", ("google docs", "docs", "google documents")),
    ("Google Calendar", "https://calendar.google.com/", "Google Calendar", ("google calendar", "calendar")),
    ("YouTube", "https://www.youtube.com/", "YouTube", ("youtube", "yt", "youtube.com")),
    ("GitHub", "https://github.com/", "GitHub", ("github", "github.com", "git hub")),
    ("GitLab", "https://gitlab.com/", "GitLab", ("gitlab", "git lab")),
    ("Stack Overflow", "https://stackoverflow.com/", "Stack Overflow", ("stack overflow", "stackoverflow", "stackexchange")),
    ("Reddit", "https://www.reddit.com/", "Reddit", ("reddit", "r/", "reddit.com")),
    ("X", "https://x.com/", "X", ("x", "twitter", "x.com", "tweets")),
    ("Facebook", "https://www.facebook.com/", "Facebook", ("facebook", "fb", "facebook.com")),
    ("Instagram", "https://www.instagram.com/", "Instagram", ("instagram", "insta", "ig")),
    ("LinkedIn", "https://www.linkedin.com/", "LinkedIn", ("linkedin", "linked in")),
    ("Wikipedia", "https://www.wikipedia.org/", "Wikipedia", ("wikipedia", "wiki", "encyclopedia")),
    ("Amazon", "https://www.amazon.com/", "Amazon", ("amazon", "amazon.com", "amazon shopping")),
    ("eBay", "https://www.ebay.com/", "eBay", ("ebay", "e bay")),
    ("Netflix", "https://www.netflix.com/", "Netflix", ("netflix", "netflix.com")),
    ("Spotify", "https://open.spotify.com/", "Spotify", ("spotify", "spotify music")),
    ("Discord", "https://discord.com/", "Discord", ("discord", "discord.com")),
    ("Slack", "https://slack.com/", "Slack", ("slack", "slack.com")),
    ("Notion", "https://www.notion.so/", "Notion", ("notion", "notion.so")),
    ("OpenAI", "https://openai.com/", "OpenAI", ("openai", "open ai", "openai.com")),
    ("ChatGPT", "https://chatgpt.com/", "ChatGPT", ("chatgpt", "chat gpt", "openai chat")),
    ("Claude", "https://claude.ai/", "Claude", ("claude", "claude ai", "anthropic claude")),
    ("Anthropic", "https://www.anthropic.com/", "Anthropic", ("anthropic", "anthropic.com")),
    ("Grok", "https://grok.com/", "Grok", ("grok", "grok ai", "xai grok")),
    ("Hugging Face", "https://huggingface.co/", "Hugging Face", ("huggingface", "hugging face", "hf")),
    ("PyPI", "https://pypi.org/", "PyPI", ("pypi", "python packages", "pip packages")),
    ("npm", "https://www.npmjs.com/", "npm", ("npm", "node packages", "npmjs")),
    ("Docker Hub", "https://hub.docker.com/", "Docker Hub", ("docker hub", "dockerhub", "docker images")),
    ("Cloudflare", "https://www.cloudflare.com/", "Cloudflare", ("cloudflare", "cloudflare.com")),
    ("Microsoft", "https://www.microsoft.com/", "Microsoft", ("microsoft", "msft", "microsoft.com")),
    ("Outlook", "https://outlook.live.com/", "Outlook", ("outlook", "hotmail", "outlook mail")),
    ("Microsoft 365", "https://www.office.com/", "Microsoft 365", ("office", "microsoft office", "office 365")),
    ("Apple", "https://www.apple.com/", "Apple", ("apple", "apple.com")),
    ("iCloud", "https://www.icloud.com/", "iCloud", ("icloud", "apple cloud")),
    ("Bing", "https://www.bing.com/", "Bing", ("bing", "bing search")),
    ("DuckDuckGo", "https://duckduckgo.com/", "DuckDuckGo", ("duckduckgo", "duck duck go", "ddg")),
    ("Yahoo", "https://www.yahoo.com/", "Yahoo", ("yahoo", "yahoo.com")),
    ("The New York Times", "https://www.nytimes.com/", "The New York Times", ("new york times", "nytimes", "nyt")),
    ("BBC", "https://www.bbc.com/", "BBC", ("bbc", "bbc news")),
    ("CNN", "https://www.cnn.com/", "CNN", ("cnn", "cnn news")),
    ("Reuters", "https://www.reuters.com/", "Reuters", ("reuters", "reuters news")),
    ("Hacker News", "https://news.ycombinator.com/", "Hacker News", ("hacker news", "hackernews", "hn")),
    ("arXiv", "https://arxiv.org/", "arXiv", ("arxiv", "arxiv.org", "papers")),
    ("Medium", "https://medium.com/", "Medium", ("medium", "medium.com")),
    ("Twitch", "https://www.twitch.tv/", "Twitch", ("twitch", "twitch.tv")),
    ("PayPal", "https://www.paypal.com/", "PayPal", ("paypal", "pay pal")),
    ("Stripe", "https://stripe.com/", "Stripe", ("stripe", "stripe.com")),
    ("Vercel", "https://vercel.com/", "Vercel", ("vercel", "vercel.com")),
    ("Netlify", "https://www.netlify.com/", "Netlify", ("netlify", "netlify.com")),
    ("DigitalOcean", "https://www.digitalocean.com/", "DigitalOcean", ("digitalocean", "digital ocean")),
    ("Dropbox", "https://www.dropbox.com/", "Dropbox", ("dropbox", "drop box")),
    ("OneDrive", "https://onedrive.live.com/", "OneDrive", ("onedrive", "one drive")),
    ("Zoom", "https://zoom.us/", "Zoom", ("zoom", "zoom meeting")),
    ("Trello", "https://trello.com/", "Trello", ("trello", "trello.com")),
    ("Asana", "https://asana.com/", "Asana", ("asana", "asana.com")),
    ("Figma", "https://www.figma.com/", "Figma", ("figma", "figma.com")),
    ("Canva", "https://www.canva.com/", "Canva", ("canva", "canva.com")),
    ("Pinterest", "https://www.pinterest.com/", "Pinterest", ("pinterest", "pinterest.com")),
    ("WhatsApp", "https://www.whatsapp.com/", "WhatsApp", ("whatsapp", "whats app")),
    ("Telegram", "https://telegram.org/", "Telegram", ("telegram", "telegram messenger")),
    ("Weather", "https://weather.com/", "weather", ("weather", "weather forecast", "forecast")),
)


def _normalize(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "").strip().lower())


def _slug(value: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "_", _normalize(value)).strip("_")
    return slug or hashlib.sha1(_normalize(value).encode("utf-8")).hexdigest()[:12]


def _safe_url(value: Any, *, resolve_dns: bool = False) -> str:
    return clean_public_http_url(value, resolve_dns=resolve_dns)


def _host(value: str) -> str:
    try:
        return (urlsplit(value).hostname or "").replace("www.", "").lower()
    except Exception:
        return ""


def _seed_rows() -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    for name, url, query, aliases in _SEED_DOMAINS:
        slug = _slug(name)
        seen = set()
        for idx, alias in enumerate((name, *aliases)):
            alias = str(alias or "").strip()
            key = _normalize(alias)
            if not alias or key in seen:
                continue
            seen.add(key)
            rows.append({
                "id": f"seed:{slug}:{idx}",
                "document": f"{name} — {alias}",
                "metadata": {
                    "name": name,
                    "url": url,
                    "query": query,
                    "source": "seed",
                },
            })
    return rows


class DomainVectorStore:
    """Semantic index of site names, aliases, and canonical destinations."""

    COLLECTION_NAME = COLLECTION_NAME
    MIN_MATCH_SCORE = MIN_MATCH_SCORE

    def __init__(self, data_dir: Optional[str] = None, embedding_model=None):
        self._model = embedding_model
        self._collection = None
        self._lanes = []
        self._healthy = False
        self._initialize()

    def _initialize(self) -> None:
        try:
            self._lanes = build_embedding_lanes(self.COLLECTION_NAME)
            if not self._lanes:
                raise RuntimeError("No embedding lanes available")

            self._healthy = True
            self._collection = next(
                (lane.collection for lane in self._lanes if lane.name == LANE_FASTEMBED),
                self._lanes[0].collection,
            )
            migrate_legacy_collection(self.COLLECTION_NAME, self._lanes)
            self._seed()
            logger.info(
                "DomainVectorStore ready (lanes=%s entries=%s)",
                [lane.name for lane in self._lanes],
                self.count(),
            )
        except Exception as e:
            self._healthy = False
            logger.warning("DomainVectorStore unavailable: %s", e)

    @property
    def healthy(self) -> bool:
        return self._healthy

    def count(self) -> int:
        if not self._healthy:
            return 0
        return lane_count(self._lanes)

    def _upsert_rows(self, rows: Iterable[Dict[str, Any]]) -> int:
        pending_rows = list(rows)
        if not pending_rows:
            return 0

        written = 0
        for lane in self._lanes:
            try:
                existing = lane.collection.get(
                    ids=[row["id"] for row in pending_rows],
                    include=["documents", "metadatas"],
                )
            except Exception:
                existing = {"ids": [], "documents": [], "metadatas": []}
            existing_ids = list(existing.get("ids") or [])
            existing_docs = list(existing.get("documents") or [])
            existing_metas = list(existing.get("metadatas") or [])
            current = {
                row_id: (
                    existing_docs[idx] if idx < len(existing_docs) else None,
                    existing_metas[idx] if idx < len(existing_metas) else None,
                )
                for idx, row_id in enumerate(existing_ids)
            }
            changed = [
                row for row in pending_rows
                if current.get(row["id"]) != (row["document"], row["metadata"])
            ]
            if not changed:
                continue
            try:
                lane.collection.upsert(
                    ids=[row["id"] for row in changed],
                    documents=[row["document"] for row in changed],
                    embeddings=lane.encode([row["document"] for row in changed]),
                    metadatas=[row["metadata"] for row in changed],
                )
                written += len(changed)
            except Exception as e:
                logger.warning("Domain index write failed in %s lane: %s", lane.name, e)
        return written

    def _seed(self) -> None:
        rows = _seed_rows()
        seed_ids = {row["id"] for row in rows}
        for lane in self._lanes:
            try:
                existing = lane.collection.get(where={"source": "seed"})
                stale = [row_id for row_id in (existing.get("ids") or []) if row_id not in seed_ids]
                if stale:
                    lane.collection.delete(ids=stale)
            except Exception as e:
                logger.debug("Domain seed prune skipped in %s lane: %s", lane.name, e)
        self._upsert_rows(rows)

    def _search_rows(
        self,
        query: str,
        k: int,
        min_score: float,
        *,
        owner: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        if not self._healthy or not _normalize(query):
            return []

        owner_key = str(owner or "").strip().lower()
        where_filter: Dict[str, Any] = (
            {
                "$or": [
                    {"source": "seed"},
                    {"$and": [{"source": "learned"}, {"owner": owner_key}]},
                ]
            }
            if owner_key
            else {"source": "seed"}
        )
        rows: List[Dict[str, Any]] = []
        priority = {LANE_CUSTOM: 0, LANE_FASTEMBED: 1}
        for lane in self._lanes:
            try:
                count = lane.count()
                if count == 0:
                    continue
                results = lane.collection.query(
                    query_embeddings=lane.encode([query]),
                    n_results=min(max(k * 4, k), count),
                    where=where_filter,
                    include=["distances", "documents", "metadatas"],
                )
            except Exception as e:
                logger.warning("Domain lookup failed in %s lane: %s", lane.name, e)
                continue

            ids = (results.get("ids") or [[]])[0]
            distances = (results.get("distances") or [[]])[0]
            documents = (results.get("documents") or [[]])[0]
            metadatas = (results.get("metadatas") or [[]])[0]
            for idx, row_id in enumerate(ids):
                try:
                    score = round(1.0 - float(distances[idx]), 4)
                except Exception:
                    continue
                if score < min_score:
                    continue
                metadata = metadatas[idx] if idx < len(metadatas) and metadatas[idx] else {}
                source = str(metadata.get("source") or "seed")
                if source != "seed":
                    row_owner = str(metadata.get("owner") or "").strip().lower()
                    if not owner_key or not row_owner or row_owner != owner_key:
                        continue
                url = _safe_url(metadata.get("url"), resolve_dns=False)
                if not url:
                    continue
                rows.append({
                    "id": row_id,
                    "name": str(metadata.get("name") or _host(url) or url).strip(),
                    "url": url,
                    "query": str(metadata.get("query") or metadata.get("name") or "").strip(),
                    "document": documents[idx] if idx < len(documents) else "",
                    "source": source,
                    "score": score,
                    "embedding_lane": lane.name,
                    "priority": priority.get(lane.name, 99),
                })

        rows.sort(key=lambda row: (-row["score"], 0 if row["source"] == "seed" else 1, row["priority"], row["name"]))
        return dedupe_results(rows, id_key="url", limit=k)

    def search(
        self,
        query: str,
        k: int = 5,
        min_score: float = 0.0,
        *,
        owner: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        return self._search_rows(query, max(1, k), max(0.0, min_score), owner=owner)

    def lookup(
        self,
        query: str,
        min_score: Optional[float] = None,
        *,
        owner: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        threshold = self.MIN_MATCH_SCORE if min_score is None else min_score
        rows = self._search_rows(query, 2, threshold, owner=owner)
        return rows[0] if rows else None

    def remember(
        self,
        query: str,
        url: str,
        title: str = "",
        *,
        owner: Optional[str] = None,
    ) -> bool:
        owner_key = str(owner or "").strip().lower()
        if not owner_key:
            return False
        target = _safe_url(url, resolve_dns=True)
        original = str(query or "").strip()
        normalized = _normalize(original)
        if not self._healthy or not target or not normalized:
            return False
        host = _host(target)
        name = str(title or "").strip() or host or target
        row_id = "learn:" + hashlib.sha256(f"{owner_key}\0{normalized}".encode("utf-8")).hexdigest()[:20]
        return bool(self._upsert_rows([{
            "id": row_id,
            "document": f"{name} — {original}",
            "metadata": {
                "name": name,
                "url": target,
                "query": original,
                "source": "learned",
                "owner": owner_key,
            },
        }]))

    def delete_owner(self, owner: str) -> int:
        owner_key = str(owner or "").strip().lower()
        if not owner_key:
            return 0
        if not self._healthy:
            raise RuntimeError("DomainVectorStore is not healthy")
        deleted = 0
        for lane in self._lanes:
            existing = lane.collection.get(
                where={"source": "learned"},
                include=["metadatas"],
            )
            ids = list(existing.get("ids") or [])
            metadatas = list(existing.get("metadatas") or [])
            matching = [
                row_id
                for idx, row_id in enumerate(ids)
                if str(((metadatas[idx] if idx < len(metadatas) else None) or {}).get("owner") or "").strip().lower() == owner_key
            ]
            if matching:
                lane.collection.delete(ids=matching)
                deleted += len(matching)
        return deleted

    def rename_owner(self, old_owner: str, new_owner: str) -> int:
        old_key = str(old_owner or "").strip().lower()
        new_key = str(new_owner or "").strip().lower()
        if not old_key or not new_key or old_key == new_key:
            return 0
        if not self._healthy:
            raise RuntimeError("DomainVectorStore is not healthy")
        renamed = 0
        for lane in self._lanes:
            existing = lane.collection.get(
                where={"source": "learned"},
                include=["documents", "metadatas"],
            )
            ids = list(existing.get("ids") or [])
            documents = list(existing.get("documents") or [])
            metadatas = list(existing.get("metadatas") or [])
            new_ids: List[str] = []
            new_docs: List[str] = []
            new_metas: List[Dict[str, Any]] = []
            old_ids: List[str] = []
            for idx, row_id in enumerate(ids):
                meta = dict((metadatas[idx] if idx < len(metadatas) else None) or {})
                if str(meta.get("owner") or "").strip().lower() != old_key:
                    continue
                doc = str(documents[idx] if idx < len(documents) and documents[idx] is not None else "")
                query_key = _normalize(meta.get("query") or doc)
                meta["owner"] = new_key
                new_id = "learn:" + hashlib.sha256(f"{new_key}\0{query_key}".encode("utf-8")).hexdigest()[:20]
                old_ids.append(row_id)
                new_ids.append(new_id)
                new_docs.append(doc)
                new_metas.append(meta)
            if not new_ids:
                continue
            lane.collection.upsert(
                ids=new_ids,
                documents=new_docs,
                embeddings=lane.encode(new_docs),
                metadatas=new_metas,
            )
            new_id_set = set(new_ids)
            stale_ids = [oid for oid in old_ids if oid not in new_id_set]
            if stale_ids:
                lane.collection.delete(ids=stale_ids)
            renamed += len(new_ids)
        return renamed

    def get_stats(self) -> Dict[str, Any]:
        return {
            "healthy": self.healthy,
            "count": self.count(),
            "lanes": [lane.stats() for lane in self._lanes],
        }


_instance: Optional[DomainVectorStore] = None
_last_attempt = 0.0
_RETRY_INTERVAL = 30.0
_lock = threading.Lock()


def get_domain_vector_store() -> Optional[DomainVectorStore]:
    global _instance, _last_attempt

    if _instance is not None:
        return _instance

    now = time.monotonic()
    with _lock:
        if _instance is not None:
            return _instance
        if now - _last_attempt < _RETRY_INTERVAL:
            return None
        _last_attempt = now
        store = DomainVectorStore()
        if store.healthy:
            _instance = store
            return store
        logger.warning("DomainVectorStore created but not healthy; will retry later")
        return None


def reset_domain_vector_store() -> None:
    global _instance, _last_attempt
    with _lock:
        _instance = None
        _last_attempt = 0.0
