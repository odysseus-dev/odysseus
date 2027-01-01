# src/chat_handler.py
"""Handler for chat endpoint operations."""
import os
import asyncio
import logging
from typing import Dict, List, Optional, Any

from fastapi import HTTPException

from src.constants import (
    DEFAULT_TEMPERATURE,
    DEFAULT_MAX_TOKENS,
    UPLOAD_DIR,
)
from core.models import ChatMessage
from src.chat_helpers import extract_urls, model_supports_vision
from src.document_processor import build_user_content, analyze_image_with_vl_result
from src.model_context import estimate_tokens, get_context_length_known
from src.path_confinement import confine
from src.prompt_security import UNTRUSTED_CONTEXT_POLICY
from src.caption_source import VISION, cache_fallback, read_cache_kind, vision_source, write_cache_kind
from src.youtube_handler import (
    is_youtube_url,
    extract_youtube_id,
    extract_transcript_async,
    fetch_youtube_comments,
    build_youtube_context_messages,
)

logger = logging.getLogger(__name__)


async def _local_ocr_text(path: str) -> str | None:
    """Best-effort local OCR for images when no VL description is usable.

    Returns empty text when OCR ran but found nothing, and None when OCR could
    not run at all, so callers do not report a failed read as an empty image.
    """
    try:
        from src.agent_tools.ocr_engine import extract_image_text

        timeout = float(os.getenv("ODYSSEUS_OCR_TIMEOUT", "20"))
        result = await asyncio.wait_for(
            asyncio.to_thread(extract_image_text, path), timeout=timeout
        )
        return str((result or {}).get("text") or "").strip()
    except Exception as exc:
        logger.warning("local OCR fallback failed: %s", exc)
        return None


def _vision_cache_path(att_id: str) -> str:
    """Where the OCR/vision text of an upload is kept. Raises outside that folder."""
    return confine(os.path.join(UPLOAD_DIR, ".vision"), f"{att_id}.txt", allow_root=False)


def _read_vision_cache(att_id: str) -> str:
    """Saved OCR/vision text, or an empty string when there is none."""
    try:
        with open(_vision_cache_path(att_id), encoding="utf-8") as fh:
            return fh.read().strip()
    except (OSError, ValueError):
        return ""


def _cached_caption_fallback(att_id: str, owner: Optional[str]) -> str:
    """Author for a gallery row that has none yet, from the cached text's kind."""
    try:
        return cache_fallback(read_cache_kind(_vision_cache_path(att_id)), owner)
    except ValueError:
        return ""


def _write_vision_cache(att_id: str, text: str) -> None:
    """Persist vision-model or OCR text so the attachment editor can show and edit it."""
    try:
        path = _vision_cache_path(att_id)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text or "")
        write_cache_kind(path, VISION)
    except Exception as exc:
        logger.warning("Failed to write vision cache for %s: %s", att_id, exc)


def _sync_upload_vision_to_gallery(file_info: Dict[str, Any], owner: Optional[str], text: str,
                                   source: Optional[str] = "", fallback: str = "") -> None:
    file_hash = (file_info or {}).get("hash")
    if not file_hash or not text:
        return
    try:
        from core.database import GalleryImage, SessionLocal
        db = SessionLocal()
        try:
            q = db.query(GalleryImage).filter(
                GalleryImage.file_hash == file_hash,
                GalleryImage.is_active == True,  # noqa: E712
            )
            if owner:
                q = q.filter(GalleryImage.owner == owner)
            img = q.first()
            if not img:
                return
            img.caption = text.strip()
            if source is not None:
                img.caption_source = source
            elif not img.caption_source:
                img.caption_source = fallback
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()
    except Exception as e:
        logger.warning("Failed to sync upload vision text to gallery: %s", e)


