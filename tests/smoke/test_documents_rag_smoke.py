"""Documents (RAG): a folder of files is chunked, indexed and then listed.

This is the one area whose dependency is not satisfiable from a clean
checkout. Odysseus talks to ChromaDB over HTTP v2 (src/chroma_http.py), so
the ChromaDB *server* is a separate standalone service; without one
reachable, the app returns a deliberate 503 from the add route rather than
indexing into nothing. So the scenario skips with that reason printed in
the table instead of being quietly dropped - a row saying SKIP and why
is the honest report, and it goes green as soon as a vector service is
there.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from src.constants import PERSONAL_DIR

PERSONAL_PATH = "/api/personal"

# Only folders inside the instance's personal documents can be indexed.
FOLDER = Path(PERSONAL_DIR) / "odysseus-smoke-corpus"
FILENAME = "odysseus-smoke-corpus.txt"
CONTENT = (
    "The release smoke suite indexed this file. "
    "It exists so the retrieval path has something deterministic to chunk."
)
# The route's own 503 text when no vector store answers.
UNAVAILABLE_MARKER = "RAG system is not available"


def test_a_folder_is_indexed_and_its_file_listed(client):
    FOLDER.mkdir(parents=True, exist_ok=True)
    corpus = FOLDER / FILENAME
    corpus.write_text(CONTENT, encoding="utf-8")
    try:
        response = client.post(f"{PERSONAL_PATH}/add_directory", json={"directory": str(FOLDER)})
        if response.status_code == 503 and UNAVAILABLE_MARKER in response.text:
            pytest.skip(
                "no vector service reachable, so indexing is unavailable. "
                "Start a standalone ChromaDB v2 server (e.g. `docker compose up -d chromadb` "
                "or set ODYSSEUS_CHROMA_BIN to the standalone Rust CLI) and re-run."
            )
        assert response.status_code == 200, response.text
        body = response.json()
        assert body.get("indexed_count", 0) > 0, f"nothing was indexed: {body}"
        assert body.get("failed_count", 1) == 0, f"a chunk failed to index: {body}"

        listed = client.get(PERSONAL_PATH)
        assert listed.status_code == 200, listed.text
        assert FILENAME in [f.get("name") for f in listed.json().get("files") or []]
    finally:
        client.request("DELETE", f"{PERSONAL_PATH}/remove_directory", params={"directory": str(FOLDER)})
        corpus.unlink(missing_ok=True)
        FOLDER.rmdir()
