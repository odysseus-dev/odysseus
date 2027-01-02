"""The vector index says what the indexed files say now.

Two files can hold the same chunk, and a folder can be added again after its
files changed. Both used to leave the index out of step with the disk.
"""
import os

import pytest

import src.embedding_lanes as lanes
from src.rag_vector import VectorRAG
from tests.helpers.embedding_lanes import FailingEmbedder, FakeChroma, FakeEmbedder, patch_chroma

COLLECTION = "odysseus_rag_fastembed"
CUSTOM = "odysseus_rag_custom"
LEGACY = "odysseus_rag"


@pytest.fixture
def chroma(monkeypatch):
    fake = FakeChroma()
    patch_chroma(monkeypatch, fake)
    monkeypatch.setattr(lanes, "_build_custom_client", lambda: None)
    monkeypatch.setattr(lanes, "_build_fastembed_client", lambda: FakeEmbedder(384, "mini", "local://fastembed"))
    return fake


@pytest.fixture
def rag(chroma, tmp_path):
    return VectorRAG(persist_directory=str(tmp_path / "chroma"))


def _write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _stored(chroma, owner="alice", collection=COLLECTION):
    return sorted(
        (os.path.basename(row["metadata"]["source"]), row["document"])
        for row in chroma.collections[collection].rows.values()
        if row["metadata"].get("owner") == owner
    )


def test_removing_a_folder_keeps_the_same_text_in_another_folder(rag, tmp_path):
    for folder in ("work", "archive"):
        _write(tmp_path / folder / "bread.md", "Bread dough rises for two hours.")
        rag.index_personal_documents(str(tmp_path / folder), owner="alice")

    rag.remove_directory(str(tmp_path / "work"))

    results = rag.search("bread", owner="alice")
    assert [r["metadata"]["source"] for r in results] == [str(tmp_path / "archive" / "bread.md")]


def test_copies_of_one_chunk_take_one_search_result(rag, tmp_path):
    for folder in ("a", "b", "c"):
        _write(tmp_path / "docs" / folder / "bread.md", "Bread dough rises for two hours.")
    _write(tmp_path / "docs" / "hours.md", "The library opens at 10.")
    rag.index_personal_documents(str(tmp_path / "docs"), owner="alice")

    documents = [r["document"] for r in rag.search("bread", k=2, owner="alice")]
    assert sorted(documents) == ["Bread dough rises for two hours.", "The library opens at 10."]


def test_adding_a_folder_again_replaces_changed_and_deleted_files(rag, chroma, tmp_path):
    docs = tmp_path / "docs"
    _write(docs / "hours.md", "The library opens at 9.")
    _write(docs / "soup.md", "Soup keeps for three days.")
    _write(docs / "emptied.md", "Draft.")
    _write(docs / "tea.md", "Tea needs three minutes.")
    rag.index_personal_documents(str(docs), owner="alice")

    _write(docs / "hours.md", "The library opens at 10.")
    (docs / "soup.md").unlink()
    _write(docs / "emptied.md", "")
    rag.index_personal_documents(str(docs), owner="alice")

    assert _stored(chroma) == [
        ("hours.md", "The library opens at 10."),
        ("tea.md", "Tea needs three minutes."),
    ]


def test_a_trailing_separator_still_finds_deleted_files(rag, chroma, tmp_path):
    docs = tmp_path / "docs"
    _write(docs / "soup.md", "Soup keeps for three days.")
    _write(docs / "tea.md", "Tea needs three minutes.")
    rag.index_personal_documents(str(docs), owner="alice")

    (docs / "soup.md").unlink()
    rag.index_personal_documents(f"{docs}{os.sep}", owner="alice")

    assert _stored(chroma) == [("tea.md", "Tea needs three minutes.")]


