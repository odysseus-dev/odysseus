"""Backup routes — export/import user data (memories, presets, settings, skills, preferences)."""

import json
import logging
import uuid
from datetime import datetime

from fastapi import APIRouter, HTTPException, Request, Response
from core.middleware import require_admin
from services.memory import MemoryStoreUnreadable
from src.auth_helpers import get_current_user
from src.settings import load_settings, save_settings, load_features, save_features

logger = logging.getLogger(__name__)


def _merge_by_id(current, incoming: list) -> list:
    """Merge a backed-up list (user templates, group presets) into the
    current one. The last saved entry wins for duplicate IDs, keeping the
    first entry's position. Incoming entries then override saved values.
    Invalid incoming IDs are rejected before the import writes any data;
    unrelated saved entries, including legacy malformed records, are kept."""
    merged, by_id = [], {}
    for item in current if isinstance(current, list) else []:
        item_id = item.get("id") if isinstance(item, dict) else None
        if isinstance(item_id, str) and item_id:
            if item_id in by_id:
                merged[by_id[item_id]] = item
                continue
            by_id[item_id] = len(merged)
        merged.append(item)
    for item in incoming:
        item_id = item.get("id") if isinstance(item, dict) else None
        if not isinstance(item_id, str) or not item_id:
            raise ValueError("Preset entries must have a non-empty string id")
        if item_id in by_id:
            merged[by_id[item_id]] = item
        else:
            by_id[item_id] = len(merged)
            merged.append(item)
    return merged


