#!/usr/bin/env python3
"""OpenAI-compatible image API wrapper for MLX image models.

This is intentionally small: it exposes the same `/v1/images/generations`
shape Odysseus already uses for local image endpoints, then delegates to the
MLX image CLI for the actual generation. Text MLX models still use
`mlx_lm.server`; image MLX models should use this wrapper.
"""

from __future__ import annotations

import argparse
import base64
import os
import shutil
import subprocess
import sys
import tempfile
import logging
from pathlib import Path

import uvicorn
from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from starlette.middleware.trustedhost import TrustedHostMiddleware

import re as _re


class _StandaloneSanitizingFormatter(logging.Formatter):
    """Fallback log sanitizer when mlx_image_server.py runs standalone without core.log_safety."""

    _CSI = _re.compile(r"\x1b\[[0-9;?]{0,32}[ -/]{0,4}[@-~]")
    _OSC = _re.compile(r"\x1b\][^\x07\x1b]{0,256}(?:\x07|\x1b\\)")
    _USERINFO = _re.compile(r"\b([a-z][a-z0-9+.-]{1,15}://)([^\s/@'\"`]{1,256})@", _re.IGNORECASE)
    _QUERY = _re.compile(
        r"([?&](?:api[_-]?key|apikey|token|access[_-]?token|refresh[_-]?token|secret|password|passwd|auth|key)=)([^\s&'\"`#]{1,512})",
        _re.IGNORECASE,
    )
    _BEARER = _re.compile(r"\b(Bearer[ \t]+)([A-Za-z0-9._~+/=-]{8,512})", _re.IGNORECASE)
    _TOK = _re.compile(r"\b(?:sk-[A-Za-z0-9_-]{12,256}|ghp_[A-Za-z0-9]{20,256}|AIza[0-9A-Za-z_-]{20,256}|hf_[A-Za-z0-9]{20,256})")
    _SINGLE = str.maketrans({**{i: "" for i in range(0x00, 0x20)}, **{i: "" for i in range(0x7F, 0xA0)}, ord("\r"): "\\r", ord("\n"): "\\n", ord("\t"): " "})
    _MULTI = str.maketrans({**{i: "" for i in range(0x00, 0x20)}, **{i: "" for i in range(0x7F, 0xA0)}, ord("\r"): "", ord("\n"): "\n", ord("\t"): "  "})

    @classmethod
    def _clean(cls, val, multiline: bool = False) -> str:
        s = str(val) if val is not None else ""
        if not s:
            return ""
        s = cls._OSC.sub("", cls._CSI.sub("", s)).replace("\x1b", "")
        s = cls._TOK.sub("***", cls._BEARER.sub(r"\1***", cls._QUERY.sub(r"\1***", cls._USERINFO.sub(r"\1***@", s))))
        return s.translate(cls._MULTI if multiline else cls._SINGLE)

    def format(self, record: logging.LogRecord) -> str:
        saved_msg, saved_args, saved_exc = record.msg, record.args, record.exc_text
        try:
            record.msg = self._clean(record.getMessage(), multiline=False)
            record.args = None
            if record.exc_info and not record.exc_text:
                record.exc_text = self.formatException(record.exc_info)
            if record.exc_text:
                record.exc_text = "\n".join(
                    f"  | {ln}" if ln else "  |"
                    for ln in self._clean(record.exc_text, multiline=True).splitlines()
                )
            formatted = super().format(record)
            if record.stack_info:
                formatted = self._clean(formatted, multiline=True)
            return formatted
        finally:
            record.msg, record.args, record.exc_text = saved_msg, saved_args, saved_exc


def _build_sanitizing_formatter(fmt: str = "%(asctime)s - %(name)s - %(levelname)s - %(message)s") -> logging.Formatter:
    """Use shared core.log_safety.SanitizingFormatter, with a standalone linear fallback."""
    try:
        from core.log_safety import SanitizingFormatter
        return SanitizingFormatter(fmt)
    except Exception:
        candidate = Path(__file__).resolve().parents[1]
        if (candidate / "core" / "log_safety.py").is_file():
            repo_root = str(candidate)
            if repo_root not in sys.path:
                sys.path.insert(0, repo_root)
            try:
                from core.log_safety import SanitizingFormatter
                return SanitizingFormatter(fmt)
            except Exception:
                pass
    return _StandaloneSanitizingFormatter(fmt)