def test_rows_stored_under_the_earlier_id_are_replaced(rag, chroma, tmp_path):
    source = tmp_path / "docs" / "hours.md"
    _write(source, "The library opens at 10.")
    chroma.collections[COLLECTION].add(
        ids=["doc_from_an_earlier_release"],
        embeddings=[[0.0] * 384],
        documents=["The library opens at 10."],
        metadatas=[{"source": str(source), "owner": "alice"}],
    )

    rag.index_personal_documents(str(tmp_path / "docs"), owner="alice")

    assert _stored(chroma) == [("hours.md", "The library opens at 10.")]


def test_adding_again_leaves_other_owners_and_folders_alone(rag, chroma, tmp_path):
    for folder in ("docs", "docs2"):
        _write(tmp_path / folder / "hours.md", "The library opens at 9.")
        rag.index_personal_documents(str(tmp_path / folder), owner="alice")
    rag.index_personal_documents(str(tmp_path / "docs"), owner="bob")

    _write(tmp_path / "docs" / "hours.md", "The library opens at 10.")
    (tmp_path / "docs2" / "hours.md").unlink()
    rag.index_personal_documents(str(tmp_path / "docs"), owner="alice")

    assert _stored(chroma, "bob") == [("hours.md", "The library opens at 9.")]
    assert _stored(chroma) == [
        ("hours.md", "The library opens at 10."),
        ("hours.md", "The library opens at 9."),
    ]


def test_a_file_that_cannot_be_read_keeps_its_chunks(rag, chroma, tmp_path):
    source = tmp_path / "docs" / "hours.md"
    _write(source, "The library opens at 9.")
    rag.index_personal_documents(str(tmp_path / "docs"), owner="alice")

    source.write_bytes(b"\xff\xfe not utf-8")
    result = rag.index_personal_documents(str(tmp_path / "docs"), owner="alice")

    assert result["failed_count"] == 1
    assert _stored(chroma) == [("hours.md", "The library opens at 9.")]


def test_a_failed_embedding_keeps_the_earlier_chunks(rag, chroma, tmp_path):
    source = tmp_path / "docs" / "hours.md"
    _write(source, "The library opens at 9.")
    rag.index_personal_documents(str(tmp_path / "docs"), owner="alice")

    _write(source, "The library opens at 10.")
    rag._lanes[0].client = FailingEmbedder(384, "mini", "local://fastembed")
    result = rag.index_personal_documents(str(tmp_path / "docs"), owner="alice")

    assert result["failed_count"] == 1
    assert _stored(chroma) == [("hours.md", "The library opens at 9.")]


def _custom_embedder():
    return FakeEmbedder(768, "nomic", "http://embeddings/v1")


@pytest.fixture
def two_lanes(chroma, monkeypatch, tmp_path):
    monkeypatch.setattr(lanes, "_build_custom_client", _custom_embedder)
    rag = VectorRAG(persist_directory=str(tmp_path / "chroma"))
    assert [lane.name for lane in rag._lanes] == ["custom", "fastembed"]
    return rag


@pytest.mark.parametrize("failing, working", [(CUSTOM, COLLECTION), (COLLECTION, CUSTOM)])
def test_a_lane_that_missed_the_new_text_keeps_its_earlier_chunks(two_lanes, chroma, tmp_path, failing, working):
    docs = tmp_path / "docs"
    _write(docs / "hours.md", "The library opens at 9.")
    _write(docs / "soup.md", "Soup keeps for three days.")
    _write(docs / "tea.md", "Tea needs three minutes.")
    two_lanes.index_personal_documents(str(docs), owner="alice")

    _write(docs / "hours.md", "The library opens at 10.")
    (docs / "soup.md").unlink()
    lane = next(lane for lane in two_lanes._lanes if lane.collection_name == failing)
    client, lane.client = lane.client, FailingEmbedder(lane.dimension, lane.model, lane.url)
    two_lanes.index_personal_documents(str(docs), owner="alice")

    tea = ("tea.md", "Tea needs three minutes.")
    new = [("hours.md", "The library opens at 10."), tea]
    assert _stored(chroma, collection=working) == new
    # The deleted file leaves every lane; the changed one waits for its new text.
    assert _stored(chroma, collection=failing) == [("hours.md", "The library opens at 9."), tea]

    lane.client = client
    two_lanes.index_personal_documents(str(docs), owner="alice")
    assert _stored(chroma, collection=failing) == new