class ChatHandler:
    """Handles chat operations for both streaming and non-streaming endpoints."""

    def __init__(
        self,
        session_manager,
        memory_manager,
        chat_processor,
        research_handler,
        preset_manager,
        upload_handler,
    ):
        self.session_manager = session_manager
        self.memory_manager = memory_manager
        self.chat_processor = chat_processor
        self.research_handler = research_handler
        self.preset_manager = preset_manager
        self.upload_handler = upload_handler

    # ------------------------------------------------------------------
    # Preset helpers
    # ------------------------------------------------------------------

    def validate_and_extract_preset(self, preset_id: Optional[str]) -> tuple:
        """Returns (temperature, max_tokens, preset_system_prompt, character_name, persona_memory, persona_memory_schema)."""
        if preset_id and preset_id not in self.preset_manager.presets:
            raise HTTPException(400, f"Invalid preset_id: {preset_id}")

        temperature = DEFAULT_TEMPERATURE
        max_tokens = DEFAULT_MAX_TOKENS
        preset_system_prompt = None
        character_name = ""
        persona_memory = ""
        persona_memory_schema = "general"

        if preset_id and preset_id in self.preset_manager.presets:
            preset = self.preset_manager.presets[preset_id]
            if preset.get("enabled") is False:
                logger.info(f"Preset {preset_id} is disabled, using defaults")
                return temperature, max_tokens, preset_system_prompt, character_name, persona_memory, persona_memory_schema
            if preset.get("system_prompt"):
                preset_system_prompt = preset["system_prompt"]
            character_name = preset.get("character_name", "")
            persona_memory = preset.get("persona_memory", "") or ""
            _schema = preset.get("persona_memory_schema", "general")
            persona_memory_schema = _schema if _schema in {"general", "health"} else "general"
            if character_name:
                name_line = f"Your name is {character_name}."
                if preset_system_prompt:
                    preset_system_prompt = f"{name_line} {preset_system_prompt}"
                else:
                    preset_system_prompt = name_line
            if "temperature" in preset:
                temperature = preset["temperature"]
            if "max_tokens" in preset:
                max_tokens = preset["max_tokens"]

        logger.info(f"Preset {preset_id}: temp={temperature}, max_tokens={max_tokens}")
        return temperature, max_tokens, preset_system_prompt, character_name, persona_memory, persona_memory_schema

    # ------------------------------------------------------------------
    # Preprocessing — shared between /api/chat and /api/chat_stream
    # ------------------------------------------------------------------

    async def preprocess_message(
        self,
        message: str,
        att_ids: List[str],
        sess,
        auto_opened_docs: Optional[List[Dict[str, Any]]] = None,
        allow_tool_preprocessing: bool = True,
        *,
        system_prompt: Optional[str] = None,
        history_messages: Optional[List[Dict[str, Any]]] = None,
        extra_context_messages: Optional[List[Dict[str, Any]]] = None,
        context_resolution: Any = None,
    ) -> tuple:
        """
        Common preprocessing for both chat endpoints.

        Returns (enhanced_message, user_content, text_for_context, youtube_transcripts, attachment_meta)

        If `auto_opened_docs` is provided, server-side document auto-creation
        (e.g. from an attached fillable PDF) appends entries describing the
        new doc so the caller can announce it to the frontend before streaming.
        """
        enhanced_message = message
        attachment_meta: List[Dict[str, Any]] = []

        # Collect pasted YouTube links from the original user message before
        # attachment/vision annotations are appended, and fetch them.
        urls = extract_urls(enhanced_message) if allow_tool_preprocessing else []
        youtube_targets = []
        for url in urls:
            if is_youtube_url(url):
                video_id = extract_youtube_id(url)
                if video_id:
                    youtube_targets.append((url, video_id))

        youtube_entries: List[Dict[str, Any]] = []
        for url, video_id in youtube_targets:
            logger.info(f"Processing YouTube URL: {url}")
            transcript_task = extract_transcript_async(url, video_id)
            comments_task = fetch_youtube_comments(video_id)
            transcript_data, comments_data = await asyncio.gather(
                transcript_task, comments_task
            )
            youtube_entries.append({
                "url": url,
                "video_id": video_id,
                "transcript_data": transcript_data,
                "comments_data": comments_data,
                "title": comments_data.get("title", ""),
                "channel": comments_data.get("channel", ""),
            })

        # Resolve uploads once with the session owner. Attachment IDs are
        # bearer-like references; never trust them without an owner check.
        files_by_id: Dict[str, Dict] = {}
        owner = getattr(sess, "owner", None)
        effective_att_ids = att_ids if allow_tool_preprocessing else []
        if effective_att_ids:
            for att_id in effective_att_ids:
                fi = self.upload_handler.resolve_upload(att_id, owner=owner)
                if fi:
                    files_by_id[att_id] = fi

            for att_id in effective_att_ids:
                fi = files_by_id.get(att_id)
                if fi:
                    attachment_meta.append({
                        "id": fi["id"],
                        "name": fi.get("name") or fi.get("original_name") or fi["id"],
                        "mime": fi.get("mime", ""),
                        "size": fi.get("size", 0),
                        "checksum_sha256": fi.get("checksum_sha256") or fi.get("hash"),
                        "created_at": fi.get("created_at") or fi.get("uploaded_at"),
                        "width": fi.get("width"),
                        "height": fi.get("height"),
                    })

        # Analyze images only when attachment preprocessing is actually
        # allowed. The vision capability check can probe local model endpoints,
        # so guide-only/no-tools turns must not reach it.
        vision_enabled = False
        main_is_vision = False
        if effective_att_ids:
            from src.settings import get_setting
            vision_enabled = get_setting("vision_enabled", True)
            if vision_enabled:
                from src.owner_identity import auth_disabled
                sess_owner = getattr(sess, "owner", None)
                if not sess_owner and not auth_disabled():
                    sess_owner = ""
                main_is_vision = await asyncio.to_thread(
                    model_supports_vision,
                    sess.model or "",
                    getattr(sess, "endpoint_url", "") or "",
                    sess_owner,
                )

        if effective_att_ids and not vision_enabled:
            # Vision is off, so no pixels are sent to any model. Local OCR is
            # still useful: give the text-only model whatever text the image
            # contains, and be explicit that it is OCR, not a visual read.
            meta_by_id = {m["id"]: m for m in attachment_meta}
            for att_id in effective_att_ids:
                file_info = files_by_id.get(att_id)
                if file_info and self.upload_handler.is_image_file(
                    file_info["name"], file_info.get("mime", "")
                ):
                    _ocr_text = await _local_ocr_text(file_info["path"])
                    if _ocr_text:
                        _desc = (
                            "[Local OCR text (vision is disabled, so the chat model "
                            "cannot see this image). Text extracted from the image:]\n"
                            + _ocr_text
                        )
                    else:
                        _desc = "[Local OCR found no readable text in this image.]"
                    _write_vision_cache(att_id, _desc)
                    enhanced_message = f"{enhanced_message}\n\n[Image: {file_info['name']}]\n{_desc}"
                    _m = meta_by_id.get(att_id)
                    if _m is not None:
                        _m["vision"] = _desc
                        _m["vision_model"] = "local-ocr"

        if effective_att_ids and vision_enabled:
            meta_by_id = {m["id"]: m for m in attachment_meta}
            for att_id in effective_att_ids:
                file_info = files_by_id.get(att_id)
                if file_info and self.upload_handler.is_image_file(
                    file_info["name"], file_info.get("mime", "")
                ):
                    if main_is_vision:
                        # Main model can see images — just note it, image is passed via build_user_content.
                        enhanced_message = f"{enhanced_message}\n\n[Image attached: {file_info['name']}]"
                        _m = meta_by_id.get(att_id)
                        if _m is not None:
                            _m["vision_model"] = sess.model or ""
                        # If the user has hand-edited the OCR/caption via the
                        # chat attachment dropdown, fold it in as an explicit
                        # hint so even vision-capable models respect the
                        # correction (otherwise the model would silently use
                        # whatever it reads from the pixels).
                        _vtext = _read_vision_cache(att_id)
                        if _vtext:
                            enhanced_message += f"\n[User-corrected caption / OCR for this image — treat as authoritative]:\n{_vtext}"
                            _sync_upload_vision_to_gallery(file_info, owner, _vtext, None,
                                                           _cached_caption_fallback(att_id, owner))
                            _m = meta_by_id.get(att_id)
                            if _m is not None:
                                _m["vision"] = _vtext
                    else:
                        # Main model is text-only — use VL model for description.
                        # Prefer the cached/user-edited text in UPLOAD_DIR/.vision/{id}.txt
                        # so a manual correction (via the chat attachment dropdown's
                        # editable textarea) overrides what the vision model would say.
                        vl_desc = None
                        vl_model = get_setting("vision_model", "") or ""
                        cached_desc = _read_vision_cache(att_id)
                        if cached_desc and not cached_desc.startswith("["):
                            vl_desc = cached_desc
                            _sync_upload_vision_to_gallery(file_info, owner, vl_desc, None,
                                                           _cached_caption_fallback(att_id, owner))
                        if not vl_desc:
                            vl_result = analyze_image_with_vl_result(file_info["path"], owner=owner)
                            vl_desc = vl_result.get("text", "")
                            vl_model = vl_result.get("model", "")
                            if vl_desc and not vl_desc.startswith("["):
                                _write_vision_cache(att_id, vl_desc)
                                _sync_upload_vision_to_gallery(file_info, owner, vl_desc, vision_source(vl_model))
                        if not vl_desc or vl_desc.startswith("["):
                            # No usable vision description. Fall back to local
                            # OCR and label it clearly so the text-only model
                            # knows it is reading extracted text, not pixels.
                            _ocr_text = await _local_ocr_text(file_info["path"])
                            if _ocr_text:
                                vl_desc = (
                                    "[Local OCR text (the chat model cannot see this image). "
                                    "Text extracted from the image:]\n" + _ocr_text
                                )
                            elif _ocr_text is not None:
                                vl_desc = "[Local OCR found no readable text in this image.]"
                            else:
                                vl_desc = ""
                            if vl_desc:
                                vl_model = "local-ocr"
                                _write_vision_cache(att_id, vl_desc)
                        enhanced_message = f"{enhanced_message}\n\n[Image: {file_info['name']}]\n"
                        if vl_desc:
                            if vl_desc.startswith("["):
                                enhanced_message += vl_desc
                            else:
                                # A separate vision call wrote this, but the chat model sees
                                # one message and answers the prose as if the user wrote it
                                # (#5573). Label it below the marker line; the client strips
                                # the block by matching `[Image: <name>]\n`.
                                enhanced_message += f"[Image description - context only, not part of the user's message]:\n{vl_desc}"
                        # Surface the description to the client live so it renders as a
                        # collapsible "image description" on the user bubble (not just
                        # after a refresh that re-parses the stored message).
                        _m = meta_by_id.get(att_id)
                        if _m is not None:
                            _m["vision"] = vl_desc
                            _m["vision_model"] = vl_model

        user_content = build_user_content(
            enhanced_message, effective_att_ids, UPLOAD_DIR, self.upload_handler,
            session_id=getattr(sess, "id", None),
            auto_opened_docs=auto_opened_docs,
            owner=owner,
            resolved_uploads=files_by_id,
        )

        # Strip image_url entries for text-only models (VL description is already in the text)
        if not vision_enabled and isinstance(user_content, list):
            text_parts = [
                item.get("text", "") for item in user_content
                if isinstance(item, dict) and item.get("type") == "text"
            ]
            user_content = "\n".join(text_parts).strip() if text_parts else enhanced_message
        elif not main_is_vision and isinstance(user_content, list):
            text_parts = [
                item.get("text", "") for item in user_content
                if isinstance(item, dict) and item.get("type") == "text"
            ]
            user_content = "\n".join(text_parts).strip() if text_parts else enhanced_message

        # Extract text portion for naming / context
        if isinstance(user_content, list):
            text_for_context = next(
                (item["text"] for item in user_content if item.get("type") == "text"),
                enhanced_message,
            )
        else:
            text_for_context = user_content

        # Size pasted YouTube transcripts and comments against the model's
        # remaining context window (after system prompt, history, user message,
        # and answer reserve). Keep the 8,000-char fallback if window is unknown.
        youtube_transcripts: List[str] = []
        if youtube_entries:
            context_length, context_known = await self._resolve_youtube_context_window(
                sess, context_resolution=context_resolution
            )
            used_tokens = self._estimate_non_youtube_tokens(
                sess=sess,
                user_content=user_content,
                system_prompt=system_prompt,
                history_messages=history_messages,
                extra_context_messages=extra_context_messages,
            )
            youtube_transcripts = build_youtube_context_messages(
                youtube_entries,
                context_length=context_length,
                context_known=context_known,
                used_tokens=used_tokens,
            )

        return enhanced_message, user_content, text_for_context, youtube_transcripts, attachment_meta

    async def _resolve_youtube_context_window(
        self,
        sess,
        *,
        context_resolution: Any = None,
    ) -> tuple[int, bool]:
        if context_resolution is not None:
            limit = int(getattr(context_resolution, "budget_limit", 0) or 0)
            return (limit, True) if limit > 0 else (0, False)

        endpoint_url = getattr(sess, "endpoint_url", "") or ""
        model = getattr(sess, "model", "") or ""
        if not endpoint_url and not model:
            return 0, False

        try:
            ctx, known = await asyncio.to_thread(
                get_context_length_known, endpoint_url, model
            )
            return (int(ctx), bool(known)) if ctx and known else (0, False)
        except Exception as e:
            logger.debug("Failed to resolve context window for YouTube sizing: %s", e)
            return 0, False

    def _estimate_non_youtube_tokens(
        self,
        *,
        sess,
        user_content: Any,
        system_prompt: Optional[str] = None,
        history_messages: Optional[List[Dict[str, Any]]] = None,
        extra_context_messages: Optional[List[Dict[str, Any]]] = None,
    ) -> int:
        if history_messages is None:
            if hasattr(sess, "get_context_messages") and callable(sess.get_context_messages):
                history_messages = sess.get_context_messages()
            else:
                raw_hist = getattr(sess, "history", None) or []
                history_messages = [
                    m.to_dict() if hasattr(m, "to_dict") and callable(m.to_dict)
                    else (
                        dict(m) if isinstance(m, dict)
                        else {"role": getattr(m, "role", "user"), "content": getattr(m, "content", "")}
                    )
                    for m in raw_hist
                ]

        prompt_messages: List[Dict[str, Any]] = []
        if system_prompt:
            prompt_messages.append({"role": "system", "content": system_prompt})

        has_policy = any(
            isinstance(m, dict)
            and m.get("role") == "system"
            and m.get("content") == UNTRUSTED_CONTEXT_POLICY
            for m in (history_messages or [])
        )
        if not has_policy:
            prompt_messages.append({"role": "system", "content": UNTRUSTED_CONTEXT_POLICY})

        if extra_context_messages:
            prompt_messages.extend(m for m in extra_context_messages if isinstance(m, dict))
        if history_messages:
            prompt_messages.extend(m for m in history_messages if isinstance(m, dict))

        current_user_msg = {"role": "user", "content": user_content}
        if not (
            history_messages
            and isinstance(history_messages[-1], dict)
            and history_messages[-1].get("role") == "user"
            and history_messages[-1].get("content") == user_content
        ):
            prompt_messages.append(current_user_msg)

        tokens = estimate_tokens(prompt_messages)
        try:
            from src.context_compactor import _tool_activity_tokens
            tokens += _tool_activity_tokens(prompt_messages)
        except Exception:
            pass
        return tokens

    # ------------------------------------------------------------------
    # Session helpers
    # ------------------------------------------------------------------

    def update_session_name_if_needed(self, session, message: str):
        if not session.name:
            derived = " ".join(message.split()[:5])
            session.name = "Chat: " + derived if derived else "Chat"

    async def handle_memory_command(self, session, message: str) -> Optional[str]:
        """Process inline memory commands. Returns response string or None."""
        is_memory_cmd, memory_text = self.memory_manager.process_inline_memory_command(
            message
        )
        if is_memory_cmd and memory_text:
            from services.memory.remember import remember
            remember(self.memory_manager, None, memory_text, owner=getattr(session, "owner", None))

            session.add_message(ChatMessage("user", message))
            session.add_message(
                ChatMessage("assistant", f"Saved to memory: {memory_text}")
            )

            from src.database import update_session_last_accessed

            update_session_last_accessed(session.id)
            self.session_manager.save_sessions()
            return f"Saved to memory: {memory_text}"
        return None
