"""Which folders `/rag remove` may take out of the index.

The path comes from the caller, so it has to be inside the personal documents
folder. The one exception is the caller's own folder of files that earlier
releases let people upload.
"""

import asyncio

import pytest
from fastapi import HTTPException

from routes import personal_routes


@pytest.fixture
def remove(tmp_path, monkeypatch):
    removed = []

    class _Tracker:
        index = []

        def remove_directory(self, directory):
            removed.append(directory)

    monkeypatch.setattr(personal_routes, "PERSONAL_DIR", str(tmp_path / "docs"))
    monkeypatch.setattr(personal_routes, "UPLOADS_DIR", str(tmp_path / "uploads"))
    monkeypatch.setattr(personal_routes, "get_rag_manager", _Tracker)
    for folder in ("docs/work", "uploads/alice", "uploads/bob", "elsewhere"):
        (tmp_path / folder).mkdir(parents=True)
    (tmp_path / "docs" / "link").symlink_to(tmp_path / "elsewhere")

    router = personal_routes.setup_personal_routes(_Tracker(), None, True)
    endpoint = next(route.endpoint for route in router.routes if route.path.endswith("/remove_directory"))

    def run(directory):
        removed.clear()
        asyncio.run(endpoint(directory=str(tmp_path / directory), owner="alice", _admin=None))
        return set(removed)

    return run


@pytest.mark.parametrize("folder", ["docs/work", "uploads/alice"])
def test_a_folder_the_caller_may_remove_leaves_the_list_and_the_index(remove, tmp_path, folder):
    assert remove(folder) == {str(tmp_path / folder)}


@pytest.mark.parametrize("folder", ["uploads/bob", "uploads", "uploads/alice/..", "elsewhere", "docs/../elsewhere", "docs/link"])
def test_any_other_folder_is_refused(remove, folder):
    with pytest.raises(HTTPException) as refused:
        remove(folder)
    assert refused.value.status_code == 403
