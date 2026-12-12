"""Model-loading trust, identifier normalization, and checkpoint integrity.

This module enforces operator-controlled trust boundaries for local and remote
model loading across Odysseus:

1. Model identifiers and revisions are normalized and validated fail-closed:
   rejects option-like values (``-...``), URLs/schemes, aliases, NUL/control
   characters, relative path traversal, and local-path confusion.
2. Dynamic code execution (``trust_remote_code``, ``custom_pipeline``, or
   model-bundled scripts such as HiDream MLX generators) is NEVER enabled by
   model metadata. It requires an explicit operator-controlled policy entry
   matching the canonical model identity and (for remote repositories) an exact
   40-character hexadecimal commit SHA revision.
3. Checkpoint downloads (e.g., Real-ESRGAN / GFPGAN ``.pth`` files) require an
   operator-pinned SHA-256 digest, are verified before loading inside a private
   owner-only cache directory, and execute inside a ``torch.load(...,
   weights_only=True)`` guard.

Administrative update path:
Operators maintain a JSON policy file (default ``data/model_trust_policy.json``
or ``ODYSSEUS_MODEL_TRUST_POLICY`` / ``--trust-policy``)::

    {
      "version": 1,
      "enforce_allowlist": false,
      "allowed_local_roots": ["/mnt/models"],
      "models": [
        {
          "id": "owner/repo",
          "revision": "0123456789abcdef0123456789abcdef01234567",
          "allow_remote_code": true,
          "allow_model_scripts": false,
          "script_sha256": null
        },
        {
          "path": "/mnt/models/local-model",
          "allow_remote_code": false,
          "allow_model_scripts": true,
          "script_sha256": "<64-hex-sha256>"
        }
      ],
      "checkpoints": {
        "realesrgan-x4plus": {
          "url": "https://github.com/xinntao/Real-ESRGAN/releases/download/v0.1.0/RealESRGAN_x4plus.pth",
          "sha256": "<64-hex-sha256>"
        }
      }
    }
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, field
import hashlib
import hmac
import json
import logging
import os
from pathlib import Path
import re
import secrets
import tempfile
import threading
import time
from typing import Any, Callable, Iterable, Mapping
from urllib.error import HTTPError
from urllib.parse import urlparse
from urllib.request import Request, urlopen

logger = logging.getLogger(__name__)

_HF_SEGMENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,95}$")
_COMMIT_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_SAFE_REVISION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*://")
_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:[\\/]")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_DISALLOWED_HOST_PREFIXES = (
    "huggingface.co/",
    "www.huggingface.co/",
    "hf.co/",
    "github.com/",
    "raw.githubusercontent.com/",
)
_ALLOWED_CHECKPOINT_HOSTS = frozenset({
    "github.com",
    "objects.githubusercontent.com",
    "release-assets.githubusercontent.com",
})

_TRUTHY = frozenset({"1", "true", "yes", "on"})
_STALE_TMP_AGE_SECONDS = 3600

_CHECKPOINT_LOCKS_GUARD = threading.Lock()
_CHECKPOINT_LOCKS: dict[tuple[str, str], threading.Lock] = {}

_TORCH_LOAD_LOCK = threading.RLock()
_TORCH_LOAD_GUARDS: dict[int, dict[str, Any]] = {}

CHECKPOINT_REGISTRY: dict[str, dict[str, str]] = {
    "realesr-general-x4v3": {
        "filename": "realesr-general-x4v3.pth",
        "subdir": "realesrgan",
        "url": "https://github.com/xinntao/Real-ESRGAN/releases/download/v0.2.5.0/realesr-general-x4v3.pth",
        "env_sha256": "ODYSSEUS_CHECKPOINT_SHA256_REALESR_GENERAL_X4V3",
    },
    "realesr-general-wdn-x4v3": {
        "filename": "realesr-general-wdn-x4v3.pth",
        "subdir": "realesrgan",
        "url": "https://github.com/xinntao/Real-ESRGAN/releases/download/v0.2.5.0/realesr-general-wdn-x4v3.pth",
        "env_sha256": "ODYSSEUS_CHECKPOINT_SHA256_REALESR_GENERAL_WDN_X4V3",
    },
    "realesrgan-x4plus": {
        "filename": "RealESRGAN_x4plus.pth",
        "subdir": "realesrgan",
        "url": "https://github.com/xinntao/Real-ESRGAN/releases/download/v0.1.0/RealESRGAN_x4plus.pth",
        "env_sha256": "ODYSSEUS_CHECKPOINT_SHA256_REALESRGAN_X4PLUS",
    },
    "gfpgan-v1.4": {
        "filename": "GFPGANv1.4.pth",
        "subdir": "gfpgan",
        "url": "https://github.com/TencentARC/GFPGAN/releases/download/v1.3.0/GFPGANv1.4.pth",
        "env_sha256": "ODYSSEUS_CHECKPOINT_SHA256_GFPGAN_V1_4",
    },
    "facexlib-retinaface-resnet50": {
        "filename": "detection_Resnet50_Final.pth",
        "subdir": "gfpgan",
        "url": "https://github.com/xinntao/facexlib/releases/download/v0.1.0/detection_Resnet50_Final.pth",
        "env_sha256": "ODYSSEUS_CHECKPOINT_SHA256_FACEXLIB_RETINAFACE_RESNET50",
    },
    "facexlib-parsenet": {
        "filename": "parsing_parsenet.pth",
        "subdir": "gfpgan",
        "url": "https://github.com/xinntao/facexlib/releases/download/v0.2.2/parsing_parsenet.pth",
        "env_sha256": "ODYSSEUS_CHECKPOINT_SHA256_FACEXLIB_PARSENET",
    },
    "rembg-u2net": {
        "filename": "u2net.onnx",
        "subdir": "rembg",
        "url": "https://github.com/danielgatis/rembg/releases/download/v0.0.0/u2net.onnx",
        "env_sha256": "ODYSSEUS_CHECKPOINT_SHA256_REMBG_U2NET",
    },
}


class ModelTrustError(ValueError):
    """Raised when a model reference, revision, code hook, or checkpoint violates trust policy."""


class CheckpointUnavailableError(ModelTrustError):
    """A trusted checkpoint cannot be obtained; no integrity rejection occurred."""


class CheckpointIntegrityError(ModelTrustError):
    """A checkpoint's digest does not match the operator's pin."""


@dataclass(frozen=True)
class NormalizedModelRef:
    raw: str
    canonical: str
    kind: str  # "hf_repo" | "local"
    revision: str | None = None
    local_path: Path | None = None


@dataclass(frozen=True)
class ModelAllowlistEntry:
    model_id: str | None = None
    path: Path | None = None
    revision: str | None = None
    allow_remote_code: bool = False
    allow_model_scripts: bool = False
    script_sha256: str | None = None


@dataclass(frozen=True)
class CheckpointPolicyEntry:
    checkpoint_id: str
    url: str
    sha256: str


@dataclass(frozen=True)
class ModelTrustPolicy:
    enforce_allowlist: bool = False
    allowed_local_roots: tuple[Path, ...] = ()
    entries: tuple[ModelAllowlistEntry, ...] = ()
    checkpoints: dict[str, CheckpointPolicyEntry] = field(default_factory=dict)
    offline: bool = False
    allow_pickle_weights: bool = False
    operator_remote_code_opt_in: bool = False
    operator_model_scripts_opt_in: bool = False
    policy_source: str = ""


def _env_flag(name: str, env: Mapping[str, str] | None = None) -> bool:
    src = os.environ if env is None else env
    return str(src.get(name, "")).strip().lower() in _TRUTHY


def _is_explicit_abs_path(value: str) -> bool:
    return value.startswith("/") or bool(_WINDOWS_DRIVE_RE.match(value))


def _reject_control_or_option(value: str, field_name: str) -> str:
    if not isinstance(value, str):
        raise ModelTrustError(f"{field_name} must be a string")
    if _CONTROL_RE.search(value):
        raise ModelTrustError(f"{field_name} must not contain control or NUL characters")
    trimmed = value.strip()
    if not trimmed:
        raise ModelTrustError(f"{field_name} must not be empty")
    if trimmed.startswith("-"):
        raise ModelTrustError(f"{field_name} must not be option-like (leading '-')")
    return trimmed


def normalize_cli_token(
    value: str | None,
    *,
    field_name: str = "value",
    allow_empty: bool = False,
) -> str:
    """Validate a CLI argument value against option injection and control characters."""
    if value is None or str(value).strip() == "":
        if allow_empty:
            return ""
        raise ModelTrustError(f"{field_name} must not be empty")
    return _reject_control_or_option(str(value), field_name)


def normalize_revision(
    revision: str | None,
    *,
    required: bool = False,
    require_commit_sha: bool = False,
) -> str | None:
    """Normalize and validate a Hugging Face model revision string."""
    if revision is None or str(revision).strip() == "":
        if required:
            raise ModelTrustError("A pinned model revision is required by trust policy")
        return None
    rev = _reject_control_or_option(str(revision), "revision")
    if any(ch.isspace() for ch in rev):
        raise ModelTrustError("revision must not contain whitespace")
    if "/" in rev or "\\" in rev or ".." in rev or "@" in rev or ":" in rev:
        raise ModelTrustError(f"Invalid revision format: {rev!r}")
    if require_commit_sha:
        lowered = rev.lower()
        if not _COMMIT_SHA_RE.match(lowered):
            raise ModelTrustError(
                f"Revision must be a 40-character hexadecimal commit SHA (got {rev!r})"
            )
        return lowered
    if not _SAFE_REVISION_RE.match(rev):
        raise ModelTrustError(f"Invalid revision identifier: {rev!r}")
    return rev.lower() if _COMMIT_SHA_RE.match(rev.lower()) else rev


def normalize_sha256(digest: str | None, *, field_name: str = "sha256") -> str:
    """Validate and lowercase a 64-character hexadecimal SHA-256 digest."""
    clean = _reject_control_or_option(str(digest or ""), field_name).lower()
    if not _SHA256_RE.match(clean):
        raise ModelTrustError(f"{field_name} must be a 64-character hexadecimal SHA-256 digest")
    return clean


def _path_within_roots(resolved: Path, roots: Iterable[Path]) -> bool:
    for root in roots:
        try:
            resolved.relative_to(root)
            return True
        except ValueError:
            continue
    return False


def _validate_local_path(
    raw: str,
    *,
    allowed_local_roots: Iterable[Path] = (),
    must_exist: bool = False,
) -> Path:
    if raw.startswith("~"):
        raise ModelTrustError("Home-relative '~' model paths are not permitted; use an explicit absolute path")
    if not _is_explicit_abs_path(raw):
        raise ModelTrustError(
            f"Local model path must be an explicit absolute path (got {raw!r})"
        )
    parts = Path(raw).parts
    if ".." in parts:
        raise ModelTrustError(f"Model path must not contain '..' traversal segments: {raw!r}")
    candidate = Path(raw)
    if must_exist and not candidate.exists():
        raise ModelTrustError(f"Local model path does not exist: {raw!r}")
    resolved = candidate.resolve(strict=must_exist)
    roots = tuple(Path(r).resolve() for r in allowed_local_roots if str(r).strip())
    if roots and not _path_within_roots(resolved, roots):
        raise ModelTrustError(
            f"Local model path {str(resolved)!r} is outside allowed local model roots"
        )
    return resolved


def normalize_model_ref(
    raw: str,
    *,
    revision: str | None = None,
    allow_local: bool = True,
    allowed_local_roots: Iterable[Path] = (),
    require_commit_sha: bool = False,
    local_must_exist: bool = False,
) -> NormalizedModelRef:
    """Normalize and validate a model identifier or explicit local path.

    Rules:
    - Rejects empty strings, control chars, NULs, option-like values (``-...``),
      URLs/schemes (``https://...``, ``file://...``, ``huggingface.co/...``),
      ambiguous ``@``/``?``/``#``/``:`` forms, relative paths (``./...``,
      ``../...``, ``~/...``), and single-segment aliases (``sdxl``, ``flux``).
    - Explicit absolute paths are classified as ``kind="local"`` (only when
      ``allow_local=True``) and checked against ``allowed_local_roots``.
    - Canonical two-segment Hugging Face repo IDs (``owner/repo``) are
      classified as ``kind="hf_repo"`` and NEVER silently hijacked by a
      relative directory of the same name in the working directory.
    """
    trimmed = _reject_control_or_option(raw, "model")
    if _SCHEME_RE.match(trimmed):
        raise ModelTrustError(f"Model identifier must not be a URL: {trimmed!r}")
    lowered = trimmed.lower()
    if any(lowered.startswith(prefix) for prefix in _DISALLOWED_HOST_PREFIXES):
        raise ModelTrustError(f"Model identifier must not include a host URL prefix: {trimmed!r}")

    if _is_explicit_abs_path(trimmed) or trimmed.startswith("~") or trimmed.startswith("."):
        if not allow_local:
            raise ModelTrustError(f"Local model paths are not permitted for this loader: {trimmed!r}")
        resolved = _validate_local_path(
            trimmed,
            allowed_local_roots=allowed_local_roots,
            must_exist=local_must_exist,
        )
        norm_rev = normalize_revision(revision, required=False, require_commit_sha=False)
        return NormalizedModelRef(
            raw=raw,
            canonical=str(resolved),
            kind="local",
            revision=norm_rev,
            local_path=resolved,
        )

    if any(ch.isspace() for ch in trimmed):
        raise ModelTrustError(f"Model repository identifier must not contain whitespace: {trimmed!r}")
    if "\\" in trimmed or any(ch in trimmed for ch in ("@", "?", "#", ":", ";", "|", "&", "$", "`")):
        raise ModelTrustError(f"Model repository identifier contains disallowed characters: {trimmed!r}")

    segments = trimmed.split("/")
    if len(segments) != 2:
        raise ModelTrustError(
            f"Model identifier must be a canonical 'owner/repo' repository ID or explicit absolute path (got {trimmed!r})"
        )
    owner, repo = segments
    if owner in {".", ".."} or repo in {".", ".."}:
        raise ModelTrustError(f"Model repository identifier must not contain traversal segments: {trimmed!r}")
    if not _HF_SEGMENT_RE.match(owner) or not _HF_SEGMENT_RE.match(repo):
        raise ModelTrustError(f"Invalid Hugging Face repository identifier: {trimmed!r}")

    norm_rev = normalize_revision(
        revision,
        required=require_commit_sha,
        require_commit_sha=require_commit_sha,
    )
    return NormalizedModelRef(
        raw=raw,
        canonical=f"{owner}/{repo}",
        kind="hf_repo",
        revision=norm_rev,
        local_path=None,
    )


def _parse_allowlist_spec(
    spec: str,
    *,
    allow_remote_code: bool = False,
    allow_model_scripts: bool = False,
) -> ModelAllowlistEntry:
    clean = _reject_control_or_option(spec, "allowlist_model")
    if _is_explicit_abs_path(clean):
        resolved = _validate_local_path(clean, must_exist=False)
        return ModelAllowlistEntry(
            path=resolved,
            allow_remote_code=allow_remote_code,
            allow_model_scripts=allow_model_scripts,
        )
    if "@" not in clean:
        raise ModelTrustError(
            f"Remote allowlist entry must pin a 40-hex commit revision as 'owner/repo@<sha>': {clean!r}"
        )
    repo_part, rev_part = clean.split("@", 1)
    ref = normalize_model_ref(
        repo_part,
        revision=rev_part,
        allow_local=False,
        require_commit_sha=True,
    )
    return ModelAllowlistEntry(
        model_id=ref.canonical,
        revision=ref.revision,
        allow_remote_code=allow_remote_code,
        allow_model_scripts=allow_model_scripts,
    )


def _default_policy_path() -> Path | None:
    try:
        from core.constants import DATA_DIR
        candidate = Path(DATA_DIR) / "model_trust_policy.json"
    except Exception:
        candidate = Path("data") / "model_trust_policy.json"
    return candidate if candidate.exists() else None


def _validate_checkpoint_url(url: str) -> str:
    clean = _reject_control_or_option(url, "checkpoint_url")
    parsed = urlparse(clean)
    if parsed.scheme != "https":
        raise ModelTrustError(f"Checkpoint URL must use https:// (got {clean!r})")
    host = (parsed.hostname or "").lower()
    if host not in _ALLOWED_CHECKPOINT_HOSTS:
        raise ModelTrustError(f"Checkpoint URL host {host!r} is not in the trusted release host allowlist")
    return clean


def load_model_trust_policy(
    *,
    policy_path: str | Path | None = None,
    cli_allowlist: Iterable[str] | None = None,
    cli_allowed_roots: Iterable[str] | None = None,
    cli_enforce_allowlist: bool = False,
    cli_trust_remote_code: bool = False,
    cli_allow_model_scripts: bool = False,
    cli_allow_pickle_weights: bool = False,
    cli_offline: bool = False,
    env: Mapping[str, str] | None = None,
) -> ModelTrustPolicy:
    """Load the effective operator-controlled model trust policy."""
    src_env = os.environ if env is None else env
    explicit_path_raw = str(policy_path or src_env.get("ODYSSEUS_MODEL_TRUST_POLICY") or "").strip()
    resolved_policy_path: Path | None = None
    if explicit_path_raw:
        resolved_policy_path = Path(explicit_path_raw)
        if not resolved_policy_path.is_file():
            raise ModelTrustError(f"Model trust policy file not found: {explicit_path_raw!r}")
    else:
        resolved_policy_path = _default_policy_path()

    enforce_allowlist = bool(cli_enforce_allowlist) or _env_flag("ODYSSEUS_MODEL_TRUST_ENFORCE_ALLOWLIST", src_env)
    operator_remote_code = bool(cli_trust_remote_code) or _env_flag("ODYSSEUS_TRUST_REMOTE_CODE", src_env)
    operator_model_scripts = bool(cli_allow_model_scripts) or _env_flag("ODYSSEUS_ALLOW_MODEL_SCRIPTS", src_env)
    allow_pickle_weights = bool(cli_allow_pickle_weights) or _env_flag("ODYSSEUS_ALLOW_PICKLE_WEIGHTS", src_env)
    offline = (
        bool(cli_offline)
        or _env_flag("ODYSSEUS_OFFLINE_MODELS", src_env)
        or _env_flag("HF_HUB_OFFLINE", src_env)
    )

    roots: list[Path] = []
    entries: list[ModelAllowlistEntry] = []
    checkpoints: dict[str, CheckpointPolicyEntry] = {}
    policy_source = ""

    if resolved_policy_path is not None:
        policy_source = str(resolved_policy_path)
        try:
            data = json.loads(resolved_policy_path.read_text(encoding="utf-8"))
        except Exception as exc:
            raise ModelTrustError(f"Failed to parse model trust policy {policy_source!r}: {exc}") from exc
        if not isinstance(data, dict):
            raise ModelTrustError(f"Model trust policy {policy_source!r} must be a JSON object")
        version = data.get("version", 1)
        if version != 1:
            raise ModelTrustError(f"Unsupported model trust policy version: {version!r}")
        if data.get("enforce_allowlist"):
            enforce_allowlist = True
        if data.get("offline"):
            offline = True
        if data.get("allow_pickle_weights"):
            allow_pickle_weights = True

        for raw_root in data.get("allowed_local_roots") or []:
            roots.append(_validate_local_path(str(raw_root), must_exist=False))

        for item in data.get("models") or []:
            if not isinstance(item, dict):
                raise ModelTrustError("Each entry in policy 'models' must be an object")
            allow_rc = bool(item.get("allow_remote_code", False))
            allow_sc = bool(item.get("allow_model_scripts", False))
            script_sha = item.get("script_sha256")
            norm_script_sha = normalize_sha256(script_sha, field_name="script_sha256") if script_sha else None
            if item.get("path"):
                if item.get("id"):
                    raise ModelTrustError("Policy model entry cannot specify both 'id' and 'path'")
                local_p = _validate_local_path(str(item["path"]), must_exist=False)
                entries.append(
                    ModelAllowlistEntry(
                        path=local_p,
                        allow_remote_code=allow_rc,
                        allow_model_scripts=allow_sc,
                        script_sha256=norm_script_sha,
                    )
                )
            elif item.get("id"):
                ref = normalize_model_ref(
                    str(item["id"]),
                    revision=str(item.get("revision") or ""),
                    allow_local=False,
                    require_commit_sha=True,
                )
                entries.append(
                    ModelAllowlistEntry(
                        model_id=ref.canonical,
                        revision=ref.revision,
                        allow_remote_code=allow_rc,
                        allow_model_scripts=allow_sc,
                        script_sha256=norm_script_sha,
                    )
                )
            else:
                raise ModelTrustError("Policy model entry must specify either 'id' or 'path'")

        raw_ckpts = data.get("checkpoints") or {}
        if not isinstance(raw_ckpts, dict):
            raise ModelTrustError("Policy 'checkpoints' must be an object")
        for ckpt_id, ckpt_cfg in raw_ckpts.items():
            if not isinstance(ckpt_cfg, dict):
                raise ModelTrustError(f"Checkpoint policy for {ckpt_id!r} must be an object")
            base_meta = CHECKPOINT_REGISTRY.get(ckpt_id)
            raw_url = str(ckpt_cfg.get("url") or (base_meta["url"] if base_meta else "")).strip()
            valid_url = _validate_checkpoint_url(raw_url)
            valid_sha = normalize_sha256(ckpt_cfg.get("sha256"), field_name=f"checkpoints.{ckpt_id}.sha256")
            checkpoints[ckpt_id] = CheckpointPolicyEntry(
                checkpoint_id=ckpt_id,
                url=valid_url,
                sha256=valid_sha,
            )

    env_roots = str(src_env.get("ODYSSEUS_ALLOWED_LOCAL_MODEL_ROOTS") or "").strip()
    if env_roots:
        for piece in re.split(r"[\n,]+", env_roots):
            if piece.strip():
                roots.append(_validate_local_path(piece.strip(), must_exist=False))
    for piece in cli_allowed_roots or ():
        if str(piece).strip():
            roots.append(_validate_local_path(str(piece).strip(), must_exist=False))

    env_allow = str(src_env.get("ODYSSEUS_MODEL_ALLOWLIST") or "").strip()
    raw_allow_items: list[str] = []
    if env_allow:
        raw_allow_items.extend(p.strip() for p in re.split(r"[\n,]+", env_allow) if p.strip())
    for piece in cli_allowlist or ():
        if str(piece).strip():
            raw_allow_items.append(str(piece).strip())
    if raw_allow_items:
        enforce_allowlist = True
        for spec in raw_allow_items:
            entries.append(
                _parse_allowlist_spec(
                    spec,
                    allow_remote_code=operator_remote_code,
                    allow_model_scripts=operator_model_scripts,
                )
            )

    for ckpt_id, meta in CHECKPOINT_REGISTRY.items():
        if ckpt_id in checkpoints:
            continue
        env_sha = str(src_env.get(meta["env_sha256"]) or "").strip()
        if env_sha:
            checkpoints[ckpt_id] = CheckpointPolicyEntry(
                checkpoint_id=ckpt_id,
                url=_validate_checkpoint_url(meta["url"]),
                sha256=normalize_sha256(env_sha, field_name=meta["env_sha256"]),
            )

    dedup_roots: list[Path] = []
    for root in roots:
        if root not in dedup_roots:
            dedup_roots.append(root)

    return ModelTrustPolicy(
        enforce_allowlist=enforce_allowlist,
        allowed_local_roots=tuple(dedup_roots),
        entries=tuple(entries),
        checkpoints=checkpoints,
        offline=offline,
        allow_pickle_weights=allow_pickle_weights,
        operator_remote_code_opt_in=operator_remote_code,
        operator_model_scripts_opt_in=operator_model_scripts,
        policy_source=policy_source,
    )


def sha256_file(path: Path) -> str:
    """Compute lowercase hexadecimal SHA-256 of a file."""
    hasher = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


def _find_allowlist_entry(
    ref: NormalizedModelRef,
    policy: ModelTrustPolicy,
) -> ModelAllowlistEntry | None:
    if ref.kind == "hf_repo":
        if not ref.revision or not _COMMIT_SHA_RE.match(ref.revision):
            return None
        for entry in policy.entries:
            if entry.model_id == ref.canonical and entry.revision == ref.revision:
                return entry
        return None
    if ref.kind == "local" and ref.local_path is not None:
        target = ref.local_path.resolve()
        for entry in policy.entries:
            if entry.path is not None and entry.path.resolve() == target:
                return entry
    return None


def authorize_model_load(
    raw_model: str,
    *,
    policy: ModelTrustPolicy,
    revision: str | None = None,
    require_remote_code: bool = False,
    require_model_scripts: bool = False,
    script_path: Path | None = None,
    script_root: Path | None = None,
    allow_local: bool = True,
    local_must_exist: bool = False,
) -> tuple[NormalizedModelRef, ModelAllowlistEntry | None]:
    """Authorize a model load against the operator trust policy.

    Always fails closed:
    - Model identity and revision are normalized and validated first.
    - When ``policy.enforce_allowlist`` is True, an exact revision-pinned (or
      exact local-path) allowlist entry is required.
    - When ``require_remote_code`` is True, an explicit allowlist entry with
      ``allow_remote_code=True`` (and a pinned 40-hex commit SHA for remote
      repos) is required.
    - When ``require_model_scripts`` is True, an explicit allowlist entry with
      ``allow_model_scripts=True`` is required; if ``script_path`` is supplied,
      it must resolve strictly inside ``ref.local_path`` (no symlink escape)
      and match ``entry.script_sha256`` if configured.
    """
    need_sha = bool(
        (require_remote_code or require_model_scripts or policy.enforce_allowlist)
        and not _is_explicit_abs_path(str(raw_model or "").strip())
    )
    ref = normalize_model_ref(
        raw_model,
        revision=revision,
        allow_local=allow_local,
        allowed_local_roots=policy.allowed_local_roots,
        require_commit_sha=need_sha,
        local_must_exist=local_must_exist,
    )
    entry = _find_allowlist_entry(ref, policy)

    if policy.enforce_allowlist and entry is None:
        raise ModelTrustError(
            f"Model {ref.canonical!r} (revision={ref.revision or 'unpinned'}) is not in the operator allowlist"
        )

    if require_remote_code:
        if entry is None or not entry.allow_remote_code:
            raise ModelTrustError(
                f"Remote code execution (trust_remote_code/custom_pipeline) is denied for {ref.canonical!r}. "
                "Add an explicit revision-pinned operator policy entry with allow_remote_code=true."
            )

    if require_model_scripts:
        if entry is None or not entry.allow_model_scripts:
            raise ModelTrustError(
                f"Executing model-bundled scripts is denied for {ref.canonical!r}. "
                "Add an explicit operator policy entry with allow_model_scripts=true."
            )
        if script_path is not None:
            resolved_script = Path(script_path).resolve(strict=True)
            if not resolved_script.is_file():
                raise ModelTrustError(f"Model script is not a regular file: {resolved_script}")
            confinement_root = script_root if script_root is not None else ref.local_path
            if confinement_root is not None:
                base_dir = Path(confinement_root).resolve(strict=True)
                try:
                    resolved_script.relative_to(base_dir)
                except ValueError as exc:
                    raise ModelTrustError(
                        f"Model script escapes model directory via symlink: {script_path}"
                    ) from exc
            if entry.script_sha256:
                actual_sha = sha256_file(resolved_script)
                if not hmac.compare_digest(actual_sha, entry.script_sha256):
                    raise ModelTrustError(
                        f"Model script SHA-256 mismatch for {resolved_script.name}: "
                        f"expected {entry.script_sha256}, got {actual_sha}"
                    )

    return ref, entry


def _private_cache_dir(subdir: str, cache_dir: Path | None = None) -> Path:
    if cache_dir is not None:
        base = Path(cache_dir)
    else:
        try:
            from core.constants import DATA_DIR
            base = Path(DATA_DIR) / "model_cache"
        except Exception:
            base = Path("data") / "model_cache"
    target = base / subdir
    if target.is_symlink() or base.is_symlink():
        raise ModelTrustError(f"Model cache path must not be a symlink: {target}")
    target.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(base, 0o700)
        os.chmod(target, 0o700)
    except OSError:
        pass
    return target


def _default_checkpoint_download(url: str, dest: Path, timeout: int = 120) -> None:
    _validate_checkpoint_url(url)
    req = Request(url, headers={"User-Agent": "odysseus-model-trust/1.0"})
    with urlopen(req, timeout=timeout) as resp:  # nosec - host allowlisted & SHA-256 verified
        final_url = getattr(resp, "geturl", lambda: url)()
        _validate_checkpoint_url(final_url)
        with dest.open("wb") as out:
            while True:
                chunk = resp.read(1024 * 1024)
                if not chunk:
                    break
                out.write(chunk)


def _checkpoint_lock(target_dir: Path, filename: str) -> threading.Lock:
    key = (str(target_dir.resolve()), filename)
    with _CHECKPOINT_LOCKS_GUARD:
        lock = _CHECKPOINT_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _CHECKPOINT_LOCKS[key] = lock
        return lock


def _cleanup_stale_checkpoint_temps(target_dir: Path, filename: str, *, max_age_seconds: int = _STALE_TMP_AGE_SECONDS) -> int:
    """Remove stale orphaned temporary download files for a checkpoint."""
    removed = 0
    now = time.time()
    prefix = f".{filename}."
    try:
        for item in target_dir.iterdir():
            if not item.name.startswith(prefix) or not item.name.endswith(".tmp"):
                continue
            try:
                if item.is_symlink():
                    item.unlink()
                    removed += 1
                    continue
                age = now - item.stat().st_mtime
                if age >= max_age_seconds:
                    item.unlink()
                    removed += 1
            except OSError:
                continue
    except OSError:
        pass
    return removed


def resolve_verified_checkpoint(
    checkpoint_id: str,
    *,
    policy: ModelTrustPolicy | None = None,
    cache_dir: Path | None = None,
    downloader: Callable[[str, Path], None] | None = None,
) -> Path:
    """Resolve and SHA-256 verify a named model checkpoint into a private cache.

    Fails closed when:
    - The checkpoint ID is unknown.
    - No expected SHA-256 digest is pinned in operator policy / environment.
    - An existing cached file is a symlink or fails SHA-256 verification.
    - Offline mode is active and the verified checkpoint is not cached locally.
    - The downloaded file fails SHA-256 verification (temp file is unlinked).
    """
    meta = CHECKPOINT_REGISTRY.get(checkpoint_id)
    if meta is None:
        raise ModelTrustError(f"Unknown checkpoint identifier: {checkpoint_id!r}")

    eff_policy = policy if policy is not None else load_model_trust_policy()
    entry = eff_policy.checkpoints.get(checkpoint_id)
    if entry is None:
        raise CheckpointUnavailableError(
            f"Checkpoint {checkpoint_id!r} has no operator-pinned SHA-256 digest. "
            f"Pin it in model_trust_policy.json under checkpoints.{checkpoint_id}.sha256 "
            f"or set {meta['env_sha256']} before loading."
        )

    target_dir = _private_cache_dir(meta["subdir"], cache_dir=cache_dir)
    dest = target_dir / meta["filename"]

    lock = _checkpoint_lock(target_dir, meta["filename"])
    with lock:
        if dest.is_symlink():
            raise ModelTrustError(f"Cached checkpoint must not be a symlink: {dest}")

        if dest.exists():
            actual = sha256_file(dest)
            if not hmac.compare_digest(actual, entry.sha256):
                raise CheckpointIntegrityError(
                    f"Cached checkpoint {dest.name!r} failed SHA-256 verification "
                    f"(expected {entry.sha256}, got {actual})"
                )
            return dest

        if eff_policy.offline:
            raise CheckpointUnavailableError(
                f"Checkpoint {checkpoint_id!r} is not cached at {dest} and offline mode is enabled"
            )

        _cleanup_stale_checkpoint_temps(target_dir, meta["filename"])

        dl = downloader or _default_checkpoint_download
        tmp_path = target_dir / f".{meta['filename']}.{secrets.token_hex(8)}.tmp"
        try:
            try:
                dl(entry.url, tmp_path)
            except HTTPError as exc:
                _validate_checkpoint_url(exc.geturl())
                if exc.code in (404, 410):
                    raise CheckpointUnavailableError(
                        f"Checkpoint {checkpoint_id!r} is unavailable at the pinned release URL (HTTP {exc.code})"
                    ) from exc
                raise
            if not tmp_path.is_file() or tmp_path.is_symlink():
                raise ModelTrustError(f"Downloaded checkpoint missing or symlink: {tmp_path}")
            actual = sha256_file(tmp_path)
            if not hmac.compare_digest(actual, entry.sha256):
                raise CheckpointIntegrityError(
                    f"Downloaded checkpoint {checkpoint_id!r} failed SHA-256 verification "
                    f"(expected {entry.sha256}, got {actual})"
                )
            try:
                with tmp_path.open("rb") as fh:
                    os.fsync(fh.fileno())
            except OSError:
                pass
            try:
                os.chmod(tmp_path, 0o600)
            except OSError:
                pass
            os.replace(tmp_path, dest)
            return dest
        except BaseException:
            try:
                if tmp_path.exists() or tmp_path.is_symlink():
                    tmp_path.unlink()
            except OSError:
                pass
            raise


@contextmanager
def safe_torch_load_context(torch_module: Any = None):
    """Force ``weights_only=True`` on ``torch.load`` for the duration of the block.

    Thread-safe and re-entrant via reference-counted patching per torch module
    instance, eliminating concurrent unguard windows and wrapper leaks when
    multiple image requests load checkpoints simultaneously.

    Protects against arbitrary pickle execution on PyTorch < 2.6 and in
    third-party libraries (such as Real-ESRGAN, BasicSR, GFPGAN, and facexlib)
    that invoke ``torch.load(...)`` without explicitly setting ``weights_only=True``.
    Any explicit attempt to pass ``weights_only=False`` raises ``ModelTrustError``.
    """
    if torch_module is None:
        import torch as torch_module

    mod_key = id(torch_module)
    with _TORCH_LOAD_LOCK:
        state = _TORCH_LOAD_GUARDS.get(mod_key)
        if state is None:
            orig_load = torch_module.load

            def _guarded_load(*args, **kwargs):
                if "weights_only" in kwargs and kwargs["weights_only"] is not True:
                    raise ModelTrustError(
                        "Unsafe torch.load(weights_only=False) is blocked by model trust policy"
                    )
                kwargs["weights_only"] = True
                return orig_load(*args, **kwargs)

            torch_module.load = _guarded_load
            _TORCH_LOAD_GUARDS[mod_key] = {
                "orig": orig_load,
                "wrapper": _guarded_load,
                "count": 1,
            }
        else:
            state["count"] += 1

    try:
        yield
    finally:
        with _TORCH_LOAD_LOCK:
            state = _TORCH_LOAD_GUARDS.get(mod_key)
            if state is not None:
                state["count"] -= 1
                if state["count"] <= 0:
                    _TORCH_LOAD_GUARDS.pop(mod_key, None)
                    torch_module.load = state["orig"]