def test_a_lane_that_stored_part_of_a_file_keeps_its_earlier_chunks(two_lanes, chroma, tmp_path, monkeypatch):
    source = tmp_path / "docs" / "hours.md"
    monkeypatch.setattr(two_lanes, "_split_into_chunks", lambda text: text.splitlines())
    _write(source, "Opens at 9.\nCloses at 5.")
    two_lanes.index_personal_documents(str(tmp_path / "docs"), owner="alice")

    class FailsOnCloses(FakeEmbedder):
        def encode(self, texts, normalize_embeddings=True):
            if any("Closes" in text for text in texts):
                raise RuntimeError("embedding endpoint rate limited")
            return super().encode(texts, normalize_embeddings)

    _write(source, "Opens at 10.\nCloses at 6.")
    two_lanes._lanes[0].client = FailsOnCloses(768, "nomic", "http://embeddings/v1")
    two_lanes.index_personal_documents(str(tmp_path / "docs"), owner="alice")

    assert [text for _, text in _stored(chroma)] == ["Closes at 6.", "Opens at 10."]
    assert [text for _, text in _stored(chroma, collection=CUSTOM)] == ["Closes at 5.", "Opens at 10.", "Opens at 9."]


def test_a_lane_that_is_offline_keeps_its_earlier_chunks(two_lanes, chroma, tmp_path, monkeypatch):
    source = tmp_path / "docs" / "hours.md"
    _write(source, "The library opens at 9.")
    two_lanes.index_personal_documents(str(tmp_path / "docs"), owner="alice")

    monkeypatch.setattr(lanes, "_build_custom_client", lambda: None)
    rag = VectorRAG(persist_directory=str(tmp_path / "chroma"))
    _write(source, "The library opens at 10.")
    rag.index_personal_documents(str(tmp_path / "docs"), owner="alice")

    assert _stored(chroma) == [("hours.md", "The library opens at 10.")]
    assert _stored(chroma, collection=CUSTOM) == [("hours.md", "The library opens at 9.")]


def test_the_legacy_collection_does_not_bring_replaced_text_back(chroma, tmp_path):
    source = tmp_path / "docs" / "hours.md"
    _write(source, "The library opens at 10.")
    chroma.get_or_create_collection(LEGACY).add(
        ids=["doc_from_an_earlier_release"],
        embeddings=[[0.0] * 384],
        documents=["The library opens at 9."],
        metadatas=[{"source": str(source), "owner": "alice"}],
    )
    rag = VectorRAG(persist_directory=str(tmp_path / "chroma"))
    assert _stored(chroma) == [("hours.md", "The library opens at 9.")]

    rag.index_personal_documents(str(tmp_path / "docs"), owner="alice")
    VectorRAG(persist_directory=str(tmp_path / "chroma"))  # every start copies legacy rows into the lanes

    assert _stored(chroma) == [("hours.md", "The library opens at 10.")]


def test_the_legacy_collection_keeps_text_that_no_lane_replaced(chroma, tmp_path):
    source = tmp_path / "docs" / "hours.md"
    _write(source, "The library opens at 10.")
    chroma.get_or_create_collection(LEGACY).add(
        ids=["doc_from_an_earlier_release"],
        embeddings=[[0.0] * 384],
        documents=["The library opens at 9."],
        metadatas=[{"source": str(source), "owner": "alice"}],
    )
    rag = VectorRAG(persist_directory=str(tmp_path / "chroma"))
    rag._lanes[0].client = FailingEmbedder(384, "mini", "local://fastembed")

    rag.index_personal_documents(str(tmp_path / "docs"), owner="alice")

    assert _stored(chroma, collection=LEGACY) == [("hours.md", "The library opens at 9.")]
