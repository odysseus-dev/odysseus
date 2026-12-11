# Model-Loading Trust Policy (`model_trust_policy.json`)

Odysseus enforces operator-controlled trust boundaries before loading remote or
local model repositories, model-bundled Python scripts, or `.pth` checkpoints.

## Core Security Invariants

1. **No metadata-driven code execution:** `model_index.json` (`_class_name`),
   custom pipeline hooks, and model-bundled scripts (such as HiDream MLX
   `generate_hidream_o1_mlx.py`) never enable `trust_remote_code=True` or script
   execution automatically.
2. **Fail-closed identifier normalization:** Model identifiers must be either a
   canonical two-segment Hugging Face repository ID (`owner/repo`) or an
   explicit absolute local filesystem path. Option-like values (`-...`),
   URLs/schemes (`https://...`, `file://...`), aliases (`sdxl`, `flux`),
   relative traversal (`./`, `../`, `~/`), and control/NUL characters are
   rejected.
3. **Revision-pinned remote trust:** Authorizing `allow_remote_code` or
   `allow_model_scripts` for a remote repository requires an exact 40-character
   hexadecimal Git commit SHA (`revision`).
4. **Verified `.pth` checkpoints:** Real-ESRGAN and GFPGAN checkpoints fail
   closed unless an operator pins their verified 64-character SHA-256 digest.
   Checkpoints are stored in a private `0o700` directory under
   `data/model_cache/` and loaded inside a thread-safe `torch.load(...,
   weights_only=True)` guard.

## Checkpoint Provenance and Fail-Closed Policy (S1 / M-14)

The seven registered gallery checkpoints have no verified built-in SHA-256
pins. See [the gallery artifact register](gallery-checkpoint-provenance.md)
for release identities, metadata and local runtime qualification. Odysseus
does not trust first downloads or mutable release tags as integrity evidence.

To enable Real-ESRGAN denoise/upscale or GFPGAN face restoration, an operator
must verify each release artifact out-of-band and pin its 64-character SHA-256
digest via `data/model_trust_policy.json` or the matching environment variable:

- `realesr-general-x4v3` (`ODYSSEUS_CHECKPOINT_SHA256_REALESR_GENERAL_X4V3`):
  `https://github.com/xinntao/Real-ESRGAN/releases/download/v0.2.5.0/realesr-general-x4v3.pth`
- `realesrgan-x4plus` (`ODYSSEUS_CHECKPOINT_SHA256_REALESRGAN_X4PLUS`):
  `https://github.com/xinntao/Real-ESRGAN/releases/download/v0.1.0/RealESRGAN_x4plus.pth`
- `gfpgan-v1.4` (`ODYSSEUS_CHECKPOINT_SHA256_GFPGAN_V1_4`):
  `https://github.com/TencentARC/GFPGAN/releases/download/v1.3.0/GFPGANv1.4.pth`
- `realesr-general-wdn-x4v3` (`ODYSSEUS_CHECKPOINT_SHA256_REALESR_GENERAL_WDN_X4V3`): weak-denoise interpolation checkpoint.
- `facexlib-retinaface-resnet50` (`ODYSSEUS_CHECKPOINT_SHA256_FACEXLIB_RETINAFACE_RESNET50`): face detection.
- `facexlib-parsenet` (`ODYSSEUS_CHECKPOINT_SHA256_FACEXLIB_PARSENET`): face parsing.
- `rembg-u2net` (`ODYSSEUS_CHECKPOINT_SHA256_REMBG_U2NET`): U2Net ONNX background removal.

Denoise requires both general and weak-denoise checkpoints. GFPGAN requires
all three face checkpoints. RemBG requires the U2Net pin, including for agent
image editing. The legacy RMBG-1.4 remote-code fallback is not enabled by a
model allowlist entry alone: its complete code/weight chain must first be
qualified. Missing pins or offline cache misses are availability failures;
digest mismatch, symlink rejection and invalid trust policy are not.

## Policy File Location and Schema

Place the policy file at `data/model_trust_policy.json` (or specify
`ODYSSEUS_MODEL_TRUST_POLICY=/path/to/policy.json` or `--trust-policy`):

```json
{
  "version": 1,
  "enforce_allowlist": false,
  "offline": false,
  "allow_pickle_weights": false,
  "allowed_local_roots": [
    "/mnt/models"
  ],
  "models": [
    {
      "path": "/mnt/models/hidream-o1-mlx",
      "allow_remote_code": false,
      "allow_model_scripts": true,
      "script_sha256": "<optional-64-hex-sha256>"
    }
  ],
  "checkpoints": {
    "realesrgan-x4plus": {
      "sha256": "<64-hex-sha256-of-verified-RealESRGAN_x4plus.pth>"
    },
    "realesr-general-x4v3": {
      "sha256": "<64-hex-sha256-of-verified-realesr-general-x4v3.pth>"
    },
    "gfpgan-v1.4": {
      "sha256": "<64-hex-sha256-of-verified-GFPGANv1.4.pth>"
    },
    "realesr-general-wdn-x4v3": {
      "sha256": "<verified-64-hex-sha256>"
    },
    "facexlib-retinaface-resnet50": {
      "sha256": "<verified-64-hex-sha256>"
    },
    "facexlib-parsenet": {
      "sha256": "<verified-64-hex-sha256>"
    },
    "rembg-u2net": {
      "sha256": "<verified-64-hex-sha256>"
    }
  }
}
```

## Environment Variables and CLI Overrides

- `ODYSSEUS_MODEL_TRUST_POLICY` / `--trust-policy`: Path to policy JSON.
- `ODYSSEUS_MODEL_TRUST_ENFORCE_ALLOWLIST=1` / `--enforce-allowlist`: Restrict
  all loads to models listed in `models`.
- `ODYSSEUS_MODEL_ALLOWLIST` / `--allowlist-model`: Comma-separated or repeated
  entries of `owner/repo@<40-hex-sha>` or `/abs/path`.
- `ODYSSEUS_ALLOWED_LOCAL_MODEL_ROOTS` / `--allowed-model-root`: Confine local
  model paths (after symlink resolution) under explicit root directories.
- `ODYSSEUS_OFFLINE_MODELS=1` / `HF_HUB_OFFLINE=1` / `--offline`: Enforce
  `local_files_only=True` and disallow remote downloads.
- `ODYSSEUS_ALLOW_PICKLE_WEIGHTS=1` / `--allow-pickle-weights`: Opt in to
  legacy `.ckpt`/`.bin` single-file or LoRA weights (default: `.safetensors`
  only).
- The seven `ODYSSEUS_CHECKPOINT_SHA256_*` variables listed above pin verified gallery checkpoint digests.

## Standalone Remote-Host Deployments (Cookbook SCP / Heredoc)

When `scripts/diffusion_server.py` or `scripts/mlx_image_server.py` is copied
standalone to a remote host without `src/model_trust.py`, stock models load
safely with `trust_remote_code=False`, identifier validation, and sanitized
logging. Any configuration requiring `--trust-policy`, `--allowlist-model`,
`--enforce-allowlist`, `--trust-remote-code`, or `--allow-model-scripts` fails
closed until `src/model_trust.py` is available on `PYTHONPATH`.