def _configure_logging() -> None:
    root = logging.getLogger()
    fmt = _build_sanitizing_formatter()
    if not root.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(fmt)
        logging.basicConfig(level=logging.INFO, handlers=[handler])
    else:
        for h in root.handlers:
            if type(h) is logging.StreamHandler and type(h.formatter) in (type(None), logging.Formatter):
                h.setFormatter(fmt)


_configure_logging()
logger = logging.getLogger("mlx_image_server")


def _import_model_trust():
    try:
        import src.model_trust as mt
        return mt
    except Exception:
        candidate = Path(__file__).resolve().parents[1]
        if (candidate / "src" / "model_trust.py").is_file():
            repo_root = str(candidate)
            if repo_root not in sys.path:
                sys.path.insert(0, repo_root)
            try:
                import src.model_trust as mt
                return mt
            except Exception:
                return None
        return None


class _StandaloneTrustError(ValueError):
    pass


def _fallback_normalize_cli_token(value: str, field_name: str) -> str:
    if not isinstance(value, str) or any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise _StandaloneTrustError(f"{field_name} must not contain control or NUL characters")
    trimmed = value.strip()
    if not trimmed or trimmed.startswith("-"):
        raise _StandaloneTrustError(f"{field_name} must not be empty or option-like")
    return trimmed


