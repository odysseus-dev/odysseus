"""Skill URL importer — GitHub path parsing."""
import ipaddress

import pytest

from services.memory.skill_importer import (
    ResolvedSource,
    SkillImportError,
    _assert_github_url,
    _fetch_bytes,
    _list_github_dir,
    parse_skill_source,
)


def _allow_fetch(monkeypatch):
    monkeypatch.setattr(
        "services.memory.skill_importer._resolve_and_check_url",
        lambda url: [ipaddress.ip_address("93.184.216.34")],
    )


def test_parse_github_blob_skill_md():
    src = parse_skill_source(
        "https://github.com/anthropics/skills/blob/main/skills/pdf/SKILL.md"
    )
    assert src.owner == "anthropics"
    assert src.repo == "skills"
    assert src.ref == "main"
    assert src.path.endswith("skills/pdf/SKILL.md")


def test_parse_github_tree_directory():
    src = parse_skill_source(
        "https://github.com/example/my-skills/tree/develop/caveman-skill"
    )
    assert src.owner == "example"
    assert src.repo == "my-skills"
    assert src.ref == "develop"
    assert src.path == "caveman-skill"


def test_parse_raw_github():
    src = parse_skill_source(
        "https://raw.githubusercontent.com/o/r/main/path/SKILL.md"
    )
    assert src.owner == "o"
    assert src.repo == "r"
    assert src.ref == "main"
    assert src.path == "path/SKILL.md"


def test_rejects_non_github():
    with pytest.raises(SkillImportError):
        parse_skill_source("https://example.com/skill.md")


def test_fetch_bytes_rejects_cross_host_redirect(monkeypatch):
    class _Resp:
        url = "https://evil.example/secret"
        status_code = 200
        content = b"x"

        def raise_for_status(self):
            return None

    class _Client:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, url, headers=None):
            return _Resp()

    monkeypatch.setattr("services.memory.skill_importer.httpx.Client", _Client)
    _allow_fetch(monkeypatch)
    with pytest.raises(SkillImportError, match="redirect target"):
        _fetch_bytes("https://raw.githubusercontent.com/o/r/main/SKILL.md")


def test_assert_github_url_allows_api_host():
    _assert_github_url(
        "https://api.github.com/repos/o/r/contents?ref=main",
        context="redirect target",
    )


def test_list_github_dir_accepts_api_github_response(monkeypatch):
    monkeypatch.setattr(
        "services.memory.skill_importer._fetch_text",
        lambda url: "# skill\n",
    )
    _allow_fetch(monkeypatch)

    class _Resp:
        url = "https://api.github.com/repos/o/r/contents?ref=main"
        status_code = 200

        def raise_for_status(self):
            return None

        def json(self):
            return [{
                "name": "SKILL.md",
                "type": "file",
                "download_url": "https://raw.githubusercontent.com/o/r/main/SKILL.md",
            }]

    class _Client:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, url, headers=None):
            return _Resp()

    monkeypatch.setattr("services.memory.skill_importer.httpx.Client", _Client)

    out = {}
    src = ResolvedSource(owner="o", repo="r", ref="main", path="")
    _list_github_dir(src, "", out)
    assert "SKILL.md" in out


def _mock_httpx_client(monkeypatch, response):
    class _Client:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, url, headers=None):
            return response

    monkeypatch.setattr("services.memory.skill_importer.httpx.Client", _Client)
    _allow_fetch(monkeypatch)


def test_list_github_dir_surfaces_rate_limit(monkeypatch):
    class _Resp:
        url = "https://api.github.com/repos/o/r/contents?ref=main"
        status_code = 403

        def json(self):
            return {"message": "API rate limit exceeded for 203.0.113.1"}

    _mock_httpx_client(monkeypatch, _Resp())
    src = ResolvedSource(owner="o", repo="r", ref="main", path="")
    with pytest.raises(SkillImportError, match="rate limit"):
        _list_github_dir(src, "", {})


