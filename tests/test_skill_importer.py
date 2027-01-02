"""Skill URL importer — GitHub path parsing, bundle re-rooting, and import integration."""
import ipaddress
import os
import socket
from urllib.parse import unquote, urlparse

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from routes.skills_routes import setup_skills_routes
from services.memory import skill_importer
from services.memory.skill_importer import (
    ResolvedSource,
    SkillImportError,
    _assert_github_url,
    _fetch_bytes,
    _list_github_dir,
    _strip_bundle_prefix,
    fetch_skill_bundle,
    parse_skill_source,
    pick_skill_md,
)
from services.memory.skills import SkillsManager

SAMPLE_SKILL_MD = (
    "---\n"
    "name: my-skill\n"
    "description: Synthetic test skill\n"
    "---\n\n"
    "# When to use\n"
    "Use during synthetic tests.\n"
)

BLOB_URL = "https://github.com/acme/skills-repo/blob/main/plugins/p/skills/my-skill/SKILL.md"
TREE_URL = "https://github.com/acme/skills-repo/tree/main/plugins/p/skills/my-skill"
SKILL_REL = "plugins/p/skills/my-skill/SKILL.md"


class _FakeResp:
    def __init__(self, url: str, status_code: int = 200, *, text: str = "", json_data=None):
        self.url = url
        self.status_code = status_code
        self._json_data = json_data
        self.text = text
        self.content = text.encode("utf-8")

    def json(self):
        if self._json_data is None:
            raise ValueError("not json")
        return self._json_data


class _FakeGitHub:
    """In-memory GitHub Contents API + raw.githubusercontent.com fake for _get_checked."""

    def __init__(
        self,
        files: dict[str, str],
        *,
        owner: str = "acme",
        repo: str = "skills-repo",
        ref: str = "main",
        redirects: dict[str, str] | None = None,
        api_error: tuple[int, dict] | None = None,
        api_exception: Exception | None = None,
        extra_dir_entries: dict[str, list[dict]] | None = None,
        omit_from_api: set[str] | None = None,
    ):
        self.files = dict(files)
        self.owner = owner
        self.repo = repo
        self.ref = ref
        self.redirects = dict(redirects or {})
        self.api_error = api_error
        self.api_exception = api_exception
        self.extra_dir_entries = dict(extra_dir_entries or {})
        self.omit_from_api = set(omit_from_api or set())
        self.api_calls: list[str] = []
        self.raw_calls: list[str] = []

    def get_checked(self, url: str, *, headers=None, timeout: float = 30.0):
        if url in self.redirects:
            return _FakeResp(self.redirects[url], 200, text="ok")

        parsed = urlparse(url)
        host = (parsed.hostname or "").lower()

        if host == "raw.githubusercontent.com":
            self.raw_calls.append(url)
            prefix = f"/{self.owner}/{self.repo}/{self.ref}/"
            if not parsed.path.startswith(prefix):
                return _FakeResp(url, 404, json_data={"message": "Not Found"})
            rel = unquote(parsed.path[len(prefix):])
            if rel in self.files:
                return _FakeResp(url, 200, text=self.files[rel])
            return _FakeResp(url, 404, json_data={"message": "Not Found"})

        if host == "api.github.com":
            self.api_calls.append(url)
            if self.api_exception is not None:
                raise self.api_exception
            if self.api_error is not None:
                status, payload = self.api_error
                return _FakeResp(url, status, json_data=payload)
            prefix = f"/repos/{self.owner}/{self.repo}/contents"
            if not parsed.path.startswith(prefix):
                return _FakeResp(url, 404, json_data={"message": "Not Found"})
            rel_dir = unquote(parsed.path[len(prefix):]).strip("/")
            entries = self._list_entries(rel_dir)
            if entries is None:
                return _FakeResp(url, 404, json_data={"message": "Not Found"})
            return _FakeResp(url, 200, json_data=entries)

        return _FakeResp(url, 404, json_data={"message": "Not Found"})

    def _list_entries(self, rel_dir: str):
        needle = f"{rel_dir}/" if rel_dir else ""
        children: dict[str, dict] = {}
        found_any = rel_dir == ""
        for key in sorted(self.files):
            if needle and not key.startswith(needle):
                continue
            found_any = True
            if key in self.omit_from_api:
                continue
            rest = key[len(needle):]
            if "/" in rest:
                child = rest.split("/", 1)[0]
                children.setdefault(child, {"name": child, "type": "dir"})
            else:
                children[rest] = {
                    "name": rest,
                    "type": "file",
                    "download_url": (
                        f"https://raw.githubusercontent.com/{self.owner}/"
                        f"{self.repo}/{self.ref}/{key}"
                    ),
                }
        extras = self.extra_dir_entries.get(rel_dir, [])
        if extras:
            found_any = True
        if not found_any:
            return None
        return list(children.values()) + list(extras)


