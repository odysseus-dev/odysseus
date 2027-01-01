"""Imported skill files stay inside the skill's folder under Windows path rules.

The names are checked as strings, so these run the same on Linux and Windows.
"""
import ntpath
import os

import pytest

from services.memory import skill_importer
from services.memory.skill_importer import (
    ResolvedSource,
    SkillImportError,
    _list_github_dir,
    _safe_relpath,
)
from services.memory.skills import SkillsManager

SKILL_MD = "---\nname: demo\ndescription: A demo skill\n---\n\n# Demo\n"

UNSAFE_NAMES = [
    # Drive letters, absolute and drive-relative, at any depth.
    "C:/outside/file.md",
    "c:file.md",
    "docs/C:/outside/file.md",
    # Backslashes and network paths.
    "docs\\file.md",
    "..\\file.md",
    "\\\\server\\share\\file.md",
    "//server/share/file.md",
    "/file.md",
    # Device names, with an extension, padding or as a folder.
    "NUL",
    "nul.md",
    "docs/con.txt",
    "AUX/file.md",
    "com1.json",
    "LPT9.md",
    "COM\u00b9.md",
    "CONIN$",
    "PRN .md",
    # Named streams.
    "file.md:stream",
    "docs:stream/file.md",
    # Names Windows would shorten, and parent folders.
    "docs./file.md",
    "file.md ",
    ".. /file.md",
    "../file.md",
    "docs/../../file.md",
    # Control characters and empty names.
    "docs/fi\nle.md",
    "docs/fi\x00le.md",
    "",
    "./",
]

SAFE_NAMES = [
    "SKILL.md",
    "skills/pdf/SKILL.md",
    "references/deep/guide.md",
    "scripts/run_all-2.py",
    ".config/settings.json",
    "docs/my notes (v1.2).md",
    "docs/r\u00e9sum\u00e9.md",
    "~notes.md",
    # Only the exact device names are reserved.
    "console.md",
    "auxiliary/null.md",
    "com10.md",
]


def _list_repo(monkeypatch, entries):
    """List a repository root whose GitHub response holds ``entries``."""

    class _Resp:
        url = "https://api.github.com/repos/o/r/contents?ref=main"
        status_code = 200

        def json(self):
            return [
                {
                    "name": name,
                    "type": kind,
                    "download_url": "https://raw.githubusercontent.com/o/r/main/file",
                }
                for name, kind in entries
            ]

    monkeypatch.setattr(skill_importer, "_get_checked", lambda *a, **k: _Resp())
    monkeypatch.setattr(skill_importer, "_fetch_text", lambda url: "x")
    out = {}
    _list_github_dir(ResolvedSource("o", "r", "main", ""), "", out)
    return out


def _files_under(root):
    return sorted(
        os.path.relpath(os.path.join(folder, name), root).replace(os.sep, "/")
        for folder, _dirs, names in os.walk(root)
        for name in names
    )


@pytest.mark.parametrize("name", UNSAFE_NAMES)
def test_unsafe_name_is_refused(name):
    with pytest.raises(SkillImportError, match="unsafe path"):
        _safe_relpath(name)


@pytest.mark.parametrize("name", SAFE_NAMES)
def test_ordinary_name_is_kept_and_stays_inside_on_windows(name):
    safe = _safe_relpath(name)
    assert safe == name
    root = "D:\\data\\skills\\imported\\demo"
    target = ntpath.normpath(ntpath.join(root, safe))
    assert ntpath.commonpath([root, target]) == root


@pytest.mark.parametrize(
    "name", ["C:/outside/file.md", "docs\\file.md", "nul.md", "file.md:stream"]
)
def test_refused_bundle_writes_nothing(tmp_path, name):
    manager = SkillsManager(str(tmp_path / "data"))
    with pytest.raises(SkillImportError, match="unsafe path"):
        manager.import_bundle_from_files({"SKILL.md": SKILL_MD, name: "x"})
    assert os.listdir(manager.skills_root) == []


def test_final_path_is_checked_even_if_the_name_check_misses(tmp_path, monkeypatch):
    monkeypatch.setattr(skill_importer, "_safe_relpath", lambda rel: rel)
    manager = SkillsManager(str(tmp_path / "data"))
    with pytest.raises(SkillImportError, match="unsafe path"):
        manager.import_bundle_from_files(
            {"SKILL.md": SKILL_MD, "../../../outside.md": "x"}
        )
    assert _files_under(tmp_path) == []


def test_skill_named_after_a_device_is_refused(tmp_path):
    manager = SkillsManager(str(tmp_path / "data"))
    with pytest.raises(SkillImportError, match="unsafe path"):
        manager.import_bundle_from_files({"SKILL.md": SKILL_MD.replace("demo", "nul", 1)})
    assert os.listdir(manager.skills_root) == []


def test_ordinary_bundle_keeps_its_layout(tmp_path):
    manager = SkillsManager(str(tmp_path / "data"))
    files = {name: "x" for name in SAFE_NAMES}
    files["SKILL.md"] = files["skills/pdf/SKILL.md"] = SKILL_MD
    entry = manager.import_bundle_from_files(files)
    assert entry["name"] == "demo"
    folder = os.path.join(manager.skills_root, "imported", "demo")
    assert _files_under(folder) == sorted(SAFE_NAMES)


@pytest.mark.parametrize("entry", [("C:", "dir"), ("file.md:stream.md", "file")])
def test_listing_refuses_unsafe_entry(monkeypatch, entry):
    with pytest.raises(SkillImportError, match="unsafe path"):
        _list_repo(monkeypatch, [("SKILL.md", "file"), entry])


def test_listing_ignores_the_name_of_a_file_it_skips(monkeypatch):
    out = _list_repo(monkeypatch, [("SKILL.md", "file"), ("shot 10:30.png", "file")])
    assert out == {"SKILL.md": "x"}
