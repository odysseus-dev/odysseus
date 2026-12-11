# Gallery checkpoint provenance and qualification

Reviewed 2026-12-10 using the official GitHub REST release metadata and tagged
upstream loader source. The register identifies artifacts; it is not an
allowlist or proof that the artifacts are safe. No binary was downloaded or
deserialized in this investigation. No SHA-256 value is inferred from size,
name, tag, uploader, an unsigned first download or a mirror.

| Registry ID | Publisher repository / release tag | Release ID | Asset ID | Asset filename | Bytes | Uploader |
| --- | --- | ---: | ---: | --- | ---: | --- |
| realesr-general-x4v3 | xinntao/Real-ESRGAN v0.2.5.0 | 65167840 | 76259217 | realesr-general-x4v3.pth | 4885111 | xinntao |
| realesr-general-wdn-x4v3 | xinntao/Real-ESRGAN v0.2.5.0 | 65167840 | 78259470 | realesr-general-wdn-x4v3.pth | 4885111 | xinntao |
| realesrgan-x4plus | xinntao/Real-ESRGAN v0.1.0 | 46632549 | 40831506 | RealESRGAN_x4plus.pth | 67040989 | xinntao |
| gfpgan-v1.4 | TencentARC/GFPGAN v1.3.0 | 59459848 | 76823602 | GFPGANv1.4.pth | 348632874 | xinntao |
| facexlib-retinaface-resnet50 | xinntao/facexlib v0.1.0 | 44203948 | 38201344 | detection_Resnet50_Final.pth | 109497761 | xinntao |
| facexlib-parsenet | xinntao/facexlib v0.2.2 | 59435830 | 56701054 | parsing_parsenet.pth | 85331193 | xinntao |
| rembg-u2net | danielgatis/rembg v0.0.0 | 84129341 | 85857932 | u2net.onnx | 175997641 | danielgatis |

Release publication and asset update timestamps (UTC) from the same API:

| Asset ID | Release published | Asset created | Asset updated |
| ---: | --- | --- | --- |
| 76259217 | 2022-04-24T12:09:56Z | 2022-08-30T03:47:59Z | 2022-08-30T03:48:07Z |
| 78259470 | 2022-04-24T12:09:56Z | 2022-09-18T16:58:24Z | 2022-09-18T16:58:32Z |
| 40831506 | 2021-07-22T19:15:38Z | 2021-07-22T19:08:50Z | 2021-07-22T19:09:08Z |
| 76823602 | 2022-02-14T05:25:41Z | 2022-09-04T09:34:07Z | 2022-09-04T09:36:19Z |
| 38201344 | 2021-06-07T12:53:02Z | 2021-06-07T12:52:16Z | 2021-06-07T12:52:28Z |
| 56701054 | 2022-02-13T14:46:39Z | 2022-02-13T14:45:13Z | 2022-02-13T14:45:54Z |
| 85857932 | 2022-11-24T19:27:35Z | 2022-11-24T19:22:07Z | 2022-11-24T19:22:30Z |

For all seven assets the GitHub release response exposed `digest: null`.
All six releases reported `immutable: false`; tag references are not content
pins. No checksum or attestation attachment was identified in the inspected
release metadata. The upstream rembg v2.0.67 U2Net loader publishes MD5
`60024c5c889badc19c04ad937298a77b`; this is not acceptable as a SHA-256 pin.
No publisher signature or independent authoritative digest was established.

For reproduction, query the official GitHub API:
`GET /repos/{owner}/{repo}/releases/tags/{tag}` and
`GET /repos/{owner}/{repo}/releases/assets/{asset_id}`. The actual download
URL for each is the exact URL in CHECKPOINT_REGISTRY. Compare a separately
authenticated expected SHA-256 to downloaded bytes before allowing loading.
A self-computed digest of the first download alone is not provenance.

## Runtime dependencies

- Real-ESRGAN v0.3.0: the DNI loader takes a list of the two general-v3
  checkpoint paths and two weights. X4plus is a separate single-file load.
- GFPGAN v1.3.8 / facexlib v0.3.0: GFPGANer's stock constructor hardcodes a
  relative helper cache. The application initializes its clean architecture
  and helper with the verified private paths, then reuses upstream inference.
  The detector and parser are independent checkpoint loads. The adapter
  initializes the fixed facexlib helper state and directly loads detector and
  parser weights instead of calling its auto-downloading constructors.
  Unknown versions are not initialized. The supported wheel combination is
  the one pinned by the repository's native wheel build.
- rembg v2.0.67 source: U2Net's default session can download through pooch.
  The application instead constructs U2netCustomSession with the verified
  local ONNX path and supplies that session to remove. The agent tool uses
  the same adapter. No default rembg session may be selected.
- Legacy briaai/RMBG-1.4: Hugging Face lists model.pth, pytorch_model.bin and
  model.safetensors, plus config.json, MyConfig.py, briarmbg.py, MyPipe.py
  and supporting preprocessing/configuration files. ONNX variants are also
  published but were not used by the prior Transformers path. No approved
  snapshot or independent artifact digest was established. The prior
  automatic fallback is disabled even if its remote code was allowlisted:
  such authorization is not proof of complete model artifact integrity.
  The old ODYSSEUS_RMBG_MODEL and ODYSSEUS_RMBG_REVISION settings no longer
  select a gallery loader.

## Local qualification (not performed with real weights)

Use a disposable data directory, supported wheel versions, and the normal
trusted dependency installation procedure. Do not fetch checkpoints until
the operator has independently established their expected SHA-256 values.
Pin every artifact for the desired operation in model_trust_policy.json
under checkpoints.<registry-id>.sha256. Prepopulate the named private cache
or let the shared resolver fetch only pinned artifacts. Keep other policies
intact. Test in offline mode after staging the verified bytes.

```sh
python -m pytest tests/test_gallery_checkpoint_pipeline.py tests/test_model_loading_trust.py tests/test_gallery_image_bad_input.py tests/test_gallery_heavy_image_ops.py
```

With a local test instance and a non-sensitive test image, exercise denoise
at 0, 0.25, 1, upscale at 2x/4x, face enhancement with all three pins, and
background removal both through the editor and agent tool. Check decoded
PNG dimensions, alpha channel, visibly different denoise outputs, and
actual face restoration rather than the labelled PIL fallback. Capture
logs and network traces showing no dependency-initiated download.
Repeat after restart offline and after removing a pin, deleting a cache
file and replacing a fixture cache file with known non-model bytes. Verify
explicit unavailability versus integrity rejection; never fall back after
a digest rejection. Do not modify real production caches.

The basic face fallback uses Pillow only and is labelled non-AI.
Denoise and background removal do not fabricate an AI result when unavailable.
Basic canvas upscale is available only on explicit availability errors.
Actual hardware/model inference and the browser UI are independent gates.
