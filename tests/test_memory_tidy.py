"""Tidying merges memories. A model that answers badly, or slowly, costs nothing."""
import asyncio
import json
import threading

import pytest

from services.memory.tidy import tidy_memories
from src.memory import MemoryManager, MemoryStoreUnreadable


def _rows(*texts, owner="alex", start=1):
    return [{"id": f"{owner}-{number}", "text": text, "owner": owner, "category": "fact", "source": "user", "uses": 0,
             "timestamp": number}
            for number, text in enumerate(texts, start)]


COFFEE = _rows("User drinks coffee every morning", "User drinks two cups of coffee each morning before work",
               "User lives in Porto")


@pytest.fixture
def manager(tmp_path):
    return MemoryManager(str(tmp_path))


def _tidy(manager, answer, owner="alex"):
    async def ask(messages):
        return answer(messages) if callable(answer) else answer

    return asyncio.run(tidy_memories(manager, None, ask, owner=owner))


@pytest.mark.parametrize("answer", ["", "[]", "{}", "Sorry, I cannot do that.", '{"merges": []}', '{"merges": null}',
                                    '{"merges": [{"keep": 9, "drop": [1, 2, 3]}]}', '{"merges": [{"keep": 1, "drop": []}]}'])
def test_no_answer_of_a_model_deletes_a_memory(manager, answer):
    manager.save(COFFEE)

    result = _tidy(manager, answer)

    assert manager.load_all() == COFFEE
    assert (result["before"], result["after"]) == (3, 3)


def test_a_model_that_fails_leaves_the_obvious_part_done(manager):
    manager.save(COFFEE + _rows("The user lives in Porto.", start=4))

    def fail(_messages):
        raise TimeoutError

    result = _tidy(manager, fail)

    assert result["error"] == "no_answer"
    assert result["after"] == 3


def test_merged_memories_keep_their_text_pin_and_uses(manager):
    rows = [dict(row) for row in COFFEE]
    rows[0].update(pinned=True, uses=3)
    manager.save(rows)
    merge = {"merges": [{"keep": 2, "drop": [1], "text": "User drinks two cups of coffee every morning before work"}]}

    result = _tidy(manager, "<think>1 and 2 overlap</think>\n```json\n" + json.dumps(merge) + "\n```")

    assert (result["before"], result["after"], result["merged"]) == (3, 2, ["alex-1"])
    entry = next(row for row in manager.load_all() if row["id"] == "alex-2")
    assert entry["text"] == "User drinks two cups of coffee every morning before work"
    assert (entry["pinned"], entry["uses"]) == (True, 3)
    assert {item["text"] for item in entry["history"]} == {rows[0]["text"], rows[1]["text"]}


def test_facts_that_share_nothing_are_not_merged(manager):
    manager.save(COFFEE)

    _tidy(manager, '{"merges": [{"keep": 1, "drop": [2, 3]}]}')

    assert "User lives in Porto" in {row["text"] for row in manager.load_all()}


def test_a_model_cannot_add_what_the_memories_do_not_say(manager):
    manager.save(COFFEE)

    _tidy(manager, '{"merges": [{"keep": 2, "drop": [1], "text": "User drinks 9 cups of coffee"}]}')

    assert COFFEE[1]["text"] in {row["text"] for row in manager.load_all()}


def test_what_is_saved_while_the_model_thinks_stays(manager):
    manager.save(COFFEE + _rows("Sam drinks tea", owner="sam"))

    def answer(_messages):
        def meanwhile(entries):
            entries[1]["text"] = "User stopped drinking coffee"
            entries.extend(_rows("User started to learn the cello", start=8) + _rows("Sam has a boat", owner="sam", start=9))
        manager.change(meanwhile)
        return '{"merges": [{"keep": 2, "drop": [1]}]}'

    _tidy(manager, answer)

    assert [row["text"] for row in manager.load_all()] == [
        COFFEE[0]["text"], "User stopped drinking coffee", "User lives in Porto", "Sam drinks tea",
        "User started to learn the cello", "Sam has a boat"]


def test_one_question_never_holds_the_memories_of_two_people(manager):
    manager.save(COFFEE + _rows("Sam drinks coffee every morning", "Sam drinks a cup of coffee each morning", owner="sam"))
    asked = []

    _tidy(manager, lambda messages: asked.append(messages[-1]["content"]) or '{"merges": []}')

    assert asked and not any("Sam" in text for text in asked)


def test_only_related_memories_are_sent_and_a_tidy_list_not_again(manager):
    manager.save(COFFEE)
    asked = []

    def answer(messages):
        asked.append(messages[-1]["content"])
        return '{"merges": []}'

    _tidy(manager, answer)
    assert _tidy(manager, answer)["already_tidy"] is True

    assert len(asked) == 1
    assert "Porto" not in asked[0]


