"""
memory_vector.py

ChromaDB-backed vector store for memory entries.
Shares the EmbeddingClient with RAG to save memory.
Stores pre-computed embeddings (ChromaDB does not manage embedding).
"""

import logging
from typing import Any, Dict, List, Optional

from src.embedding_lanes import (
    LANE_CUSTOM,
    LANE_FASTEMBED,
    build_embedding_lanes,
    collection_name,
    dedupe_results,
    lane_count,
    migrate_legacy_collection,
)

logger = logging.getLogger(__name__)


class MemoryVectorStore:
    """Vector index over memory entries for semantic retrieval."""

    COLLECTION_NAME = "odysseus_memories"
    supports_metadata = True

    def __init__(self, data_dir: str, embedding_model=None):
        self._model = embedding_model
        self._collection = None
        self._lanes = []
        self._healthy = False

        self._initialize()

    def _initialize(self):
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
            logger.info(
                "MemoryVectorStore ready (lanes=%s entries=%s)",
                [lane.name for lane in self._lanes],
                self.count(),
            )

        except Exception as e:
            logger.error(f"MemoryVectorStore init failed: {e}")

    @property
    def healthy(self) -> bool:
        return self._healthy

    def _embed(self, texts: List[str]) -> List[List[float]]:
        if not self._lanes:
            return []
        return self._lanes[0].encode(texts)

    def count(self) -> int:
        """Return the number of stored vectors."""
        if not self._healthy:
            return 0
        return lane_count(self._lanes)

    def _collections_for_delete(self):
        collections = []
        seen = set()

        def add(collection) -> None:
            if collection is None:
                return
            key = getattr(collection, "name", None) or id(collection)
            if key in seen:
                return
            seen.add(key)
            collections.append(collection)

        for lane in self._lanes:
            add(lane.collection)

        try:
            from src.chroma_client import get_chroma_client

            client = get_chroma_client()
            for lane_name in (LANE_CUSTOM, LANE_FASTEMBED):
                try:
                    add(client.get_collection(collection_name(self.COLLECTION_NAME, lane_name)))
                except Exception:
                    pass
        except Exception:
            pass

        return collections

    @staticmethod
    def _clean_metadata(metadata: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Chroma metadata must be scalar and non-null."""
        cleaned: Dict[str, Any] = {"source": "memory"}
        for key, value in (metadata or {}).items():
            if value is None or value == "":
                continue
            if isinstance(value, (str, int, float, bool)):
                cleaned[key] = value
        return cleaned

    def add(self, memory_id: str, text: str, metadata: Optional[Dict[str, Any]] = None):
        """Insert or refresh a memory entry, preserving unchanged embeddings."""
        if not self._healthy:
            return
        meta = self._clean_metadata(metadata)
        for lane in self._lanes:
            try:
                existing = lane.collection.get(ids=[memory_id], include=["documents", "metadatas"])
                if (
                    existing["ids"]
                    and existing["documents"] == [text]
                    and existing.get("metadatas") == [meta]
                ):
                    continue
                lane.collection.add(
                    ids=[memory_id],
                    embeddings=lane.encode([text]),
                    documents=[text],
                    metadatas=[meta],
                )
            except Exception as e:
                logger.warning("memory add failed in %s lane for %s: %s", lane.name, memory_id, e)

    def remove(self, memory_id: str):
        """Remove a memory entry. O(1) — no rebuild needed."""
        if not self._healthy:
            return
        for collection in self._collections_for_delete():
            try:
                collection.delete(ids=[memory_id])
            except Exception as e:
                logger.warning(f"memory remove {memory_id}: {e}")

    def search(self, query: str, k: int = 8) -> List[Dict]:
        """Search for the most relevant memory IDs by semantic similarity.
        Returns list of {"memory_id": str, "score": float}.

        ChromaDB cosine distance = 1 - cosine_similarity.
        We convert back: similarity = 1.0 - distance.
        """
        if not self._healthy or self.count() == 0:
            return []

        out = []
        lane_priority = {LANE_CUSTOM: 0, LANE_FASTEMBED: 1}
        for lane in self._lanes:
            try:
                if lane.count() == 0:
                    continue
                results = lane.collection.query(
                    query_embeddings=lane.encode([query]),
                    n_results=min(k, lane.count()),
                    include=["distances"],
                )
                for idx, mid in enumerate(results["ids"][0]):
                    distance = results["distances"][0][idx]
                    out.append({
                        "memory_id": mid,
                        "score": round(1.0 - distance, 4),
                        "embedding_lane": lane.name,
                    })
            except Exception as e:
                logger.warning("memory search failed in %s lane: %s", lane.name, e)
        out.sort(key=lambda row: (-row["score"], lane_priority.get(row["embedding_lane"], 99)))
        return dedupe_results(out, id_key="memory_id", limit=k)

    def find_similar(self, text: str, threshold: float = 0.92) -> Optional[str]:
        """Check if a near-duplicate exists. Returns memory_id if found, else None."""
        if not self._healthy or self.count() == 0:
            return None

        for lane in self._lanes:
            try:
                if lane.count() == 0:
                    continue
                results = lane.collection.query(
                    query_embeddings=lane.encode([text]),
                    n_results=1,
                    include=["distances"],
                )
                if results["ids"][0]:
                    distance = results["distances"][0][0]
                    similarity = 1.0 - distance
                    if similarity >= threshold:
                        return results["ids"][0][0]
            except Exception as e:
                logger.warning("memory similarity search failed in %s lane: %s", lane.name, e)
        return None

    def clear(self):
        """Delete all indexed memories without dropping collection handles.

        Admin wipes and reconciliations can run while the app still holds a
        MemoryVectorStore, so deleting the Chroma collection would leave that
        store pointing at a dead handle. Delete rows in place instead.
        """
        if not self._healthy:
            return
        for collection in self._collections_for_delete():
            try:
                ids = collection.get().get("ids", [])
                for i in range(0, len(ids), 500):
                    collection.delete(ids=ids[i:i + 500])
            except Exception as e:
                logger.warning("memory clear failed for %s: %s", getattr(collection, "name", collection), e)

    @classmethod
    def _metadata_for_entry(cls, mem: Dict) -> Dict[str, Any]:
        return cls._clean_metadata({
            "owner": mem.get("owner"),
            "kind": mem.get("kind") or mem.get("category"),
            "status": mem.get("status"),
            "timestamp": mem.get("timestamp"),
            "session_id": mem.get("session_id") or mem.get("source_session_id"),
        })

    def reconcile(self, memories: List[Dict]):
        """Make the index match ``memories`` without replacing collections.

        In-place clear + re-add keeps handles held by the running app valid,
        which ``rebuild`` cannot do because it deletes Chroma collections.
        """
        if not self._healthy:
            return
        self.clear()
        entries = [
            mem for mem in memories
            if isinstance(mem, dict) and mem.get("id") and str(mem.get("text", "")).strip()
        ]
        if not entries:
            logger.info("MemoryVectorStore reconciled with 0 entries")
            return
        for i in range(0, len(entries), 100):
            batch = entries[i:i + 100]
            ids = [mem["id"] for mem in batch]
            texts = [str(mem["text"]).strip() for mem in batch]
            metas = [self._metadata_for_entry(mem) for mem in batch]
            failed_lanes = set()
            for lane in self._lanes:
                if lane.name in failed_lanes:
                    continue
                try:
                    lane.collection.add(
                        ids=ids,
                        embeddings=lane.encode(texts),
                        documents=texts,
                        metadatas=metas,
                    )
                except Exception as e:
                    failed_lanes.add(lane.name)
                    logger.warning("memory reconcile failed in %s lane: %s", lane.name, e)
        logger.info("MemoryVectorStore reconciled with %d entries", len(entries))

    def rebuild(self, memories: List[Dict]):
        """Rebuild the entire index from a list of memory entries.
        Each entry must have 'id' and 'text' keys."""
        if not self._healthy:
            return

        from src.chroma_client import get_chroma_client

        client = get_chroma_client()
        lane_names = [
            self.COLLECTION_NAME,
            collection_name(self.COLLECTION_NAME, LANE_CUSTOM),
            collection_name(self.COLLECTION_NAME, LANE_FASTEMBED),
        ]
        for name in lane_names:
            try:
                client.delete_collection(name)
            except Exception:
                pass
        # Explicit rebuilds must start from the supplied memory list, so clear
        # legacy unsuffixed collections too.
        self._lanes = build_embedding_lanes(self.COLLECTION_NAME)
        self._collection = next(
            (lane.collection for lane in self._lanes if lane.name == LANE_FASTEMBED),
            self._lanes[0].collection if self._lanes else None,
        )

        texts = []
        ids = []
        metadatas = []
        for mem in memories:
            text = mem.get("text", "").strip()
            mid = mem.get("id", "")
            if text and mid:
                texts.append(text)
                ids.append(mid)
                metadatas.append(self._metadata_for_entry(mem))

        if texts:
            # Batch in chunks of 100 to avoid oversized requests
            failed_lanes = set()
            for i in range(0, len(texts), 100):
                batch_texts = texts[i:i + 100]
                batch_ids = ids[i:i + 100]
                batch_metadatas = metadatas[i:i + 100]
                for lane in self._lanes:
                    if lane.name in failed_lanes:
                        continue
                    try:
                        lane.collection.add(
                            ids=batch_ids,
                            embeddings=lane.encode(batch_texts),
                            documents=batch_texts,
                            metadatas=batch_metadatas,
                        )
                    except Exception as e:
                        failed_lanes.add(lane.name)
                        logger.warning("memory rebuild failed in %s lane: %s", lane.name, e)

        logger.info(f"MemoryVectorStore rebuilt with {len(ids)} entries across {len(self._lanes)} lanes")

    def get_stats(self) -> Dict:
        return {
            "healthy": self.healthy,
            "count": self.count(),
            "lanes": [lane.stats() for lane in self._lanes],
        }