def _fallback_normalize_model_ref(raw: str, *, revision: str | None = None, allowed_local_roots=()):
    import re
    from types import SimpleNamespace
    trimmed = _fallback_normalize_cli_token(raw, "model")
    if re.match(r"^[A-Za-z][A-Za-z0-9+.-]*://", trimmed) or trimmed.lower().startswith(
        ("huggingface.co/", "www.huggingface.co/", "hf.co/", "github.com/")
    ):
        raise _StandaloneTrustError(f"Model identifier must not be a URL: {trimmed!r}")
    if trimmed.startswith("~") or trimmed.startswith("."):
        raise _StandaloneTrustError(f"Relative or '~' model paths are not permitted: {trimmed!r}")
    is_abs = trimmed.startswith("/") or bool(re.match(r"^[A-Za-z]:[\\/]", trimmed))
    if is_abs:
        if ".." in Path(trimmed).parts:
            raise _StandaloneTrustError(f"Model path must not contain '..': {trimmed!r}")
        resolved = Path(trimmed).resolve()
        roots = [Path(r).resolve() for r in allowed_local_roots if str(r).strip()]
        if roots and not any(resolved == root or root in resolved.parents for root in roots):
            raise _StandaloneTrustError(f"Local model path outside allowed roots: {resolved}")
        return SimpleNamespace(raw=raw, canonical=str(resolved), kind="local", revision=revision or None, local_path=resolved)
    if any(ch.isspace() for ch in trimmed) or any(ch in trimmed for ch in ("\\", "@", "?", "#", ":", ";", "|", "&", "$", "`")):
        raise _StandaloneTrustError(f"Invalid model repo identifier: {trimmed!r}")
    parts = trimmed.split("/")
    if len(parts) != 2 or any(p in {".", ".."} or not re.match(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,95}$", p) for p in parts):
        raise _StandaloneTrustError(f"Model identifier must be 'owner/repo' or absolute path: {trimmed!r}")
    norm_rev = None
    if revision and str(revision).strip():
        rev = _fallback_normalize_cli_token(str(revision), "revision")
        if any(c in rev for c in ("/", "\\", "..", "@", ":")) or not re.match(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$", rev):
            raise _StandaloneTrustError(f"Invalid revision: {revision!r}")
        norm_rev = rev.lower() if re.match(r"^[0-9a-fA-F]{40}$", rev) else rev
    return SimpleNamespace(raw=raw, canonical=f"{parts[0]}/{parts[1]}", kind="hf_repo", revision=norm_rev, local_path=None)


def _load_trust_policy_from_args():
    mt = _import_model_trust()
    if mt is not None:
        return mt, mt.load_model_trust_policy(
            policy_path=getattr(_args, "trust_policy", "") or None,
            cli_allowlist=getattr(_args, "allowlist_model", None) or [],
            cli_allowed_roots=getattr(_args, "allowed_model_root", None) or [],
            cli_enforce_allowlist=bool(getattr(_args, "enforce_allowlist", False)),
            cli_allow_model_scripts=bool(getattr(_args, "allow_model_scripts", False)),
            cli_offline=bool(getattr(_args, "offline", False)),
        )
    from types import SimpleNamespace
    has_policy_cfg = bool(
        (getattr(_args, "trust_policy", "") or "").strip()
        or (os.environ.get("ODYSSEUS_MODEL_TRUST_POLICY") or "").strip()
        or (getattr(_args, "allowlist_model", None) or [])
        or (os.environ.get("ODYSSEUS_MODEL_ALLOWLIST") or "").strip()
        or (os.environ.get("ODYSSEUS_MODEL_TRUST_ENFORCE_ALLOWLIST") or "").strip().lower() in {"1", "true", "yes", "on"}
    )
    roots = tuple(Path(r).resolve() for r in (getattr(_args, "allowed_model_root", None) or []) if str(r).strip())
    offline = bool(getattr(_args, "offline", False)) or os.environ.get("ODYSSEUS_OFFLINE_MODELS", "").strip().lower() in {"1", "true", "yes", "on"} or os.environ.get("HF_HUB_OFFLINE", "").strip().lower() in {"1", "true", "yes", "on"}
    policy = SimpleNamespace(
        enforce_allowlist=bool(getattr(_args, "enforce_allowlist", False)) or has_policy_cfg,
        allowed_local_roots=roots,
        entries=(),
        offline=offline,
    )
    return None, policy


def _authorize_mlx_model(
    raw_model: str,
    *,
    revision: str | None = None,
    require_model_scripts: bool = False,
    script_path: Path | None = None,
    script_root: Path | None = None,
):
    mt, policy = _load_trust_policy_from_args()
    try:
        if mt is not None:
            ref, entry = mt.authorize_model_load(
                raw_model,
                policy=policy,
                revision=revision,
                require_model_scripts=require_model_scripts,
                script_path=script_path,
                script_root=script_root,
                allow_local=True,
            )
            return ref, entry, policy
        if require_model_scripts or policy.enforce_allowlist:
            raise _StandaloneTrustError(
                "Model-bundled script execution and allowlist enforcement require src.model_trust"
            )
        ref = _fallback_normalize_model_ref(
            raw_model,
            revision=revision,
            allowed_local_roots=policy.allowed_local_roots,
        )
        return ref, None, policy
    except Exception as exc:
        raise HTTPException(403, f"Model trust policy denied load: {exc}") from exc


def _authorize_mflux_lora(raw: str) -> str:
    """Validate the adapter identity without relaxing the shared model policy."""
    token = _fallback_normalize_cli_token(raw, "LoRA reference")
    if Path(token).is_absolute():
        ref, entry, policy = _authorize_mlx_model(token)
        path = ref.local_path
        if (
            ref.kind != "local" or path is None
            or not (policy.allowed_local_roots or entry is not None)
            or path.suffix.lower() != ".safetensors"
            or ":" in str(path)
            or not path.is_file()
        ):
            raise _StandaloneTrustError(
                "Local LoRA must be an existing safetensors file within an allowed model root or exact allowlist entry"
            )
        return str(path)

    repo, separator, filename = token.partition(":")
    if separator and not _re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._ -]*\.safetensors", filename):
        raise _StandaloneTrustError("LoRA repository file must be a safetensors basename")
    ref, _, _ = _authorize_mlx_model(repo)
    if ref.kind != "hf_repo":
        raise _StandaloneTrustError("LoRA reference must be a repository ID or explicit absolute file path")
    canonical = ref.canonical + (f":{filename}" if separator else "")
    # mflux also accepts filesystem paths. Never let a relative local file
    # shadow an authorized repository reference.
    candidate = Path(canonical)
    if candidate.exists() or candidate.is_symlink():
        raise _StandaloneTrustError("Ambiguous LoRA repository reference shadows a local path")
    return canonical


def _validate_mflux_options(policy) -> tuple[str, str, list[str]]:
    mt = _import_model_trust()
    norm_token = mt.normalize_cli_token if mt is not None else _fallback_normalize_cli_token
    base_model = ""
    lora_style = ""
    lora_paths: list[str] = []
    try:
        raw_base = (getattr(_args, "base_model", "") or "").strip()
        if raw_base:
            if "/" in raw_base or raw_base.startswith(".") or raw_base.startswith("~") or "://" in raw_base:
                ref, _, _ = _authorize_mlx_model(raw_base)
                base_model = ref.canonical
            else:
                base_model = norm_token(raw_base, field_name="base_model")
        raw_style = (getattr(_args, "lora_style", "") or "").strip()
        if raw_style:
            lora_style = norm_token(raw_style, field_name="lora_style")
        for raw_lp in (getattr(_args, "lora_paths", None) or []):
            lp_str = str(raw_lp or "")
            if not lp_str.strip():
                continue
            lora_paths.append(_authorize_mflux_lora(lp_str))
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(403, f"Model trust policy rejected MLX option: {exc}") from exc
    return base_model, lora_style, lora_paths


class ImageRequest(BaseModel):
    model: str = ""
    prompt: str
    n: int = 1
    size: str = "1024x1024"
    quality: str = "medium"
    response_format: str = "b64_json"


class HarmonizeRequest(BaseModel):
    image: str
    prompt: str = ""
    mask: str | None = None
    body_mask: str | None = None
    seam_mask: str | None = None
    strength: float = 0.35


app = FastAPI(title="Odysseus MLX Image Server")
_args: argparse.Namespace

_DEFAULT_ALLOWED_HOSTS = ["127.0.0.1", "localhost", "::1"]
_DEFAULT_CORS_ORIGINS: list[str] = []


def _compute_allowed_hosts(bind_host: str, extras=None) -> list[str]:
    seen: list[str] = []
    for h in (bind_host, *_DEFAULT_ALLOWED_HOSTS, *(extras or [])):
        h = (h or "").strip()
        if h and h not in seen:
            seen.append(h)
    return seen


def _compute_cors_origins(extras=None) -> list[str]:
    seen: list[str] = []
    for o in (*_DEFAULT_CORS_ORIGINS, *(extras or [])):
        o = (o or "").strip()
        if o and o not in seen:
            seen.append(o)
    return seen


def _configure_security_middleware(application, allowed_hosts, allowed_origins):
    if application.middleware_stack is not None:
        raise RuntimeError("security middleware must be configured before the app starts serving")
    application.user_middleware.clear()
    application.add_middleware(TrustedHostMiddleware, allowed_hosts=list(allowed_hosts))
    if allowed_origins:
        application.add_middleware(
            CORSMiddleware,
            allow_origins=list(allowed_origins),
            allow_methods=["GET", "POST", "OPTIONS"],
            allow_headers=["Authorization", "Content-Type"],
        )


_configure_security_middleware(app, _DEFAULT_ALLOWED_HOSTS, _DEFAULT_CORS_ORIGINS)


def _steps(quality: str) -> int:
    if _args.steps:
        return int(_args.steps)
    return {"low": 8, "medium": 20, "high": 32, "auto": 20}.get((quality or "medium").lower(), 20)


def _size(size: str) -> tuple[int, int]:
    try:
        w, h = str(size or "").lower().split("x", 1)
        return max(64, int(w)), max(64, int(h))
    except Exception:
        return int(_args.width), int(_args.height)


def _cli_for_model(model: str) -> str:
    lower = model.lower()
    if "qwen" in lower:
        return "mflux-generate-qwen"
    if "flux" in lower:
        return "mflux-generate"
    return "mflux-generate"


def _resolve_cli(name: str) -> str:
    found = shutil.which(name)
    if found:
        return found
    local = Path(sys.executable).resolve().parent / name
    if local.exists():
        return str(local)
    prefix_local = Path(sys.prefix).resolve() / "bin" / name
    if prefix_local.exists():
        return str(prefix_local)
    return ""


def _valid_numbers(values: list[str]) -> list[str]:
    out: list[str] = []
    for value in values or []:
        s = str(value).strip()
        if not s:
            continue
        try:
            float(s)
        except Exception:
            continue
        out.append(s)
    return out


def _is_hidream(model: str) -> bool:
    return "hidream" in (model or "").lower()


def _is_boogu(model: str) -> bool:
    return "boogu" in (model or "").lower()


def _is_lama_inpaint(model: str) -> bool:
    lower = (model or "").lower()
    return "mi-gan" in lower or "migan" in lower or "lama" in lower


def _is_ddcolor(model: str) -> bool:
    return "ddcolor" in (model or "").lower()


def _unsupported_swift_mlx_runtime(model: str) -> HTTPException:
    if _is_ddcolor(model):
        return HTTPException(
            503,
            "DDColor MLX models require an Odysseus-compatible mlx-ddcolor-swift bridge. "
            "Build/install a bridge binary named odysseus-mlx-colorize or mlx-ddcolor-serve "
            "on the Apple Silicon host PATH. Upstream currently ships Swift libraries and "
            "smoke executables, not a stable colorize CLI.",
        )
    return HTTPException(
        503,
        "LaMa / MI-GAN MLX inpainting models require an Odysseus-compatible mlx-lama-swift bridge. "
        "Build/install a bridge binary named odysseus-mlx-inpaint or mlx-lama-serve "
        "on the Apple Silicon host PATH. Upstream currently ships Swift libraries and "
        "smoke executables, not a stable image-edit CLI.",
    )


def _resolve_bridge(names: list[str]) -> str:
    for name in names:
        found = _resolve_cli(name)
        if found:
            return found
    return ""


def _snapshot_path(model: str, *, revision: str | None = None, require_model_scripts: bool = False) -> Path:
    eff_rev = revision if revision is not None else (getattr(_args, "revision", "") or None)
    ref, _, policy = _authorize_mlx_model(
        model,
        revision=eff_rev,
        require_model_scripts=require_model_scripts,
    )
    if ref.kind == "local" and ref.local_path is not None:
        if not ref.local_path.exists():
            raise HTTPException(404, f"Local MLX model path not found: {ref.canonical}")
        return ref.local_path
    try:
        from huggingface_hub import snapshot_download
    except Exception as e:
        raise HTTPException(
            503,
            "huggingface_hub is required to download MLX image model snapshots. "
            "Install the model requirements in the selected Python environment.",
        ) from e
    dl_kwargs = {}
    if ref.revision:
        dl_kwargs["revision"] = ref.revision
    if policy.offline:
        dl_kwargs["local_files_only"] = True
    return Path(snapshot_download(ref.canonical, **dl_kwargs))


def _weights_path(model: str) -> Path:
    snap = _snapshot_path(model)
    if snap.is_file():
        return snap
    candidates = sorted(snap.rglob("*.safetensors"))
    if not candidates:
        raise HTTPException(500, f"No safetensors weights found for {model} in {snap}")
    return candidates[0]


def _write_bridge_input_image(raw: bytes, out_path: Path) -> None:
    try:
        from PIL import Image
        import io
    except Exception as e:
        raise HTTPException(503, "Pillow is required for MLX image edit bridge inputs.") from e
    try:
        img = Image.open(io.BytesIO(raw)).convert("RGBA")
        img.save(out_path, format="PNG")
    except Exception as e:
        raise HTTPException(400, f"Invalid input image: {e}") from e


def _write_bridge_mask(raw: bytes, out_path: Path) -> None:
    try:
        from PIL import Image
        import io
    except Exception as e:
        raise HTTPException(503, "Pillow is required for MLX image edit bridge masks.") from e
    try:
        img = Image.open(io.BytesIO(raw))
        if img.mode == "RGBA":
            # OpenAI edits mask convention: transparent = regenerate.
            alpha = img.getchannel("A")
            mask = alpha.point(lambda p: 255 if p < 128 else 0)
        else:
            mask = img.convert("L")
        mask.save(out_path, format="PNG")
    except Exception as e:
        raise HTTPException(400, f"Invalid mask image: {e}") from e


def _run_bridge(cmd: list[str]) -> None:
    env = os.environ.copy()
    proc = subprocess.run(cmd, env=env, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "MLX Swift bridge failed").strip()
        logger.error("MLX Swift bridge failed (%s): %s\n%s", proc.returncode, " ".join(cmd), detail[-4000:])
        raise HTTPException(500, detail[-4000:])


def _run_ddcolor_bridge(model: str, image_raw: bytes, out_path: Path) -> None:
    bridge = _resolve_bridge(["odysseus-mlx-colorize", "mlx-ddcolor-serve"])
    if not bridge:
        raise _unsupported_swift_mlx_runtime(model)
    with tempfile.TemporaryDirectory(prefix="odysseus-ddcolor-") as td:
        inp = Path(td) / "input.png"
        _write_bridge_input_image(image_raw, inp)
        weights = _weights_path(model)
        tier = "tiny" if "tiny" in model.lower() else "large"
        _run_bridge([
            bridge,
            "--model", str(weights),
            "--image", str(inp),
            "--output", str(out_path),
            "--tier", tier,
        ])


def _run_inpaint_bridge(model: str, image_raw: bytes, mask_raw: bytes | None, out_path: Path) -> None:
    if not mask_raw:
        raise HTTPException(
            422,
            "LaMa / MI-GAN inpainting requires an image mask. Use the editor inpaint/object-removal tool so Odysseus can send the mask.",
        )
    bridge = _resolve_bridge(["odysseus-mlx-inpaint", "mlx-lama-serve"])
    if not bridge:
        raise _unsupported_swift_mlx_runtime(model)
    with tempfile.TemporaryDirectory(prefix="odysseus-mlx-inpaint-") as td:
        inp = Path(td) / "input.png"
        mask = Path(td) / "mask.png"
        _write_bridge_input_image(image_raw, inp)
        _write_bridge_mask(mask_raw, mask)
        weights = _weights_path(model)
        mode = "fast" if ("mi-gan" in model.lower() or "migan" in model.lower()) else "best"
        _run_bridge([
            bridge,
            "--model", str(weights),
            "--image", str(inp),
            "--mask", str(mask),
            "--output", str(out_path),
            "--mode", mode,
        ])


def _generate_hidream(model: str, prompt: str, out_path: Path, width: int, height: int, steps: int) -> None:
    # Fail closed BEFORE downloading any remote snapshot or touching model scripts.
    eff_rev = getattr(_args, "revision", "") or None
    _authorize_mlx_model(model, revision=eff_rev, require_model_scripts=True)
    model_path = _snapshot_path(model, revision=eff_rev, require_model_scripts=True)
    script = model_path / "scripts" / "hidream_o1" / "generate_hidream_o1_mlx.py"
    if not script.exists():
        raise HTTPException(500, f"HiDream generator script not found in snapshot: {script}")
    # Enforce symlink confinement and optional SHA-256 verification before exec.
    _authorize_mlx_model(
        model,
        revision=eff_rev,
        require_model_scripts=True,
        script_path=script,
        script_root=model_path,
    )
    cmd = [
        sys.executable,
        str(script),
        "--model-path",
        str(model_path),
        f"--prompt={prompt}",
        "--output",
        str(out_path),
        "--width",
        str(width),
        "--height",
        str(height),
        "--num-inference-steps",
        str(steps),
        "--no-snap-resolution",
    ]
    env = os.environ.copy()
    proc = subprocess.run(cmd, env=env, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "HiDream generator failed").strip()
        raise HTTPException(500, detail[-4000:])


def _generate_boogu(model: str, prompt: str, out_path: Path, width: int, height: int, steps: int) -> None:
    vlm_model_raw = (getattr(_args, "vlm_model", "") or os.environ.get("ODYSSEUS_MLX_IMAGE_VLM_MODEL") or "").strip()
    if not vlm_model_raw:
        raise HTTPException(
            422,
            "This MLX image pipeline requires a companion vision-language model. "
            "Relaunch with --vlm-model <repo_or_path> or set ODYSSEUS_MLX_IMAGE_VLM_MODEL.",
        )
    vlm_ref, _, _ = _authorize_mlx_model(
        vlm_model_raw,
        revision=getattr(_args, "vlm_revision", "") or None,
    )
    model_path = _snapshot_path(model)
    try:
        from boogu_image_mlx.pipeline_mlx import BooguImagePipeline
        from PIL import Image
    except Exception as e:
        raise HTTPException(
            503,
            "Boogu MLX serving requires boogu-image-mlx in the launch Python. "
            "Install with: python -m pip install -U git+https://github.com/xocialize/boogu-image-mlx.git",
        ) from e

    try:
        pipe = BooguImagePipeline.from_pretrained(
            str(model_path),
            vlm_ref.canonical,
        )
        img = pipe.generate(
            prompt,
            height=height,
            width=width,
            steps=steps,
            guidance=3.5,
        )
        Image.fromarray(img).save(out_path)
    except Exception as e:
        raise HTTPException(500, f"Boogu MLX generation failed: {e}") from e


@app.get("/v1/models")
def list_models():
    return {"data": [{"id": _args.model, "object": "model", "owned_by": "local"}]}


@app.post("/v1/images/generations")
def generate(req: ImageRequest):
    if "\x00" in (req.prompt or ""):
        raise HTTPException(400, "Prompt must not contain NUL bytes")
    # The served model is the one this process was launched with. `req.model`
    # is accepted for OpenAI wire compatibility and ignored, matching
    # scripts/diffusion_server.py: honouring it would let a caller point the
    # generator at any local directory or Hugging Face repo, and the HiDream
    # branch runs a python script from inside that directory.
    ref, _, policy = _authorize_mlx_model(
        _args.model,
        revision=getattr(_args, "revision", "") or None,
    )
    model = ref.canonical
    width, height = _size(req.size)
    out_images = []
    count = max(1, min(int(req.n or 1), 4))
    for _ in range(count):
        with tempfile.TemporaryDirectory(prefix="odysseus-mlx-image-") as td:
            out_path = Path(td) / "image.png"
            if _is_hidream(model):
                _generate_hidream(model, req.prompt, out_path, width, height, _steps(req.quality))
            elif _is_boogu(model):
                _generate_boogu(model, req.prompt, out_path, width, height, _steps(req.quality))
            elif _is_lama_inpaint(model) or _is_ddcolor(model):
                raise _unsupported_swift_mlx_runtime(model)
            else:
                base_model, lora_style, lora_paths = _validate_mflux_options(policy)
                cli = _cli_for_model(model)
                cli_path = _resolve_cli(cli)
                if not cli_path:
                    raise HTTPException(
                        503,
                        f"{cli} not found in PATH or next to {sys.executable}. Install the MLX image runtime with: python3 -m pip install -U mflux",
                    )
                cmd = [
                    cli_path,
                    "--model",
                    model,
                    f"--prompt={req.prompt}",
                    "--steps",
                    str(_steps(req.quality)),
                    "--output",
                    str(out_path),
                ]
                if base_model:
                    cmd += ["--base-model", base_model]
                if lora_style:
                    cmd += ["--lora-style", lora_style]
                if lora_paths:
                    cmd += ["--lora-paths", *lora_paths]
                lora_scales = _valid_numbers(_args.lora_scales)
                if lora_scales:
                    cmd += ["--lora-scales", *lora_scales]
                if "qwen" not in model.lower():
                    cmd += ["--width", str(width), "--height", str(height)]
                env = os.environ.copy()
                if policy.offline:
                    env["HF_HUB_OFFLINE"] = "1"
                proc = subprocess.run(cmd, env=env, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                if proc.returncode != 0:
                    detail = (proc.stderr or proc.stdout or f"{cli} failed").strip()
                    logger.error("MLX image command failed (%s): %s\n%s", proc.returncode, " ".join(cmd), detail[-4000:])
                    raise HTTPException(500, detail[-4000:])
            if not out_path.exists():
                raise HTTPException(500, f"MLX image generator completed but did not write {out_path}")
            b64 = base64.b64encode(out_path.read_bytes()).decode("ascii")
            out_images.append({"b64_json": b64})
    return {"created": 0, "data": out_images}


@app.post("/v1/images/edits")
async def edit_image(
    image: UploadFile = File(...),
    mask: UploadFile | None = File(None),
    prompt: str = Form(""),
    model: str = Form(""),
    n: int = Form(1),
    size: str = Form("1024x1024"),
    response_format: str = Form("b64_json"),
):
    active_model = _args.model  # pinned; see generate()
    if _is_lama_inpaint(active_model) or _is_ddcolor(active_model):
        image_raw = await image.read()
        mask_raw = await mask.read() if mask is not None else None
        out_images = []
        count = max(1, min(int(n or 1), 4))
        for _ in range(count):
            with tempfile.TemporaryDirectory(prefix="odysseus-mlx-edit-") as td:
                out_path = Path(td) / "image.png"
                if _is_ddcolor(active_model):
                    _run_ddcolor_bridge(active_model, image_raw, out_path)
                else:
                    _run_inpaint_bridge(active_model, image_raw, mask_raw, out_path)
                if not out_path.exists():
                    raise HTTPException(500, f"MLX Swift bridge completed but did not write {out_path}")
                out_images.append({"b64_json": base64.b64encode(out_path.read_bytes()).decode("ascii")})
        return {"created": 0, "data": out_images}
    raise HTTPException(
        422,
        "This MLX image endpoint supports text-to-image generation only. "
        "Use /v1/images/generations, or serve an edit/img2img-capable model.",
    )


@app.post("/v1/images/harmonize")
def harmonize_image(req: HarmonizeRequest):
    active_model = _args.model
    if _is_lama_inpaint(active_model) or _is_ddcolor(active_model):
        try:
            image_raw = base64.b64decode(req.image.split(",", 1)[-1])
            mask_b64 = req.body_mask or req.mask
            mask_raw = base64.b64decode(mask_b64.split(",", 1)[-1]) if mask_b64 else None
        except Exception as e:
            raise HTTPException(400, f"Invalid base64 image payload: {e}") from e
        with tempfile.TemporaryDirectory(prefix="odysseus-mlx-harmonize-") as td:
            out_path = Path(td) / "image.png"
            if _is_ddcolor(active_model):
                _run_ddcolor_bridge(active_model, image_raw, out_path)
            else:
                _run_inpaint_bridge(active_model, image_raw, mask_raw, out_path)
            if not out_path.exists():
                raise HTTPException(500, f"MLX Swift bridge completed but did not write {out_path}")
            return {"image": base64.b64encode(out_path.read_bytes()).decode("ascii")}
    raise HTTPException(
        422,
        "This MLX image endpoint supports text-to-image generation only. "
        "Use /v1/images/generations, or serve an edit/img2img-capable model.",
    )


def main() -> None:
    global _args
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", required=True)
    parser.add_argument("--revision", default="")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8100)
    parser.add_argument("--steps", type=int, default=0)
    parser.add_argument("--width", type=int, default=1024)
    parser.add_argument("--height", type=int, default=1024)
    parser.add_argument("--base-model", default="")
    parser.add_argument("--lora-style", default="")
    parser.add_argument("--lora-paths", nargs="*", default=[])
    parser.add_argument("--lora-scales", nargs="*", default=[])
    parser.add_argument("--vlm-model", default="")
    parser.add_argument("--vlm-revision", default="")
    parser.add_argument("--trust-policy", default="")
    parser.add_argument("--allowlist-model", action="append", default=[])
    parser.add_argument("--enforce-allowlist", action="store_true")
    parser.add_argument("--allowed-model-root", action="append", default=[])
    parser.add_argument("--allow-model-scripts", action="store_true")
    parser.add_argument("--offline", action="store_true")
    parser.add_argument("--allowed-host", action="append", default=[])
    parser.add_argument("--allowed-origin", action="append", default=[])
    _args = parser.parse_args()

    try:
        ref, _, policy = _authorize_mlx_model(
            _args.model,
            revision=_args.revision or None,
            require_model_scripts=_is_hidream(_args.model),
        )
        _validate_mflux_options(policy)
        if _args.vlm_model:
            _authorize_mlx_model(_args.vlm_model, revision=_args.vlm_revision or None)
    except HTTPException as exc:
        logger.error("MLX model trust policy rejected launch configuration: %s", exc.detail)
        sys.exit(2)

    final_hosts = _compute_allowed_hosts(_args.host, _args.allowed_host)
    final_origins = _compute_cors_origins(_args.allowed_origin)
    _configure_security_middleware(app, final_hosts, final_origins)
    uvicorn.run(app, host=_args.host, port=_args.port)


if __name__ == "__main__":
    main()
