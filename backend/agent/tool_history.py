"""Tool-result message projection owned by the main agent runtime.

The projector mutates the request-local message history after tool execution:
it retires superseded visual state and appends provider-compatible tool results
as explicitly untrusted context.
"""
from __future__ import annotations

import json
import os
from typing import Dict, List, Optional

from src import prompt_security, tool_capabilities


def append_tool_results(
    messages: List[Dict],
    round_response: str,
    native_tool_calls: list,
    tool_results: list,
    tool_result_texts: list,
    used_native: bool,
    round_num: int,
    round_reasoning: str = "",
    tool_result_records: Optional[list] = None,
    include_reasoning_content: bool = True,
    preserve_all_reasoning_content: bool = False,
    allow_visual_evidence: bool = True,
    *,
    capabilities_for_action=tool_capabilities.capabilities_for_action,
    tool_result_should_arm_gate=tool_capabilities.tool_result_should_arm_gate,
    ResultIntegrity=tool_capabilities.ResultIntegrity,
    untrusted_context_message=prompt_security.untrusted_context_message,
):
    """Append tool execution results back into the message history for the next LLM round.

    `round_reasoning` (DeepSeek / vLLM reasoning-parser deltas) is echoed
    back via `reasoning_content` on the assistant message — DeepSeek's API
    rejects follow-up requests in thinking mode that don't include the
    prior reasoning.

    NOTE: it is NOT universally ignored. Nemotron's chat template re-injects
    EVERY prior `reasoning_content` as a <think> block, and this agent loop is
    trimmed only once (before the loop), so across rounds the reasoning piles
    up unbounded — bloating context and feeding the model its own prior
    reasoning, which reinforces repetition/looping. So keep reasoning_content
    on the MOST RECENT assistant turn only: enough for DeepSeek continuity,
    without the per-round accumulation.
    """
    tool_result_records = tool_result_records or []
    # A browser snapshot is a point-in-time DOM state. Once a newer snapshot
    # exists, retaining older full trees only confuses element refs and grows
    # the prompt by thousands of tokens per round. Keep action/result history
    # as compact provenance while preserving the newest complete page state.
    browser_state_indices: list[int] = []
    for index, record in enumerate(tool_result_records):
        if not isinstance(record, dict) or record.get("tool_name") != "private_browser":
            continue
        raw_content = str(record.get("content") or "")
        try:
            browser_args = json.loads(raw_content or "{}")
        except (TypeError, ValueError, json.JSONDecodeError):
            browser_args = {}
        action = str((browser_args or {}).get("action") or "").strip().lower()
        if action in {"snapshot", "read"} or (
            action == "batch" and "snapshot" in raw_content.lower()
        ):
            browser_state_indices.append(index)
    latest_browser_state_index = (
        browser_state_indices[-1] if browser_state_indices else None
    )
    if latest_browser_state_index is not None:
        for prior in messages:
            metadata = prior.get("metadata") or {}
            if (
                isinstance(metadata, dict)
                and metadata.get("source") == "tool result: private_browser"
            ):
                prior["content"] = (
                    "[Prior private-browser DOM state retired; the newest page snapshot follows.]"
                )
    # A visual tool result only needs to survive until the next model round.
    # Keeping every prior batch of inline frames makes later video-inspection
    # requests grow quadratically and can consume hundreds of thousands of
    # tokens. Preserve the provenance text, but retire older inline pixels
    # before attaching the newest visual evidence. User-uploaded media is not
    # touched because it has a different source label.
    for prior in messages:
        metadata = prior.get("metadata") or {}
        content = prior.get("content")
        if (
            isinstance(metadata, dict)
            and metadata.get("source") == "tool visual evidence"
            and isinstance(content, list)
            and any(
                isinstance(block, dict) and block.get("type") == "image_url"
                for block in content
            )
        ):
            text = "\n".join(
                str(block.get("text") or "")
                for block in content
                if isinstance(block, dict) and block.get("type") == "text"
            ).strip()
            prior["content"] = (
                text + "\n[Prior tool images retired after inspection; timestamps remain in tool results.]"
            ).strip()
    image_blocks = []
    # A contact sheet is already a bounded visual observation. Replaying all
    # eight recent sheets on every round made multimodal histories balloon far
    # beyond the configured model context (the r5 benchmark reached ~122k
    # input tokens with a 32k context), which caused slow loops and discarded
    # final answers. Keep a small recent visual-result window while allowing a
    # deliberate override for models with a larger verified context. Do not
    # truncate frames within one result: a single contact sheet/inspection
    # result is one bounded observation and its frames belong together.
    try:
        max_visual_images = max(
            1,
            min(8, int(os.environ.get("ODYSSEUS_MAX_VISUAL_EVIDENCE_IMAGES", "1"))),
        )
    except (TypeError, ValueError):
        max_visual_images = 1
    visual_records = 0
    for record in tool_result_records if allow_visual_evidence else ():
        result = record.get("result") if isinstance(record, dict) else None
        images = result.get("images") if isinstance(result, dict) else None
        if not isinstance(images, list):
            continue
        for image in images:
            if not isinstance(image, dict):
                continue
            mime_type = str(image.get("mimeType") or image.get("mime_type") or "").strip()
            data = image.get("data")
            if mime_type.startswith("image/") and isinstance(data, str) and data:
                image_blocks.append({
                    "type": "image_url",
                    "image_url": {"url": f"data:{mime_type};base64,{data}"},
                })
        visual_records += 1
        if visual_records >= max_visual_images:
            break
    # Some OpenAI-compatible multimodal servers enforce a small per-request
    # image limit (the deployed Qwen runtime accepts at most three).  One
    # inspect_media result can contain four or more frames, so bounding result
    # *records* above is insufficient and the next agent round is rejected
    # before the model can inspect anything.  Keep uniform temporal coverage
    # instead of blindly dropping only the beginning or end of a clip.
    try:
        max_visual_frames = max(
            1,
            min(8, int(os.environ.get("ODYSSEUS_MAX_VISUAL_EVIDENCE_FRAMES", "3"))),
        )
    except (TypeError, ValueError):
        max_visual_frames = 3
    if len(image_blocks) > max_visual_frames:
        last = len(image_blocks) - 1
        selected = {
            round(index * last / (max_visual_frames - 1))
            for index in range(max_visual_frames)
        } if max_visual_frames > 1 else {last}
        image_blocks = [
            block for index, block in enumerate(image_blocks)
            if index in selected
        ]
    # Most models need only the newest reasoning turn and can otherwise grow
    # context without bound. DeepSeek is stricter: every historical assistant
    # tool-call message must retain the reasoning_content returned with it.
    if not preserve_all_reasoning_content:
        for _m in messages:
            if _m.get("role") == "assistant":
                _m.pop("reasoning_content", None)
    if used_native and native_tool_calls:
        assistant_msg = {"role": "assistant"}
        # When the model emitted ONLY tool calls (no prose), content must be
        # null, NOT an empty string. Google Gemini's OpenAI-compatible endpoint
        # and Ollama both reject an assistant message that carries tool_calls
        # alongside empty-string content with HTTP 400 ("contents is not
        # specified" / a JSON parse error), which aborts every tool-using turn
        # at the follow-up round. null (i.e. omitted text) is the spec-correct
        # form the OpenAI SDK itself emits, and OpenAI/Anthropic accept it too.
        assistant_msg["content"] = round_response if round_response.strip() else None
        if round_reasoning and include_reasoning_content:
            assistant_msg["reasoning_content"] = round_reasoning
        assistant_msg["tool_calls"] = [
            {
                "id": tc.get("id", f"call_{round_num}_{j}"),
                "type": "function",
                "function": {
                    "name": tc.get("name", ""),
                    "arguments": tc.get("arguments", "{}"),
                },
                # Gemini 3 requires the opaque thought_signature it returned with
                # each function call to be echoed back on the follow-up turn, or
                # the next request 400s. Replay it when present; other providers
                # never emit it (their payload builders just ignore the field).
                **({"extra_content": tc["extra_content"]} if tc.get("extra_content") else {}),
            }
            for j, tc in enumerate(native_tool_calls)
        ]
        messages.append(assistant_msg)
        for j, tc in enumerate(native_tool_calls):
            result_text = tool_result_texts[j] if j < len(tool_result_texts) else ""
            record = tool_result_records[j] if j < len(tool_result_records) else {}
            tool_name = record.get("tool_name", tc.get("name", ""))
            if (
                latest_browser_state_index is not None
                and tool_name == "private_browser"
                and j < latest_browser_state_index
            ):
                result_text = (
                    "[Earlier private-browser step completed; superseded by the "
                    "newest page snapshot in this batch.]"
                )
            tool_content = record.get("content", tc.get("arguments", ""))
            result = record.get(
                "result",
                tool_results[j] if j < len(tool_results) else None,
            )
            result_message = {
                "role": "tool",
                "tool_call_id": tc.get("id", f"call_{round_num}_{j}"),
                "content": result_text,
            }
            capabilities = capabilities_for_action(tool_name, tool_content)
            should_arm_gate = tool_result_should_arm_gate(
                tool_name,
                result,
                tool_content,
            )
            if (
                capabilities.result_integrity is not ResultIntegrity.SYSTEM
                or should_arm_gate
            ):
                result_message["metadata"] = {
                    "trusted": False,
                    "source": f"tool result: {tool_name}",
                    "tool_gate_untrusted": should_arm_gate,
                }
            messages.append(result_message)
        if image_blocks:
            visual_evidence = untrusted_context_message(
                "tool visual evidence",
                "Visual evidence returned by tool execution.",
            )
            visual_evidence["content"] = [
                {"type": "text", "text": visual_evidence["content"]},
                *image_blocks,
            ]
            messages.append(visual_evidence)
    else:
        tool_output_text = "\n\n".join(tool_results)
        # An approved-action replay injects the sealed tool result with no
        # assistant prose for that round, which used to append an assistant turn
        # whose content was "". Anthropic's Messages API rejects a non-final
        # assistant message with empty content (HTTP 400), so the resumed turn
        # died before the model saw the result. A turn carrying neither prose nor
        # reasoning has nothing to say to any provider, so skip it entirely.
        if round_response.strip() or round_reasoning:
            msg = {"role": "assistant", "content": round_response}
            if round_reasoning and include_reasoning_content:
                msg["reasoning_content"] = round_reasoning
            messages.append(msg)
        # Tool output (shell/python stdout, file reads, fetched pages, email
        # bodies, MCP results) is sourced from outside the server. Wrap it as
        # untrusted data so prompt-injection inside a tool result is treated as
        # data, not instructions — same hardening as skills (#788) and the
        # web/RAG context. THREAT_MODEL.md lists tool output as a surface that
        # must go through untrusted_context_message.
        arm_tool_gate = any(
            tool_result_should_arm_gate(
                record.get("tool_name"),
                record.get("result"),
                record.get("content"),
            )
            for record in tool_result_records
        )
        result_message = untrusted_context_message(
            "tool execution results",
            tool_output_text,
            arm_tool_gate=arm_tool_gate,
        )
        if image_blocks:
            result_message["content"] = [
                {"type": "text", "text": result_message["content"]},
                *image_blocks,
            ]
        messages.append(result_message)