def test_fetch_bytes_surfaces_github_error_detail(monkeypatch):
    class _Resp:
        url = "https://raw.githubusercontent.com/o/r/main/SKILL.md"
        status_code = 403
        content = b""

        def json(self):
            return {"message": "Forbidden"}

    _mock_httpx_client(monkeypatch, _Resp())
    with pytest.raises(SkillImportError, match="GitHub request failed \\(403\\): Forbidden"):
        _fetch_bytes("https://raw.githubusercontent.com/o/r/main/SKILL.md")


def test_parse_github_repo_root_leaves_ref_for_resolution():
    src = parse_skill_source("https://github.com/example/my-skills")
    assert (src.owner, src.repo, src.ref, src.path) == ("example", "my-skills", "", "")


def test_fetch_skill_bundle_resolves_default_branch(monkeypatch):
    import services.memory.skill_importer as skill_importer

    class _Resp:
        url = "https://api.github.com/repos/example/my-skills"
        status_code = 200

        def json(self):
            return {"default_branch": "master"}

    requested = []

    def _get(url, headers=None, timeout=None):
        requested.append(url)
        return _Resp()

    monkeypatch.setattr(skill_importer, "_get_checked", _get)
    seen = []

    def _list(src, rel_dir, out, *, depth=0):
        seen.append(src)
        out["SKILL.md"] = "# skill\n"

    monkeypatch.setattr(skill_importer, "_list_github_dir", _list)

    files, src = skill_importer.fetch_skill_bundle(
        "https://github.com/example/my-skills"
    )

    assert requested == ["https://api.github.com/repos/example/my-skills"]
    assert src.ref == "master"
    assert seen and seen[0].ref == "master"
    assert files["SKILL.md"] == "# skill\n"


@pytest.mark.parametrize(
    "lookup",
    [
        "exception",
        "not_found",
        "malformed",
        "empty",
    ],
)
def test_fetch_skill_bundle_falls_back_to_main_when_branch_lookup_fails(monkeypatch, lookup):
    import services.memory.skill_importer as skill_importer

    class _Resp:
        url = "https://api.github.com/repos/example/my-skills"

        def __init__(self, status_code, payload):
            self.status_code = status_code
            self._payload = payload

        def json(self):
            return self._payload

    if lookup == "exception":
        def _get(url, headers=None, timeout=None):
            raise OSError("network down")
    elif lookup == "not_found":
        def _get(url, headers=None, timeout=None):
            return _Resp(404, {"message": "Not Found"})
    elif lookup == "malformed":
        def _get(url, headers=None, timeout=None):
            return _Resp(200, ["not", "a", "dict"])
    else:
        def _get(url, headers=None, timeout=None):
            return _Resp(200, {"default_branch": "  "})

    monkeypatch.setattr(skill_importer, "_get_checked", _get)
    seen = []

    def _list(src, rel_dir, out, *, depth=0):
        seen.append(src)
        out["SKILL.md"] = "# skill\n"

    monkeypatch.setattr(skill_importer, "_list_github_dir", _list)

    files, src = skill_importer.fetch_skill_bundle(
        "https://github.com/example/my-skills"
    )

    assert src.ref == "main"
    assert seen and seen[0].ref == "main"
    assert files["SKILL.md"] == "# skill\n"


def test_fetch_skill_bundle_keeps_explicit_branch_without_lookup(monkeypatch):
    import services.memory.skill_importer as skill_importer

    def _no_lookup(*args, **kwargs):
        raise AssertionError("an explicit branch must not trigger a default-branch lookup")

    monkeypatch.setattr(skill_importer, "_get_checked", _no_lookup)
    monkeypatch.setattr(skill_importer, "_fetch_text", lambda url: "# skill\n")
    seen = []

    def _list(src, rel_dir, out, *, depth=0):
        seen.append(src)
        out["skills/foo/SKILL.md"] = "# skill\n"

    monkeypatch.setattr(skill_importer, "_list_github_dir", _list)

    files, src = skill_importer.fetch_skill_bundle(
        "https://github.com/example/my-skills/tree/develop/skills/foo"
    )

    assert src.ref == "develop"
    assert seen and seen[0].ref == "develop"
    assert "skills/foo/SKILL.md" in files