def test_different_numbers_are_different_facts(manager):
    rows = _rows("User has an RTX 3090 in the desktop computer", "User has an RTX 5090 in the desktop computer")
    manager.save(rows)

    _tidy(manager, "no idea")

    assert manager.load_all() == rows


def test_writers_do_not_undo_each_other(tmp_path):
    managers = [MemoryManager(str(tmp_path)) for _ in range(4)]

    def write(manager, name):
        for number in range(15):
            manager.change(lambda entries: entries.append({"id": f"{name}-{number}", "text": "x"}))

    threads = [threading.Thread(target=write, args=item) for item in zip(managers, "abcd")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert len(managers[0].load_all()) == 60


def test_an_unreadable_store_is_never_written(manager):
    with open(manager.memory_file, "w", encoding="utf-8") as handle:
        handle.write('[{"id": "1", "text": "cut')

    with pytest.raises(MemoryStoreUnreadable):
        manager.change(lambda entries: entries.append({"id": "2", "text": "new"}))

    with open(manager.memory_file, encoding="utf-8") as handle:
        assert handle.read() == '[{"id": "1", "text": "cut'


class _Index:
    healthy = True

    def __init__(self, rows):
        self.documents = {row["id"]: row["text"] for row in rows}
        self.touched = []

    def remove(self, key):
        self.touched.append(key)
        del self.documents[key]

    def add(self, key, text):
        self.touched.append(key)
        self.documents[key] = text


@pytest.mark.parametrize("owner", ["alex", "sam"])
@pytest.mark.parametrize("collision", [0, 1])
def test_ambiguous_ids_never_change_either_record_or_index(manager, owner, collision):
    repeat = _rows("User lives in Porto", start=4)
    other = dict(COFFEE[collision], owner=owner, pinned=True, uses=7)
    rows = [*COFFEE, other, *repeat]
    manager.save(rows)
    index = _Index(rows)

    async def ask(messages):
        return '{"merges": [{"keep": 2, "drop": [1]}]}'

    result = asyncio.run(tidy_memories(manager, index, ask, owner="alex"))

    assert result["merged"] == ["alex-3"]
    expected = [*COFFEE[:2], other, *repeat]
    assert manager.load_all() == expected
    assert index.touched == ["alex-3"]
    assert index.documents == {row["id"]: row["text"] for row in expected}


@pytest.mark.parametrize("change", ["owner", "collision", "rewrite"])
def test_recheck_identity_and_index_only_committed_changes(manager, change):
    manager.save(COFFEE)
    index = _Index(COFFEE)
    text = "User drinks two cups of coffee every morning before work"

    async def ask(messages):
        if change == "owner":
            manager.change(lambda rows: rows[0].update(owner="sam"))
        elif change == "collision":
            manager.change(lambda rows: rows.append(dict(rows[0], owner="sam")))
        return json.dumps({"merges": [{"keep": 2, "drop": [1], "text": text}]})

    result = asyncio.run(tidy_memories(manager, index, ask, owner="alex"))
    saved = manager.load_all()
    if change == "rewrite":
        assert result["merged"] == ["alex-1"]
        assert index.touched == ["alex-1", "alex-2"]
        assert saved[0]["text"] == text and saved[1:] == COFFEE[2:]
    else:
        assert result["merged"] == index.touched == []
        assert saved[1:3] == COFFEE[1:]
        assert saved == ([dict(COFFEE[0], owner="sam"), *COFFEE[1:]] if change == "owner"
                         else [*COFFEE, dict(COFFEE[0], owner="sam")])
    assert index.documents == {row["id"]: row["text"] for row in saved}


def test_unfiltered_tidy_still_separates_owners(manager):
    rows = COFFEE + _rows("Sam drinks coffee every morning", "Sam drinks two cups of coffee before work",
                          "User lives in Porto", owner="sam")
    manager.save(rows)
    prompts = []
    _tidy(manager, lambda messages: prompts.append(messages[-1]["content"]) or '{"merges":[]}', owner=None)
    assert manager.load_all() == rows
    assert len(prompts) == 2 and all(("Sam" in prompt) != ("User" in prompt) for prompt in prompts)


@pytest.mark.parametrize("concurrent", ["add", "edit", "remove", "collision"])
def test_a_tidy_cannot_certify_concurrent_changes(manager, concurrent):
    manager.save(COFFEE)

    def answer(_messages):
        def write(rows):
            if concurrent == "add":
                rows.extend(_rows("User lives in Porto", start=4))
            elif concurrent == "edit":
                rows[2]["text"] = "User moved to Lisbon"
            elif concurrent == "remove":
                rows.pop()
            else:
                rows.append(dict(rows[0], owner="sam"))
        manager.change(write)
        return '{"merges": []}'

    result = _tidy(manager, answer)
    assert result.get("incomplete")
    if concurrent == "collision":
        manager.change(lambda rows: rows.pop())
    again = _tidy(manager, '{"merges": []}')
    assert not again.get("already_tidy")
    if concurrent == "add":
        assert again["merged"] == ["alex-3"]
    assert _tidy(manager, "unused")["already_tidy"]


def test_a_tidy_can_cache_its_own_changes_despite_another_owners_write(manager):
    manager.save(COFFEE + _rows("User lives in Porto", start=4))

    def answer(_messages):
        manager.change(lambda rows: rows.extend(_rows("Sam lives in Porto", owner="sam")))
        return '{"merges":[{"keep":2,"drop":[1],"text":"User drinks two cups of coffee every morning"}]}'

    assert _tidy(manager, answer)["merged"] == ["alex-3", "alex-1"]
    assert _tidy(manager, "unused")["already_tidy"]


def test_model_sees_the_survivor_after_an_obvious_merge(manager):
    manager.save([dict(COFFEE[0], uses=3), *COFFEE[1:], dict(COFFEE[0], id="extra", uses=2)])
    result = _tidy(manager, '{"merges":[{"keep":2,"drop":[1]}]}')
    assert result["merged"] == ["extra", "alex-1"]
    assert manager.load_all()[0]["uses"] == 5
    assert _tidy(manager, "unused")["already_tidy"]


@pytest.mark.asyncio
async def test_overlapping_audits_commit_once_and_both_index_lanes_match_disk(tmp_path, monkeypatch):
    from src import embedding_lanes
    from src.memory_vector import MemoryVectorStore
    from tests.helpers.embedding_lanes import FakeChroma, FakeEmbedder, patch_chroma

    chroma = FakeChroma()
    patch_chroma(monkeypatch, chroma)
    monkeypatch.setattr(embedding_lanes, "_build_custom_client", lambda: FakeEmbedder(8, "one", "local://one"))
    monkeypatch.setattr(embedding_lanes, "_build_fastembed_client", lambda: FakeEmbedder(4, "two", "local://two"))
    vector = MemoryVectorStore(str(tmp_path))
    manager = MemoryManager(str(tmp_path))
    rows = COFFEE + _rows("Sam lives in Porto", owner="sam")
    manager.save(rows)
    for row in rows:
        vector.add(row["id"], row["text"])

    ready = asyncio.Barrier(2)
    text = "User drinks two cups of coffee every morning before work"

    async def answer(messages):
        await asyncio.wait_for(ready.wait(), 5)
        return json.dumps({"merges": [{"keep": 2, "drop": [1], "text": text}]})

    results = await asyncio.gather(*(tidy_memories(manager, vector, answer, owner="alex") for _ in range(2)))
    assert sorted(result["merged"] for result in results) == [[], ["alex-1"]]
    assert next(result for result in results if not result["merged"])["incomplete"]
    saved = MemoryManager(str(tmp_path)).load_all()
    assert saved[1:] == rows[2:] and saved[0]["text"] == text
    for lane in ("custom", "fastembed"):
        docs = chroma.collections[f"odysseus_memories_{lane}"].get()
        assert dict(zip(docs["ids"], docs["documents"])) == {row["id"]: row["text"] for row in saved}


def test_an_unreadable_store_is_an_error_and_not_a_tidy_one(manager):
    with open(manager.memory_file, "w", encoding="utf-8") as handle:
        handle.write('[{"id": "1", "text": "cut')
    with pytest.raises(MemoryStoreUnreadable):
        _tidy(manager, "no idea")


def test_what_was_merged_before_the_store_became_unreadable_is_reported(manager):
    manager.save(COFFEE + _rows("User lives in Porto", start=4))

    def answer(_messages):
        with open(manager.memory_file, "w", encoding="utf-8") as handle:
            handle.write("[{")
        return json.dumps({"merges": [{"keep": 2, "drop": [1]}]})

    result = _tidy(manager, answer)
    assert result["incomplete"] and len(result["merged"]) == 1
    assert result["after"] == result["before"] - 1


def test_the_next_audit_makes_up_for_index_updates_that_failed(tmp_path, monkeypatch):
    from src import embedding_lanes
    from src.memory_vector import MemoryVectorStore
    from tests.helpers.embedding_lanes import FakeChroma, FakeEmbedder, patch_chroma

    chroma = FakeChroma()
    patch_chroma(monkeypatch, chroma)
    monkeypatch.setattr(embedding_lanes, "_build_custom_client", lambda: FakeEmbedder(8, "one", "local://one"))
    monkeypatch.setattr(embedding_lanes, "_build_fastembed_client", lambda: FakeEmbedder(4, "two", "local://two"))
    vector, manager = MemoryVectorStore(str(tmp_path)), MemoryManager(str(tmp_path))
    shared = [dict(_rows("Sam sails", owner="sam", start=8)[0], id="twice"),
              dict(_rows("Alex skis", start=9)[0], id="twice")]
    rows = COFFEE + _rows("Sam lives in Porto", owner="sam")
    manager.save(rows + shared)
    for row in rows:
        vector.add(row["id"], row["text"])
    text = "User drinks two cups of coffee every morning before work"

    async def answer(messages):
        return json.dumps({"merges": [{"keep": 2, "drop": [1], "text": text}]})

    def documents(lane):
        held = chroma.collections[f"odysseus_memories_{lane}"].get()
        return dict(zip(held["ids"], held["documents"]))

    with monkeypatch.context() as broken:
        for name in ("add", "remove", "repair"):
            broken.setattr(MemoryVectorStore, name, lambda *args: None)
        assert asyncio.run(tidy_memories(manager, vector, answer, owner="alex"))["merged"] == ["alex-1"]
    assert "alex-1" in documents("custom") and text not in documents("custom").values()

    async def nothing(messages):
        return '{"merges": []}'

    asyncio.run(tidy_memories(manager, vector, nothing, owner="alex"))
    expected = {row["id"]: row["text"] for row in manager.load_all() if row["id"] != "twice"}
    assert documents("custom") == documents("fastembed") == expected
    assert vector.repair(manager.load_all) == 0


class _Lane:
    """One lane that records what is written to it."""
    name = "custom"

    def __init__(self, documents, encode=lambda texts: [[0.0]] * len(texts)):
        self.documents, self.encoded = dict(documents), []
        self.collection, self._encode = self, encode

    def encode(self, texts):
        self.encoded.append(len(texts))
        return self._encode(texts)

    def get(self):
        return {"ids": list(self.documents), "documents": list(self.documents.values())}

    def upsert(self, ids, embeddings, documents, metadatas):
        assert len(ids) == len(embeddings) == len(metadatas)
        self.documents.update(zip(ids, documents))

    def delete(self, ids):
        for key in ids:
            del self.documents[key]


def _store(tmp_path, *lanes):
    from src.memory_vector import MemoryVectorStore

    vector = MemoryVectorStore.__new__(MemoryVectorStore)
    vector._memory_file = tmp_path / "memory.json"
    vector._healthy, vector._lanes = True, list(lanes)
    vector.remove = lambda key: [lane.documents.pop(key, None) for lane in lanes]
    return vector


def test_repair_keeps_what_was_saved_after_the_index_was_listed(tmp_path):
    lane = _Lane({"old": "old", "changed": "before", "deleted": "x"})
    stored = [{"id": "old", "text": "old"}, {"id": "changed", "text": "after"}]

    def load():
        # Saved and indexed by somebody else between the two reads.
        lane.documents["new"] = "new"
        return stored

    assert _store(tmp_path, lane).repair(load) == 2
    assert lane.documents == {"old": "old", "changed": "after", "new": "new"}

    def unreadable():
        raise MemoryStoreUnreadable("cut")

    with pytest.raises(MemoryStoreUnreadable):
        _store(tmp_path, lane).repair(unreadable)
    assert lane.documents == {"old": "old", "changed": "after", "new": "new"}


def test_repair_works_in_batches_and_waits_once_for_a_server_that_is_down(tmp_path):
    def down(texts):
        raise TimeoutError

    rows = [{"id": str(number), "text": f"fact {number}"} for number in range(250)]
    works, broken = _Lane({}), _Lane({"0": "older"}, down)
    assert _store(tmp_path, broken, works).repair(lambda: rows) == 250
    assert works.encoded == [100, 100, 50] and len(works.documents) == 250
    assert broken.encoded == [100] and broken.documents == {"0": "older"}

@pytest.mark.parametrize("delete", [False, True])
def test_repair_does_not_replace_an_edit_or_restore_a_deleted_record(tmp_path, manager, delete):
    manager.save(_rows("intermediate"))
    lane = _Lane({"alex-1": "before", "new": "old"})

    def encode(texts):
        manager.change(lambda rows: rows.clear() if delete else rows[0].update(text="latest"))
        manager.change(lambda rows: rows.append(dict(_rows("new")[0], id="new")))
        lane.documents = {"new": "new"} if delete else {"new": "new", "alex-1": "latest"}
        return [[0.0]]

    lane._encode = encode
    assert _store(tmp_path, lane).repair(manager.load_all_for_update) == 0
    reopened = MemoryManager(str(tmp_path))
    assert lane.documents == {row["id"]: row["text"] for row in reopened.load_all_for_update()}


def test_repair_retries_publication_without_losing_the_previous_vector(tmp_path, manager, monkeypatch):
    manager.save(_rows("new"))
    lane = _Lane({"alex-1": "old"})
    store = _store(tmp_path, lane)
    with monkeypatch.context() as failed:
        def offline(**kwargs):
            raise OSError("offline")
        failed.setattr(lane, "upsert", offline)
        assert store.repair(manager.load_all_for_update) == 0
        assert lane.documents == {"alex-1": "old"}
    assert store.repair(manager.load_all_for_update) == 1
    assert lane.documents == {"alex-1": "new"}


def test_repair_indexes_an_old_row_without_a_time_when_encoding_is_slow(tmp_path, monkeypatch):
    """The time is filled in on each reading, so two readings of an unchanged row can differ."""
    (tmp_path / "memory.json").write_text(json.dumps([{"id": "old", "text": "tea", "owner": "alex"}]))
    manager, lane = MemoryManager(str(tmp_path)), _Lane({})
    clock = [1_700_000_000]
    monkeypatch.setattr("src.memory.time.time", lambda: clock[0])

    def encode(texts):
        clock[0] += 5
        return [[0.0] for _ in texts]

    lane._encode = encode
    assert _store(tmp_path, lane).repair(manager.load_all_for_update) == 1
    assert lane.documents == {"old": "tea"}


def test_repair_leaves_out_an_id_that_became_shared_while_it_encoded(tmp_path, manager):
    manager.save(_rows("tea"))
    lane = _Lane({})

    def encode(texts):
        manager.change(lambda rows: rows.append(dict(rows[0], owner="other")))
        return [[0.0] for _ in texts]

    lane._encode = encode
    assert _store(tmp_path, lane).repair(manager.load_all_for_update) == 0
    assert lane.documents == {}


@pytest.mark.parametrize("change", ["delete", "edit", "collision"])
def test_direct_index_publication_rechecks_store(tmp_path, manager, change):
    from services.memory.remember import index_id

    class Lane(_Lane):
        def get(self, ids=None):
            assert ids is None or ids == ["m"]
            return super().get()

    def encode(texts):
        if texts == ["first"]:
            if change == "delete":
                manager.change(lambda rows: rows.clear())
            elif change == "edit":
                manager.change(lambda rows: rows[0].update(text="latest"))
            else:
                manager.change(lambda rows: rows.append(dict(rows[0], owner="bob")))
            index_id(vector, manager, "m")
        return [[0.0]]

    manager.save([{"id": "m", "text": "first", "owner": "alice"}])
    lanes = Lane({"m": "previous"}, encode), Lane({"m": "previous"})
    vector = _store(tmp_path, *lanes)
    index_id(vector, manager, "m")
    expected = {"m": "latest"} if change == "edit" else {}
    assert [lane.documents for lane in lanes] == [expected, expected]
    if change == "collision":
        lanes[0].documents["m"] = "old"
        vector.repair(manager.load_all_for_update)
        assert not lanes[0].documents


async def test_tidy_handles_legacy_rows_without_timestamp_and_uses_increments(tmp_path, monkeypatch):
    from services.memory import tidy

    (tmp_path / "memory.json").write_text(json.dumps([
        {"id": "old-1", "text": "Alice drinks green tea", "owner": "alex", "category": "pref", "uses": 1},
        {"id": "old-2", "text": "Alice likes green tea", "owner": "alex", "category": "pref", "uses": 0},
    ]))
    manager = MemoryManager(str(tmp_path))
    clock = [1_700_000_000]
    monkeypatch.setattr("src.memory.time.time", lambda: clock[0])

    async def ask(_messages):
        clock[0] += 5
        manager.change(lambda rows: rows[0].__setitem__("uses", 4))
        return json.dumps({"merges": [{"keep": 1, "drop": [2], "text": "Alice drinks green tea"}]})

    vector = _store(tmp_path, _Lane({}))
    result = await tidy.tidy_memories(manager, vector, ask, owner="alex")
    assert not result.get("incomplete")
    assert "error" not in result
    assert result["after"] == 1
    second = await tidy.tidy_memories(manager, vector, ask, owner="alex")
    assert second.get("already_tidy") is True