def setup_backup_routes(memory_manager, preset_manager, skills_manager) -> APIRouter:
    from fastapi import Depends
    from src.agent_runtime.authority import refuse_internal_tool_request
    router = APIRouter(tags=["backup"],
                       dependencies=[Depends(refuse_internal_tool_request)])

    @router.get("/api/export")
    async def export_data(request: Request):
        """Export all user data as a downloadable JSON file."""
        require_admin(request)
        user = get_current_user(request)

        # Memories (filtered by owner when auth is enabled)
        memories = memory_manager.load(owner=user)

        # Presets (shared across users — export all)
        presets = preset_manager.get_all()

        # Skills (filtered by owner when auth is enabled)
        skills = skills_manager.load(owner=user)

        # Settings
        settings = load_settings()

        # Feature flags
        features = load_features()

        # User preferences
        from routes.prefs_routes import _load_for_user
        preferences = _load_for_user(user)

        export_data = {
            "version": 1,
            "exported_at": datetime.now().isoformat(),
            "exported_by": user,
            "memories": memories,
            "presets": presets,
            "skills": skills,
            "settings": settings,
            "features": features,
            "preferences": preferences,
        }

        filename = f"odysseus_backup_{datetime.now().strftime('%Y%m%d_%H%M%S')}.json"
        return Response(
            content=json.dumps(export_data, indent=2, ensure_ascii=False),
            media_type="application/json",
            headers={"Content-Disposition": f"attachment; filename={filename}"},
        )

    @router.post("/api/import")
    async def import_data(request: Request):
        """Import user data from a previously exported JSON file. Merges with existing data."""
        require_admin(request)
        user = get_current_user(request)
        try:
            body = await request.json()
        except Exception:
            raise HTTPException(400, "Invalid JSON")

        if not isinstance(body, dict):
            raise HTTPException(400, "Expected a JSON object")

        # Validate and prepare preset lists before importing any other section,
        # so a malformed ID cannot fail after memories or skills were written.
        restored_presets = None
        if isinstance(body.get("presets"), dict):
            restored_presets = dict(preset_manager.get_all())
            for key, value in body["presets"].items():
                if key in ("user_templates", "group_presets"):
                    if not isinstance(value, list):
                        raise HTTPException(400, f"Invalid {key}: expected a list")
                    try:
                        restored_presets[key] = _merge_by_id(restored_presets.get(key), value)
                    except ValueError as exc:
                        raise HTTPException(400, f"Invalid {key}: {exc}") from exc
                elif isinstance(value, (dict, list)):
                    restored_presets[key] = value

        imported = []

        # ── Memories ──
        if "memories" in body and isinstance(body["memories"], list):
            def add_missing(existing) -> int:
                # Compare with THIS user's own memories only. A memory whose text
                # matched any other user's was silently skipped before.
                existing_texts = {e.get("text", "").strip().lower()
                                  for e in existing if e.get("owner") == user}
                ids = {e["id"] for e in existing if isinstance(e.get("id"), str)}
                added = 0
                for mem in body["memories"]:
                    if not isinstance(mem, dict) or not mem.get("text"):
                        continue
                    if mem["text"].strip().lower() in existing_texts:
                        continue  # skip duplicates
                    if user:
                        mem["owner"] = user
                    if not isinstance(mem.get("id"), str) or not mem["id"].strip() or mem["id"] in ids:
                        mem["id"] = str(uuid.uuid4())
                    ids.add(mem["id"])
                    existing.append(mem)
                    existing_texts.add(mem["text"].strip().lower())
                    added += 1
                return added

            # Importing on top of an unreadable store would write only the
            # incoming rows back and drop everything already saved.
            try:
                added = memory_manager.change(add_missing)
            except MemoryStoreUnreadable as e:
                logger.error("Refusing to import memories: %s", e)
                raise HTTPException(
                    503, "Memory store is temporarily unreadable. Nothing was imported."
                )
            imported.append(f"{added} memories")

        # ── Skills ──
        if "skills" in body and isinstance(body["skills"], list):
            existing = skills_manager.load_all()
            # Dedup against THIS user's own skills only. Using every tenant's
            # rows (load_all) meant a skill whose id/name/title matched any
            # other user's was silently skipped, so the importing user lost
            # their own data — same cross-tenant bug fixed for memories above.
            # The full store is still saved back below.
            own = [s for s in existing if s.get("owner") == user]
            existing_names = {s.get("name") for s in own if s.get("name")}
            existing_ids = {s.get("id") for s in own if s.get("id")}
            existing_titles = {
                (s.get("title") or s.get("description") or "").strip().lower()
                for s in own
            }
            added = 0
            for skill in body["skills"]:
                if not isinstance(skill, dict):
                    continue
                title = (
                    skill.get("title") or skill.get("description")
                    or skill.get("name") or ""
                ).strip()
                if not title:
                    continue
                sid = skill.get("id") or skill.get("name")
                if sid and sid in existing_ids:
                    continue
                nm = skill.get("name")
                if nm and nm in existing_names:
                    continue
                if title.lower() in existing_titles:
                    continue
                owner = skill.get("owner")
                if user and not owner:
                    owner = user
                # Skills live on disk as SKILL.md files; the old JSON-era
                # skills_manager.save() no longer exists. Write each new skill
                # via add_skill (source="user" skips auto-dedup — this is an
                # explicit backup restore).
                result = skills_manager.add_skill(
                    title=title,
                    name=skill.get("name"),
                    description=skill.get("description"),
                    problem=skill.get("problem", ""),
                    solution=skill.get("solution", ""),
                    steps=skill.get("steps"),
                    tags=skill.get("tags"),
                    source="user",
                    teacher_model=skill.get("teacher_model"),
                    confidence=skill.get("confidence", 0.8),
                    owner=owner,
                    category=skill.get("category", "general"),
                    when_to_use=skill.get("when_to_use"),
                    procedure=skill.get("procedure"),
                    pitfalls=skill.get("pitfalls"),
                    verification=skill.get("verification"),
                    platforms=skill.get("platforms"),
                    requires_toolsets=skill.get("requires_toolsets"),
                    fallback_for_toolsets=skill.get("fallback_for_toolsets"),
                    status=skill.get("status", "draft"),
                    version=skill.get("version", "1.0.0"),
                )
                if result.get("_deduped"):
                    continue
                if result.get("name"):
                    existing_names.add(result["name"])
                if result.get("id"):
                    existing_ids.add(result["id"])
                existing_titles.add(title.lower())
                added += 1
            imported.append(f"{added} skills")

        # ── Presets ──
        if restored_presets is not None:
            preset_manager.save(restored_presets)
            imported.append("presets")

        # ── Settings ──
        if "settings" in body and isinstance(body["settings"], dict):
            from src.settings import bind_tts_api_key_to_destination
            current = load_settings()
            previous = dict(current)
            incoming = dict(body["settings"])
            if "tts_api_key_endpoint" in incoming and not incoming.get("tts_api_key"):
                incoming.pop("tts_api_key_endpoint", None)
            current.update(incoming)
            bind_tts_api_key_to_destination(
                current,
                prev=previous,
                explicit_keys=set(incoming.keys()),
            )
            save_settings(current)
            imported.append("settings")

        # ── Features ──
        if "features" in body and isinstance(body["features"], dict):
            current = load_features()
            current.update(body["features"])
            save_features(current)
            imported.append("features")

        # ── Preferences ──
        if "preferences" in body and isinstance(body["preferences"], dict):
            from routes.prefs_routes import _update_off_loop
            # Replace only the keys the backup contains, as one locked update
            # on a worker thread. Copying the whole record out first and
            # writing it back would revert a Settings save made in between.
            # As everywhere in this store, a null value removes the key.
            await _update_off_loop(user, body["preferences"])
            imported.append("preferences")

        if not imported:
            return {"ok": False, "message": "No recognized data found in the file"}

        return {"ok": True, "imported": imported, "message": f"Imported: {', '.join(imported)}"}

    return router