def _install_fake_github(monkeypatch, fake: _FakeGitHub) -> _FakeGitHub:
    monkeypatch.setattr(skill_importer, "_get_checked", fake.get_checked)
    return fake


def _files_under(root: str) -> list[str]:
    return sorted(
        os.path.relpath(os.path.join(folder, name), root).replace(os.sep, "/")
        for folder, _dirs, names in os.walk(root)
        for name in names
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


# ---------------------------------------------------------------------------
# _strip_bundle_prefix
# ---------------------------------------------------------------------------


def test_strip_bundle_prefix_handles_nested_empty_and_boundaries():
    raw = {
        "plugins/my-skill/SKILL.md": SAMPLE_SKILL_MD,
        "plugins/my-skill/templates/a.md": "tpl",
        "plugins/my-skill-v2/SKILL.md": "other",
        "plugins/my-skill/plugins/my-skill/nested.md": "nested",
    }
    stripped = _strip_bundle_prefix(raw, "plugins/my-skill")
    assert stripped == {
        "SKILL.md": SAMPLE_SKILL_MD,
        "templates/a.md": "tpl",
        "plugins/my-skill-v2/SKILL.md": "other",
        "plugins/my-skill/nested.md": "nested",
    }
    assert "plugins/my-skill/SKILL.md" in raw

    same = _strip_bundle_prefix({"SKILL.md": SAMPLE_SKILL_MD}, "")
    assert same == {"SKILL.md": SAMPLE_SKILL_MD}


@pytest.mark.parametrize(
    "bad_key",
    ["plugins/my-skill/nul.md", "plugins/my-skill/../escape.md", "plugins/my-skill/"],
)
def test_strip_bundle_prefix_rejects_unsafe_output_key(bad_key):
    with pytest.raises(SkillImportError, match="unsafe path"):
        _strip_bundle_prefix({bad_key: "x"}, "plugins/my-skill")


# ---------------------------------------------------------------------------
# fetch_skill_bundle across URL forms and error paths
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("url", [TREE_URL, TREE_URL + "/"])
def test_fetch_skill_bundle_nested_tree_dir(monkeypatch, url):
    fake = _install_fake_github(
        monkeypatch,
        _FakeGitHub({
            SKILL_REL: SAMPLE_SKILL_MD,
            "plugins/p/skills/my-skill/templates/a.md": "template body",
            "plugins/p/skills/my-skill/scripts/sub/run.py": "print('ok')\n",
        }),
    )
    files, src = fetch_skill_bundle(url)
    assert files == {
        "SKILL.md": SAMPLE_SKILL_MD,
        "templates/a.md": "template body",
        "scripts/sub/run.py": "print('ok')\n",
    }
    assert src.path == "plugins/p/skills/my-skill"
    assert len(fake.api_calls) == 4


def test_fetch_skill_bundle_tree_dir_errors_are_not_retried(monkeypatch):
    fake_rl = _install_fake_github(
        monkeypatch,
        _FakeGitHub({SKILL_REL: SAMPLE_SKILL_MD}, api_error=(403, {"message": "API rate limit exceeded"})),
    )
    with pytest.raises(SkillImportError, match="rate limit"):
        fetch_skill_bundle(TREE_URL)
    assert len(fake_rl.api_calls) == 1

    fake_unsafe = _install_fake_github(
        monkeypatch,
        _FakeGitHub(
            {SKILL_REL: SAMPLE_SKILL_MD},
            extra_dir_entries={
                "plugins/p/skills/my-skill": [
                    {
                        "name": "nul.md",
                        "type": "file",
                        "download_url": "https://raw.githubusercontent.com/acme/skills-repo/main/plugins/p/skills/my-skill/nul.md",
                    }
                ]
            },
        ),
    )
    with pytest.raises(SkillImportError, match="unsafe path"):
        fetch_skill_bundle(TREE_URL)
    assert len(fake_unsafe.api_calls) == 1


@pytest.mark.parametrize(
    ("url", "expected_path"),
    [
        (BLOB_URL, SKILL_REL),
        (
            "https://raw.githubusercontent.com/acme/skills-repo/main/plugins/p/skills/my-skill/SKILL.md",
            SKILL_REL,
        ),
        ("https://skills.sh/acme/my-skill", "plugins/p/skills/my-skill"),
    ],
)
def test_fetch_skill_bundle_rerooted_url_variants(monkeypatch, url, expected_path):
    _install_fake_github(
        monkeypatch,
        _FakeGitHub(
            {
                SKILL_REL: SAMPLE_SKILL_MD,
                "plugins/p/skills/my-skill/templates/a.md": "tpl",
            },
            redirects={"https://skills.sh/acme/my-skill": TREE_URL},
        ),
    )
    files, src = fetch_skill_bundle(url)
    assert files == {"SKILL.md": SAMPLE_SKILL_MD, "templates/a.md": "tpl"}
    assert src.path == expected_path


@pytest.mark.parametrize(
    ("api_error", "api_exception"),
    [
        ((403, {"message": "API rate limit exceeded"}), None),
        (None, httpx.ConnectError("network down")),
    ],
)
def test_fetch_skill_bundle_blob_transient_api_error_falls_back(
    monkeypatch, api_error, api_exception
):
    _install_fake_github(
        monkeypatch,
        _FakeGitHub(
            {SKILL_REL: SAMPLE_SKILL_MD},
            api_error=api_error,
            api_exception=api_exception,
        ),
    )
    files, src = fetch_skill_bundle(BLOB_URL)
    assert files == {"SKILL.md": SAMPLE_SKILL_MD}
    assert src.path == SKILL_REL


def test_fetch_skill_bundle_blob_dns_failure_on_api_falls_back(monkeypatch):
    """If api.github.com fails DNS resolution, blob SKILL.md still imports alone."""
    fake = _FakeGitHub({SKILL_REL: SAMPLE_SKILL_MD})

    def _resolver(host: str):
        if host == "api.github.com":
            raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")
        return ["93.184.216.34"]

    def _get_checked(url: str, *, headers=None, timeout: float = 30.0):
        skill_importer._resolve_and_check_url(url)
        return fake.get_checked(url, headers=headers, timeout=timeout)

    monkeypatch.setattr(skill_importer, "_default_resolver", _resolver)
    monkeypatch.setattr(skill_importer, "_get_checked", _get_checked)

    files, src = fetch_skill_bundle(BLOB_URL)
    assert files == {"SKILL.md": SAMPLE_SKILL_MD}
    assert src.path == SKILL_REL


def test_fetch_skill_bundle_blob_propagates_private_ip_block(monkeypatch):
    """SSRF private-IP blocks on sibling listing must never be swallowed."""
    fake = _FakeGitHub({SKILL_REL: SAMPLE_SKILL_MD})

    def _resolver(host: str):
        if host == "api.github.com":
            return ["127.0.0.1"]
        return ["93.184.216.34"]

    def _get_checked(url: str, *, headers=None, timeout: float = 30.0):
        skill_importer._resolve_and_check_url(url)
        return fake.get_checked(url, headers=headers, timeout=timeout)

    monkeypatch.setattr(skill_importer, "_default_resolver", _resolver)
    monkeypatch.setattr(skill_importer, "_get_checked", _get_checked)

    with pytest.raises(SkillImportError, match="outbound URL blocked"):
        fetch_skill_bundle(BLOB_URL)


def test_fetch_skill_bundle_blob_propagates_unsafe_path(monkeypatch):
    _install_fake_github(
        monkeypatch,
        _FakeGitHub(
            {SKILL_REL: SAMPLE_SKILL_MD},
            extra_dir_entries={
                "plugins/p/skills/my-skill": [
                    {
                        "name": "nul.md",
                        "type": "file",
                        "download_url": "https://raw.githubusercontent.com/acme/skills-repo/main/plugins/p/skills/my-skill/nul.md",
                    }
                ]
            },
        ),
    )
    with pytest.raises(SkillImportError, match="unsafe path"):
        fetch_skill_bundle(BLOB_URL)


def test_fetch_skill_bundle_blob_propagates_non_github_download_url(monkeypatch):
    _install_fake_github(
        monkeypatch,
        _FakeGitHub(
            {SKILL_REL: SAMPLE_SKILL_MD},
            extra_dir_entries={
                "plugins/p/skills/my-skill": [
                    {
                        "name": "extra.md",
                        "type": "file",
                        "download_url": "https://evil.example/extra.md",
                    }
                ]
            },
        ),
    )
    with pytest.raises(SkillImportError, match="must stay on GitHub"):
        fetch_skill_bundle(BLOB_URL)


def test_fetch_skill_bundle_blob_propagates_size_limit(monkeypatch):
    monkeypatch.setattr(skill_importer, "MAX_TOTAL_BYTES", 50)
    _install_fake_github(
        monkeypatch,
        _FakeGitHub({
            SKILL_REL: SAMPLE_SKILL_MD,
            "plugins/p/skills/my-skill/big.md": "x" * 100,
        }),
    )
    with pytest.raises(SkillImportError, match="size limit"):
        fetch_skill_bundle(BLOB_URL)


@pytest.mark.parametrize(
    ("url", "prefix"),
    [
        (TREE_URL, "plugins/p/skills/my-skill/"),
        ("https://github.com/acme/skills-repo", ""),
    ],
)
def test_fetch_skill_bundle_preserves_root_skill_md_past_max_files(
    monkeypatch, tmp_path, url, prefix
):
    """Probed root SKILL.md must survive even when >MAX_FILES sort before it."""
    example_md = "---\nname: example-skill\ndescription: Nested example\n---\n\n# Example\n"
    repo_files = {
        f"{prefix}A-examples/SKILL.md": example_md,
        **{f"{prefix}A-examples/item-{i:02d}.md": f"item {i}" for i in range(70)},
        f"{prefix}SKILL.md": SAMPLE_SKILL_MD,
    }
    _install_fake_github(monkeypatch, _FakeGitHub(repo_files))

    files, _src = fetch_skill_bundle(url)
    assert files["SKILL.md"] == SAMPLE_SKILL_MD
    assert "A-examples/SKILL.md" in files
    assert len(files) == skill_importer.MAX_FILES

    manager = SkillsManager(str(tmp_path / "data"))
    entry = manager.import_bundle_from_files(files, owner="alice", source_url=url)
    assert entry["name"] == "my-skill"
    assert [s["name"] for s in manager.load_all()] == ["my-skill"]


def test_fetch_skill_bundle_lowercase_and_repo_root_variants(monkeypatch):
    _install_fake_github(
        monkeypatch,
        _FakeGitHub({
            "plugins/p/skills/my-skill/skill.md": SAMPLE_SKILL_MD,
            "plugins/p/skills/my-skill/templates/a.md": "tpl",
        }),
    )
    files, _src = fetch_skill_bundle(TREE_URL)
    assert files == {"skill.md": SAMPLE_SKILL_MD, "templates/a.md": "tpl"}

    _install_fake_github(
        monkeypatch,
        _FakeGitHub(
            {"SKILL.md": SAMPLE_SKILL_MD, "README.md": "hi"},
            omit_from_api={"SKILL.md"},
        ),
    )
    root_files, root_src = fetch_skill_bundle("https://github.com/acme/skills-repo/tree/main")
    assert root_files == {"README.md": "hi", "SKILL.md": SAMPLE_SKILL_MD}
    assert root_src.path == ""


def test_fetch_skill_bundle_rejects_nested_only_folders(monkeypatch):
    _install_fake_github(
        monkeypatch,
        _FakeGitHub({
            "plugins/p/skills/skill-a/SKILL.md": SAMPLE_SKILL_MD,
            "plugins/p/skills/skill-b/SKILL.md": SAMPLE_SKILL_MD,
        }),
    )
    with pytest.raises(SkillImportError, match="such as skill-a, skill-b"):
        fetch_skill_bundle(
            "https://github.com/acme/skills-repo/tree/main/plugins/p/skills"
        )

    _install_fake_github(monkeypatch, _FakeGitHub({"skills/solo/SKILL.md": SAMPLE_SKILL_MD}))
    with pytest.raises(SkillImportError, match="such as skills/solo"):
        fetch_skill_bundle("https://github.com/acme/skills-repo")

    _install_fake_github(
        monkeypatch,
        _FakeGitHub({f"pack/s{i}/SKILL.md": SAMPLE_SKILL_MD for i in range(1, 8)}),
    )
    with pytest.raises(SkillImportError, match=r"such as .*\(\+2 more\)"):
        fetch_skill_bundle("https://github.com/acme/skills-repo/tree/main/pack")


def test_fetch_skill_bundle_missing_skill_md_and_single_non_skill_md(monkeypatch):
    _install_fake_github(
        monkeypatch,
        _FakeGitHub({"SKILL.md": SAMPLE_SKILL_MD, "docs/guide.md": "# Guide\n"}),
    )
    with pytest.raises(SkillImportError, match="No SKILL.md found"):
        fetch_skill_bundle("https://github.com/acme/skills-repo/tree/main/docs")

    files, src = fetch_skill_bundle(
        "https://github.com/acme/skills-repo/blob/main/docs/guide.md"
    )
    assert files == {"guide.md": "# Guide\n"}
    assert src.path == "docs/guide.md"
    with pytest.raises(SkillImportError, match="bundle has no SKILL.md"):
        pick_skill_md(files)


# ---------------------------------------------------------------------------
# pick_skill_md
# ---------------------------------------------------------------------------


def test_pick_skill_md_prefers_root_over_nested_and_suffix():
    assert pick_skill_md({
        "A-examples/SKILL.md": "nested",
        "docs/about-skill.md": "about",
        "SKILL.md": "root",
    }) == ("SKILL.md", "root")
    assert pick_skill_md({"A-examples/SKILL.md": "nested", "skill.md": "lower"}) == (
        "skill.md", "lower",
    )
    assert pick_skill_md({"docs/about-skill.md": "about", "sub/SKILL.md": "nested"}) == (
        "sub/SKILL.md", "nested",
    )
    assert pick_skill_md({"my-skill.md": "legacy"}) == ("my-skill.md", "legacy")


# ---------------------------------------------------------------------------
# End-to-end SkillsManager integration + discovery pruning
# ---------------------------------------------------------------------------


def test_end_to_end_nested_github_import_no_duplicates_and_refs_work(monkeypatch, tmp_path):
    _install_fake_github(
        monkeypatch,
        _FakeGitHub({
            SKILL_REL: SAMPLE_SKILL_MD,
            "plugins/p/skills/my-skill/templates/a.md": "template alpha",
            "plugins/p/skills/my-skill/scripts/run.py": "print('hi')\n",
        }),
    )

    files, _src = fetch_skill_bundle(TREE_URL)
    manager = SkillsManager(str(tmp_path / "data"))
    entry = manager.import_bundle_from_files(files, owner="alice", source_url=TREE_URL)
    assert (entry["name"], entry["category"], entry["owner"]) == ("my-skill", "imported", "alice")

    skill_dir = os.path.join(manager.skills_root, "imported", "my-skill")
    assert _files_under(skill_dir) == ["SKILL.md", "scripts/run.py", "templates/a.md"]
    assert manager.read_skill_reference("my-skill", "templates/a.md", owner="alice") == "template alpha"
    assert [s["name"] for s in manager.load(owner="alice")] == ["my-skill"]
    assert manager.backfill_owner("alice", {"alice"}) == 0
    assert not os.path.exists(os.path.join(manager.skills_root, "general"))

    assert manager.delete_skill("my-skill", owner="alice") is True
    assert manager.load_all() == []
    assert not os.path.exists(skill_dir)


def test_lowercase_and_nested_template_skill_md_import(monkeypatch, tmp_path):
    template_md = "---\nname: example-template\ndescription: Asset\n---\n\n# Template\n"
    _install_fake_github(
        monkeypatch,
        _FakeGitHub({
            "plugins/p/skills/my-skill/A-examples/SKILL.md": template_md,
            "plugins/p/skills/my-skill/skill.md": SAMPLE_SKILL_MD,
            "plugins/p/skills/my-skill/templates/SKILL.md": template_md,
        }),
    )
    files, _src = fetch_skill_bundle(TREE_URL)
    manager = SkillsManager(str(tmp_path / "data"))
    entry = manager.import_bundle_from_files(files, owner="alice", source_url=TREE_URL)
    assert entry["name"] == "my-skill"

    skill_dir = os.path.join(manager.skills_root, "imported", "my-skill")
    assert _files_under(skill_dir) == ["A-examples/SKILL.md", "SKILL.md", "templates/SKILL.md"]
    assert manager.read_skill_reference("my-skill", "templates/SKILL.md", owner="alice") == template_md
    assert [s["name"] for s in manager.load_all()] == ["my-skill"]
    assert manager.backfill_owner("alice", {"alice"}) == 0
    assert not os.path.exists(os.path.join(manager.skills_root, "general"))


def test_discovery_pruning_depth_and_stray_root_skill_md(tmp_path):
    """Prune below <category>/<name>/, never at skills_root."""
    manager = SkillsManager(str(tmp_path / "data"))
    skills_root = tmp_path / "data" / "skills"
    skills_root.mkdir(parents=True, exist_ok=True)
    (skills_root / "SKILL.md").write_text(SAMPLE_SKILL_MD, encoding="utf-8")

    root_dir = skills_root / "imported" / "legacy-skill"
    nested_dir = root_dir / "plugins" / "p" / "skills" / "legacy-skill"
    nested_dir.mkdir(parents=True)
    (root_dir / "SKILL.md").write_text(
        "---\nname: legacy-skill\ndescription: Root\ncategory: imported\n"
        "source: imported\nowner: alice\n---\n\n# Root\n",
        encoding="utf-8",
    )
    (nested_dir / "SKILL.md").write_text(
        "---\nname: legacy-skill\ndescription: Nested copy\n---\n\n# Nested\n",
        encoding="utf-8",
    )

    assert list(manager._iter_skill_files()) == [str(root_dir / "SKILL.md")]
    assert [s["name"] for s in manager.load_all()] == ["legacy-skill"]
    assert manager.backfill_owner("alice", {"alice"}) == 0
    assert not (skills_root / "general").exists()


def test_category_level_stray_skill_md_does_not_hide_owner_skills_or_allow_overwrite(tmp_path):
    """A stray SKILL.md directly under <category>/ must not hide skills in that category."""
    manager = SkillsManager(str(tmp_path / "data"))
    alice_entry = manager.add_skill(
        name="deploy",
        description="Alice deploy procedure",
        category="general",
        owner="alice",
        source="user",
    )
    assert alice_entry["name"] == "deploy"
    alice_file = tmp_path / "data" / "skills" / "general" / "deploy" / "SKILL.md"
    alice_original = alice_file.read_text(encoding="utf-8")

    # Place a stray SKILL.md directly in the category folder.
    stray = tmp_path / "data" / "skills" / "general" / "SKILL.md"
    stray.write_text(
        "---\nname: stray-cat\ndescription: Stray\n---\n\n# Stray\n",
        encoding="utf-8",
    )

    assert [s["name"] for s in manager.load(owner="alice")] == ["deploy"]

    bob_entry = manager.add_skill(
        name="deploy",
        description="Bob deploy procedure",
        category="general",
        owner="bob",
        source="user",
    )
    assert bob_entry["name"] == "deploy-2"
    assert alice_file.read_text(encoding="utf-8") == alice_original
    assert [s["name"] for s in manager.load(owner="alice")] == ["deploy"]
    assert [s["name"] for s in manager.load(owner="bob")] == ["deploy-2"]


# ---------------------------------------------------------------------------
# Route-level integration: POST /api/skills/import-from-url + GET /api/skills
# ---------------------------------------------------------------------------


def test_route_import_from_url_and_list_skills(monkeypatch, tmp_path):
    _install_fake_github(
        monkeypatch,
        _FakeGitHub({
            SKILL_REL: SAMPLE_SKILL_MD,
            "plugins/p/skills/my-skill/templates/a.md": "tpl",
            "plugins/p/skills/my-skill/scripts/run.py": "print(1)\n",
            "plugins/p/skills/other/SKILL.md": SAMPLE_SKILL_MD,
        }),
    )

    class _AdminAuth:
        is_configured = True

        def is_admin(self, username: str) -> bool:
            return username == "alice"

    manager = SkillsManager(str(tmp_path / "data"))
    app = FastAPI()
    app.state.auth_manager = _AdminAuth()

    @app.middleware("http")
    async def _set_user(request, call_next):
        request.state.current_user = "alice"
        return await call_next(request)

    app.include_router(setup_skills_routes(manager))
    client = TestClient(app)

    resp = client.post("/api/skills/import-from-url", json={"url": TREE_URL})
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    assert body["skill"]["name"] == "my-skill"
    assert body["files"] == 3

    assert [s["name"] for s in client.get("/api/skills").json()["skills"]] == ["my-skill"]
    assert manager.backfill_owner("alice", {"alice"}) == 0
    assert [s["name"] for s in client.get("/api/skills").json()["skills"]] == ["my-skill"]

    bad = client.post(
        "/api/skills/import-from-url",
        json={"url": "https://github.com/acme/skills-repo/tree/main/plugins/p/skills"},
    )
    assert bad.status_code == 400
    assert "such as" in bad.json()["detail"]
    assert "my-skill" in bad.json()["detail"]
    assert "other" in bad.json()["detail"]
