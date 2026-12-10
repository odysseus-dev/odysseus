"""Explicit local checkpoint adapters for gallery image operations.

The shared model_trust resolver owns integrity checks and cache placement.
These adapters never select a remote model or a default downloading session.
"""
from importlib.metadata import PackageNotFoundError, version

from src.model_trust import (
    CheckpointUnavailableError,
    ModelTrustError,
    load_model_trust_policy,
    resolve_verified_checkpoint,
    safe_torch_load_context,
)


def remove_background_verified(image):
    """Use rembg's explicit custom U2Net session, never its default downloader."""
    path = resolve_verified_checkpoint("rembg-u2net")
    from rembg import remove
    from rembg.sessions.u2net_custom import U2netCustomSession
    from onnxruntime import SessionOptions

    # Direct construction cannot silently fall back to the default session
    # (older rembg factories have different unknown-model behavior).
    session = U2netCustomSession("u2net_custom", SessionOptions(), model_path=str(path))
    return remove(image, session=session)


def load_verified_face_restorer():
    """Initialize the repository's pinned GFPGAN/facexlib wheel combination.

    GFPGAN 1.3.8 hardcodes a relative helper cache and does not accept a
    model_rootpath argument. Bind its existing inference method to explicitly
    initialized components instead. The facexlib helper constructor also
    contains download-on-cache-miss behavior, so construct its fixed
    configuration without that constructor. Unknown versions fail closed
    before constructing any model.
    """
    policy = load_model_trust_policy()
    paths = [
        resolve_verified_checkpoint(checkpoint_id, policy=policy).resolve()
        for checkpoint_id in (
            "gfpgan-v1.4", "facexlib-retinaface-resnet50", "facexlib-parsenet"
        )
    ]
    primary, detector, parser = paths
    if detector.parent != primary.parent or parser.parent != primary.parent:
        raise ModelTrustError("GFPGAN checkpoints must share the verified private cache")
    try:
        supported = version("gfpgan") == "1.3.8" and version("facexlib") == "0.3.0"
    except PackageNotFoundError:
        supported = False
    if not supported:
        raise CheckpointUnavailableError(
            "Verified face restoration requires GFPGAN 1.3.8 and facexlib 0.3.0 "
            "from the supported Cookbook wheel installation."
        )

    import numpy as np
    import torch
    from gfpgan import GFPGANer
    from gfpgan.archs.gfpganv1_clean_arch import GFPGANv1Clean
    from facexlib.utils.face_restoration_helper import FaceRestoreHelper
    from facexlib.detection.retinaface import RetinaFace
    from facexlib.parsing.parsenet import ParseNet

    # Reuse GFPGANer's inference implementation without invoking its constructor,
    # which would create the helper in an unverified relative cache.
    restorer = GFPGANer.__new__(GFPGANer)
    restorer.upscale = 1
    restorer.bg_upsampler = None
    restorer.device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    with safe_torch_load_context():
        restorer.gfpgan = GFPGANv1Clean(
            out_size=512, num_style_feat=512, channel_multiplier=2,
            decoder_load_path=None, fix_decoder=False, num_mlp=8,
            input_is_latent=True, different_w=True, narrow=1, sft_half=True,
        )
        # Fixed configuration from facexlib v0.3.0 FaceRestoreHelper.
        # Do not invoke either auto-downloading init_*_model function.
        helper = FaceRestoreHelper.__new__(FaceRestoreHelper)
        helper.template_3points = False
        helper.upscale_factor = 1
        helper.crop_ratio = (1, 1)
        helper.face_size = (512, 512)
        helper.face_template = np.array([
            [192.98138, 239.94708], [318.90277, 240.1936],
            [256.63416, 314.01935], [201.26117, 371.41043],
            [313.08905, 371.15118],
        ])
        helper.save_ext = "png"
        helper.pad_blur = False
        helper.device = restorer.device
        helper.use_parse = True
        helper.clean_all()
        helper.face_det = RetinaFace(
            network_name="resnet50", half=False, device=restorer.device
        )
        detector_state = torch.load(str(detector), map_location="cpu", weights_only=True)
        helper.face_det.load_state_dict(
            {key.removeprefix("module."): value for key, value in detector_state.items()},
            strict=True,
        )
        helper.face_det.eval()
        helper.face_det = helper.face_det.to(restorer.device)
        helper.face_parse = ParseNet(in_size=512, out_size=512, parsing_ch=19)
        helper.face_parse.load_state_dict(
            torch.load(str(parser), map_location="cpu", weights_only=True), strict=True
        )
        helper.face_parse.eval()
        helper.face_parse = helper.face_parse.to(restorer.device)
        restorer.face_helper = helper
        weights = torch.load(str(primary), map_location="cpu", weights_only=True)
        restorer.gfpgan.load_state_dict(
            weights["params_ema" if "params_ema" in weights else "params"], strict=True
        )
        restorer.gfpgan.eval()
        restorer.gfpgan = restorer.gfpgan.to(restorer.device)
    return restorer
