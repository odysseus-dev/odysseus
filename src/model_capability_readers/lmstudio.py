"""LM Studio native model metadata reader."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from src import model_capabilities as mc
from src.model_capability_readers import generic_openai
from src.model_capability_readers.base import (
    ModelCapabilityRecord,
    VENDOR_LMSTUDIO,
    as_list,
    as_mapping,
    build_capability,
    compact_str,
    int_limit,
    merge_unique,
    model_id_from,
    openai_model_items,
    stable_model_id_for,
)


vendor = VENDOR_LMSTUDIO


def _strict_positive_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    return None


def _entry_identifiers(entry: Mapping[str, Any]) -> tuple[str, ...]:
    ids: list[str] = []
    for key in ("key", "id"):
        value = compact_str(entry.get(key))
        if value and value not in ids:
            ids.append(value)
    return tuple(ids)


def _instance_context_raw(instance: Mapping[str, Any]) -> Any:
    value = instance.get("context_length")
    if value is not None:
        return value
    config = instance.get("config")
    if isinstance(config, Mapping):
        return config.get("context_length")
    return None


def _v1_instance_context(instance: Mapping[str, Any]) -> int | None:
    return _strict_positive_int(_instance_context_raw(instance))


def _v1_entry_loaded_context(entry: Mapping[str, Any]) -> tuple[int | None, bool]:
    raw_instances = entry.get("loaded_instances")
    if not isinstance(raw_instances, list):
        return None, False
    if not raw_instances:
        return None, True
    values = [
        ctx
        for instance in raw_instances
        if isinstance(instance, Mapping) and (ctx := _v1_instance_context(instance)) is not None
    ]
    return (min(values), False) if values else (None, False)


def _candidate_matchers(target: str) -> tuple[Any, ...]:
    """Return ordered fallback match predicates for LM Studio model identifiers.

    Rules after exact matching:
    - Trailing ``/`` segment only when ``target`` has no explicit publisher prefix
      (so ``o1/m`` never matches ``o2/m``).
    - Strip ``@quant`` only when ``target`` specifies no ``@`` (so ``m@q8`` never
      matches ``m@q4``).
    """
    t = target.lower()
    has_org = "/" in t
    has_quant = "@" in t
    matchers = []
    if not has_org:
        matchers.append(lambda cand, _t=t: cand.lower().split("/")[-1] == _t)
    if not has_quant:
        matchers.append(lambda cand, _t=t: cand.lower().split("@", 1)[0] == _t)
        if not has_org:
            matchers.append(lambda cand, _t=t: cand.lower().split("@", 1)[0].split("/")[-1] == _t)
    return tuple(matchers)


def extract_lmstudio_v1_loaded_context(payload: Any, model: str) -> tuple[int | None, bool]:
    """Return ``(loaded_context_length, confirmed_unloaded)`` from `/api/v1/models`.

    Never falls back to ``max_context_length``. ``confirmed_unloaded`` is True
    only when the requested model unambiguously matches an entry whose
    ``loaded_instances`` list is empty.
    """
    target = compact_str(model)
    if not target or not isinstance(payload, Mapping):
        return None, False
    raw_models = payload.get("models")
    if not isinstance(raw_models, list):
        return None, False
    entries = [item for item in raw_models if isinstance(item, Mapping)]
    if not entries:
        return None, False

    t_lower = target.lower()

    # 1. Exact loaded_instances[*].id match.
    exact_inst_ctxs: list[int] = []
    exact_inst_matched = False
    for entry in entries:
        raw_instances = entry.get("loaded_instances")
        if not isinstance(raw_instances, list):
            continue
        for instance in raw_instances:
            if not isinstance(instance, Mapping):
                continue
            inst_id = compact_str(instance.get("id"))
            if inst_id and inst_id.lower() == t_lower:
                exact_inst_matched = True
                ctx = _v1_instance_context(instance)
                if ctx is not None:
                    exact_inst_ctxs.append(ctx)
    if exact_inst_ctxs:
        return min(exact_inst_ctxs), False
    if exact_inst_matched:
        return None, False

    # 2. Exact entry key/id match.
    exact_entries = [
        entry
        for entry in entries
        if any(ident.lower() == t_lower for ident in _entry_identifiers(entry))
    ]
    if len(exact_entries) == 1:
        return _v1_entry_loaded_context(exact_entries[0])
    if len(exact_entries) > 1:
        return None, False

    # 3 & 4. Unique trailing segment and/or @quant-stripped match.
    for matches in _candidate_matchers(target):
        matched_entry_indices: set[int] = set()
        matched_instances: list[tuple[int, Mapping[str, Any]]] = []
        for idx, entry in enumerate(entries):
            if any(matches(ident) for ident in _entry_identifiers(entry)):
                matched_entry_indices.add(idx)
            raw_instances = entry.get("loaded_instances")
            if isinstance(raw_instances, list):
                for instance in raw_instances:
                    if not isinstance(instance, Mapping):
                        continue
                    inst_id = compact_str(instance.get("id"))
                    if inst_id and matches(inst_id):
                        matched_instances.append((idx, instance))
        candidate_indices = matched_entry_indices | {idx for idx, _ in matched_instances}
        if not candidate_indices:
            continue
        if len(candidate_indices) > 1:
            return None, False
        sole_idx = next(iter(candidate_indices))
        vals = [
            ctx
            for _, instance in matched_instances
            if (ctx := _v1_instance_context(instance)) is not None
        ]
        if vals:
            return min(vals), False
        return _v1_entry_loaded_context(entries[sole_idx])

    return None, False


def _v0_entry_loaded_context(entry: Mapping[str, Any]) -> int | None:
    state = compact_str(entry.get("state")).lower()
    if state in ("not-loaded", "unloaded"):
        return None
    return _strict_positive_int(entry.get("loaded_context_length"))


def extract_lmstudio_v0_loaded_context(payload: Any, model: str) -> int | None:
    """Return ``loaded_context_length`` for ``model`` from `/api/v0/models`.

    Skips entries whose ``state`` is ``not-loaded`` or ``unloaded`` and never
    falls back to ``max_context_length``.
    """
    target = compact_str(model)
    if not target or not isinstance(payload, Mapping):
        return None
    raw_data = payload.get("data")
    if not isinstance(raw_data, list):
        return None
    entries = [item for item in raw_data if isinstance(item, Mapping)]
    if not entries:
        return None

    t_lower = target.lower()
    matchers = (lambda cand, _t=t_lower: cand.lower() == _t, *_candidate_matchers(target))
    for matches in matchers:
        matched_entries = [
            entry
            for entry in entries
            if (entry_id := compact_str(entry.get("id"))) and matches(entry_id)
        ]
        if not matched_entries:
            continue
        if len(matched_entries) > 1:
            return None
        return _v0_entry_loaded_context(matched_entries[0])

    return None


def _loaded_instance_contexts(raw: Mapping[str, Any]) -> tuple[int, ...]:
    contexts: list[int] = []
    for instance in as_list(raw.get("loaded_instances")):
        instance_payload = as_mapping(instance)
        value = int_limit(_instance_context_raw(instance_payload))
        if value:
            contexts.append(value)
    return tuple(contexts)


def _limits_from_model(raw: Mapping[str, Any]) -> dict[str, Any]:
    limits: dict[str, Any] = {}
    loaded_contexts = _loaded_instance_contexts(raw)
    loaded_context = int_limit(raw.get("loaded_context_length")) or (
        min(loaded_contexts) if loaded_contexts else None
    )
    configured_context = int_limit(raw.get("context_length")) or int_limit(raw.get("contextLength"))
    max_context = int_limit(raw.get("max_context_length")) or int_limit(raw.get("maxContextLength"))
    context_tokens = loaded_context or configured_context or max_context
    if context_tokens:
        limits["context_tokens"] = context_tokens
    if max_context and max_context != context_tokens:
        limits["max_context_tokens"] = max_context
    return limits


def _family_from_type(raw: Mapping[str, Any]) -> str:
    kind = compact_str(raw.get("type") or raw.get("model_type") or raw.get("task")).lower().replace("-", "_")
    if kind in {"embedding", "embeddings", "text_embedding", "text_embeddings"}:
        return mc.FAMILY_EMBEDDING
    if kind in {"llm", "chat", "vlm", "vision", "text_generation"}:
        return mc.FAMILY_CHAT
    return mc.FAMILY_UNKNOWN


def _capabilities_from_native_payload(raw: Mapping[str, Any]) -> tuple[str, ...]:
    capabilities_payload = as_mapping(raw.get("capabilities"))
    capabilities: list[str] = []
    if capabilities_payload.get("vision") is True:
        capabilities.append(mc.CAP_VISION)
    if (
        capabilities_payload.get("trained_for_tool_use") is True
        or capabilities_payload.get("tools") is True
        or capabilities_payload.get("tool_use") is True
    ):
        capabilities.append(mc.CAP_TOOL_CALL)
    if capabilities_payload.get("reasoning"):
        capabilities.append(mc.CAP_REASONING)
    return merge_unique(capabilities)


def _unknown_record(
    raw: Mapping[str, Any],
    model_id: str,
    *,
    endpoint_id: Any = "",
    base_url: Any = "",
) -> ModelCapabilityRecord:
    return ModelCapabilityRecord(
        vendor=VENDOR_LMSTUDIO,
        model_id=model_id,
        stable_model_id=stable_model_id_for(
            VENDOR_LMSTUDIO,
            model_id,
            endpoint_id=endpoint_id,
            base_url=base_url,
        ),
        display_name=compact_str(raw.get("display_name") or raw.get("name")) or model_id,
        capability=mc.unknown_capability(
            source=mc.SOURCE_PROVIDER_READER,
            confidence=mc.CONFIDENCE_UNKNOWN,
        ),
        raw=raw,
    )


def record_from_native_model(
    raw: Mapping[str, Any],
    *,
    endpoint_id: Any = "",
    base_url: Any = "",
) -> ModelCapabilityRecord | None:
    model_id = model_id_from(raw, "key", "id", "model", "name")
    if not model_id:
        return None

    family = _family_from_type(raw)
    capabilities = _capabilities_from_native_payload(raw)

    if family == mc.FAMILY_UNKNOWN and capabilities:
        family = mc.FAMILY_CHAT

    if family == mc.FAMILY_EMBEDDING:
        input_modalities = (mc.MODALITY_TEXT,)
        output_modalities = (mc.MODALITY_EMBEDDING,)
    elif family == mc.FAMILY_CHAT and mc.CAP_VISION in capabilities:
        input_modalities = (mc.MODALITY_TEXT, mc.MODALITY_IMAGE)
        output_modalities = (mc.MODALITY_TEXT,)
    elif family == mc.FAMILY_CHAT:
        input_modalities = (mc.MODALITY_TEXT,)
        output_modalities = (mc.MODALITY_TEXT,)
    else:
        return generic_openai.record_from_model(
            raw,
            vendor_id=VENDOR_LMSTUDIO,
            endpoint_id=endpoint_id,
            base_url=base_url,
        ) or _unknown_record(
            raw,
            model_id,
            endpoint_id=endpoint_id,
            base_url=base_url,
        )

    capability = build_capability(
        family=family,
        input_modalities=input_modalities,
        output_modalities=output_modalities,
        capabilities=capabilities,
        limits=_limits_from_model(raw),
    )
    return ModelCapabilityRecord(
        vendor=VENDOR_LMSTUDIO,
        model_id=model_id,
        stable_model_id=stable_model_id_for(
            VENDOR_LMSTUDIO,
            model_id,
            endpoint_id=endpoint_id,
            base_url=base_url,
        ),
        display_name=compact_str(raw.get("display_name") or raw.get("name")) or model_id,
        capability=capability,
        raw=raw,
    )


def records_from_payload(
    payload: Mapping[str, Any],
    *,
    endpoint_id: Any = "",
    base_url: Any = "",
) -> tuple[ModelCapabilityRecord, ...]:
    records: list[ModelCapabilityRecord] = []
    for item in openai_model_items(payload):
        record = record_from_native_model(item, endpoint_id=endpoint_id, base_url=base_url)
        if record:
            records.append(record)
    if records:
        return tuple(records)
    for item in as_list(as_mapping(payload).get("models")):
        if not isinstance(item, Mapping):
            continue
        record = record_from_native_model(item, endpoint_id=endpoint_id, base_url=base_url)
        if record:
            records.append(record)
    return tuple(records)
