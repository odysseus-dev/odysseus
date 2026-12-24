from pathlib import Path
from types import SimpleNamespace

from routes import personal_routes


def test_personal_upload_folders_belong_to_one_owner_and_stay_under_the_root(tmp_path, monkeypatch):
    monkeypatch.setattr(personal_routes, "UPLOADS_DIR", str(tmp_path))

    folders = [personal_routes._personal_upload_dir_for_owner(owner) for owner in ("alice", "bob", "../carol")]

    assert len(set(folders)) == 3
    assert all(Path(folder).parent == tmp_path for folder in folders)


def test_rename_personal_upload_owner_moves_files_and_rewrites_rag(tmp_path, monkeypatch):
    monkeypatch.setattr(personal_routes, "UPLOADS_DIR", str(tmp_path))

    old_dir = Path(personal_routes._personal_upload_dir_for_owner("alice"))
    old_dir.mkdir()
    old_file = old_dir / "note.txt"
    old_file.write_text("alice private RAG note", encoding="utf-8")

    manager_calls = []
    rag_calls = []
    manager = SimpleNamespace(
        rename_directory=lambda old, new, path_map=None: manager_calls.append((old, new, dict(path_map or {}))),
    )
    rag = SimpleNamespace(
        rename_owner=lambda old, new, path_map=None, path_prefixes=None: rag_calls.append(
            (old, new, dict(path_map or {}), list(path_prefixes or []))
        ) or {"success": True, "updated_count": 1},
    )

    result = personal_routes.rename_personal_upload_owner(
        "alice",
        "alice2",
        personal_docs_manager=manager,
        rag_manager=rag,
    )

    new_dir = Path(personal_routes._personal_upload_dir_for_owner("alice2"))
    new_file = new_dir / "note.txt"
    assert old_file.exists() is False
    assert new_file.read_text(encoding="utf-8") == "alice private RAG note"
    assert result["moved_files"] == 1
    assert manager_calls == [(str(old_dir), str(new_dir), {str(old_file): str(new_file)})]
    assert rag_calls == [
        (
            "alice",
            "alice2",
            {str(old_file): str(new_file)},
            [(str(old_dir), str(new_dir))],
        )
    ]
