"""The shared model defaults used by Quick Edit's image operations."""
from src.model_policy import require_model_allowed_for_owner
from src.settings import get_user_setting, load_settings


def editor_image_models(owner: str = "") -> dict[str, str]:
    settings = load_settings()
    generation = ""
    edit_model = ""
    if owner:
        generation = str(get_user_setting("image_model", owner=owner, default="") or "").strip()
        edit_model = str(get_user_setting("image_edit_model", owner=owner, default="") or "").strip()
    if not generation:
        generation = str(settings.get("image_model") or "").strip()
    if not edit_model:
        edit_model = str(settings.get("image_edit_model") or generation).strip()
    return {
        "generation": generation,
        "edit": edit_model or generation,
    }


def require_image_model(named: str, owner: str | None, model: str = "") -> None:
    """Refuse an image model that the account may not use. ``model`` is what ``named`` resolved to.

    What the administrator chose for images is for everybody.
    """
    settings = load_settings()
    if named and named not in (settings.get("image_model"), settings.get("image_edit_model")):
        require_model_allowed_for_owner(owner, model or named)
