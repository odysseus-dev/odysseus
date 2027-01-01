# routes/tts_routes.py
"""
TTS API routes: multi-provider (local Kokoro, native xAI, OpenRouter GPT Audio,
OpenAI-compatible endpoint, browser).
"""

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import Response
from pydantic import BaseModel
import logging

from services.tts.tts_service import TTSError

logger = logging.getLogger(__name__)


def _caller_is_admin(request: Request) -> bool:
    """Return True when the caller is allowed to see admin-only TTS metadata."""
    from src.owner_identity import auth_disabled

    if auth_disabled():
        return True
    state = getattr(request, "state", None)
    if getattr(state, "api_token", False):
        return False
    user = getattr(state, "current_user", None)
    if not user:
        return False
    auth_mgr = getattr(getattr(request.app, "state", None), "auth_manager", None)
    if auth_mgr is None:
        from core.auth import get_auth_manager
        auth_mgr = get_auth_manager()
    return bool(auth_mgr and auth_mgr.is_admin(user))

class TTSRequest(BaseModel):
    text: str
    format: str = "audio"  # "audio" or "base64"

def setup_tts_routes(tts_service):
    """Setup TTS routes with the provided TTS service"""
    router = APIRouter(prefix="/api/tts", tags=["tts"])

    @router.get("/stats")
    async def get_tts_stats(request: Request):
        """Get TTS service statistics"""
        try:
            return tts_service.get_stats(include_admin_details=_caller_is_admin(request))
        except Exception as e:
            logger.error(f"Failed to get TTS stats: {e}")
            raise HTTPException(status_code=500, detail=str(e))

    @router.post("/synthesize")
    async def synthesize_speech(request: TTSRequest, http_request: Request):
        """Synthesize speech from text"""
        try:
            if not tts_service.available:
                raise HTTPException(
                    status_code=503,
                    detail={"message": "TTS service not available"}
                )
            
            if request.format == "base64":
                audio_b64 = tts_service.synthesize_to_base64(request.text)
                if not audio_b64:
                    raise HTTPException(
                        status_code=500,
                        detail={"message": "Synthesis failed"}
                    )
                return {"audio": audio_b64}
            
            else:  # audio format
                audio_data = tts_service.synthesize(request.text)
                if not audio_data:
                    raise HTTPException(
                        status_code=500,
                        detail={"message": "Synthesis failed"}
                    )
                
                # Detect format from magic bytes (MP3: ID3 tag or sync word ff e0+)
                is_mp3 = audio_data[:3] == b'ID3' or (len(audio_data) >= 2 and audio_data[0] == 0xff and (audio_data[1] & 0xe0) == 0xe0)
                mime = "audio/mpeg" if is_mp3 else "audio/wav"
                return Response(
                    content=audio_data,
                    media_type=mime,
                    headers={
                        "Content-Disposition": "inline; filename=speech.mp3" if "mpeg" in mime else "inline; filename=speech.wav"
                    }
                )
        
        except HTTPException:
            raise
        except TTSError as e:
            logger.warning("TTS synthesis error: %s", e)
            message = (
                str(e)
                if _caller_is_admin(http_request)
                else "Text-to-speech synthesis failed. Contact an administrator if this persists."
            )
            raise HTTPException(
                status_code=502,
                detail={"message": message}
            )
        except Exception as e:
            logger.error(f"Synthesis error: {e}", exc_info=True)
            message = (
                f"Synthesis failed: {str(e)}"
                if _caller_is_admin(http_request)
                else "Text-to-speech synthesis failed."
            )
            raise HTTPException(
                status_code=500,
                detail={"message": message}
            )

    @router.post("/clear-cache")
    async def clear_tts_cache():
        """Clear TTS cache"""
        try:
            tts_service.clear_cache()
            return {"success": True, "message": "Cache cleared"}
        except Exception as e:
            logger.error(f"Failed to clear cache: {e}")
            raise HTTPException(status_code=500, detail=str(e))

    return router
