"""Learn lasting facts about the user from their chats, after the answer.

A model proposes facts. Each one needs an exact quote of the user's own
statement, a fact that changed replaces the older one and keeps it in its
history, and a repeated fact is dropped. The merging of what still overlaps is
in :mod:`services.memory.tidy`.
"""
from __future__ import annotations

from collections import OrderedDict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date
import json
import logging
import re
from typing import Any, Optional

from services.memory.facts import covers, related, says_something_personal, statement_behind, statement_containing
from services.memory.remember import announce, belongs_to, index_id, keep_statement
from src.memory import MemoryStoreUnreadable

logger = logging.getLogger(__name__)

EXTRACT_SYSTEM_PROMPT = """\
You keep the memory of a personal assistant up to date. Read the conversation and return the lasting facts that the user stated about themselves and that will help in later conversations.

Remember: name, home, work, family and friends, health and diet, equipment, long-term projects and goals, languages and skills, strong preferences, and how they want the assistant to answer.
Leave out: what they ask the assistant to do or set up, such as a reminder, task, event or note (the app keeps those itself), passing states and problems, general knowledge, and anything that only the assistant or a tool said.

Rules:
- At most 3 facts, the most useful first. Return [] if there are none.
- "text" is one short sentence that starts with "User" and makes sense without the conversation. Write it in the user's language. Use real dates instead of "last week".
- "evidence" is copied word for word from what the user wrote.
- "category" is one of: identity, preference, fact, contact, project, goal.
- "Already known" lists numbered facts from earlier. Do not repeat them. If the user's statement changes or corrects one of them, give its number in "replaces" and write the whole fact as it is now, keeping what is still true. If it is a second fact beside a known one, leave "replaces" out.

Return only a JSON array of objects like {"text": "...", "evidence": "...", "category": "...", "replaces": 1}."""

# How many recent messages to include for extraction
CONTEXT_WINDOW = 8
# Only the user's words are evidence. The reply is there to make sense of them.
_USER_CHARS = 4000
_REPLY_CHARS = 400
_KNOWN_LIMIT = 12
MAX_FACTS = 3

PERSONA_MEMORY_SYSTEM_PROMPT = (
    "You maintain concise continuity notes for one active chat persona. "
    "Update the existing notes using only durable details established in the transcript. "
    "Keep details that help the same persona stay consistent in future conversations: "
    "relationship context, names, preferences, recurring story details, boundaries, and unresolved threads. "
    "Do not store generic chat events, temporary wording, assistant reasoning, or one-off requests. "
    "Never invent details. Return only the updated notes as short bullet points, max 12 bullets. "
    "If there is nothing worth keeping, return the existing notes unchanged or an empty string."
)

HEALTH_PERSONA_MEMORY_SYSTEM_PROMPT = (
    "You maintain a cautious health-record brief for a medical reasoning persona. "
    "Update the existing brief using only medically durable information from the transcript. "
    "Keep facts that may matter in future health conversations: confirmed diagnoses, chronic conditions, "
    "surgeries/procedures, allergies, regular medications/supplements, important test results, clinicians/hospitals, "
    "ongoing symptoms or care plans, and the user's preferences for medical explanations. "
    "Use uncertainty labels when needed: 'reported', 'possible', 'asked about', 'unclear'. "
    "Do not turn guesses into diagnoses. Do not store casual one-off symptoms unless they are recurring, severe, "
    "or tied to an ongoing episode. Never invent facts. Return only the updated brief with these headings when useful: "
    "Medical profile, Medications/allergies, Episodes/open questions, Preferences. Max 16 concise bullets total. "
    "If nothing medically durable changed, return the existing brief unchanged or an empty string."
)

AUTO_PINNED_IDENTITY_LIMIT = 5


def _is_auto_pinned_identity(entry):
    return (
        bool(entry.get("pinned"))
        and (entry.get("category") or "").lower() in {"identity", "contact"}
    )


def _message_text(message) -> str:
    content = getattr(message, "content", None)
    if content is None and isinstance(message, dict):
        content = message.get("content")
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, dict):
                parts.append(str(item.get("text") or item.get("content") or ""))
            else:
                parts.append(str(item))
        return " ".join(p for p in parts if p).strip()
    return ""


def _message_role(message) -> str:
    role = getattr(message, "role", None)
    if role is None and isinstance(message, dict):
        role = message.get("role")
    return str(role or "").lower()


def _clean_memory_value(value: str, max_len: int = 80) -> str:
    value = re.sub(r"\s+", " ", value or "").strip(" .,!?:;\"'`“”‘’")
    value = re.sub(r"^(?:the|a|an)\s+", "", value, flags=re.I)
    if not value or len(value) > max_len:
        return ""
    if re.search(r"https?://|@|[{}<>]", value):
        return ""
    return value


def _fallback_memory_candidates(messages) -> list[dict]:
    """Extract obvious durable facts without relying on the LLM.

    This is deliberately narrow. The LLM remains the main extractor, but
    simple identity/preference/goal statements should not silently vanish just
    because the background model judged them too conversational.
    """
    candidates = []
    seen = set()

    def add(text: str, category: str):
        text = _clean_memory_value(text, 120)
        if not text:
            return
        key = text.lower()
        if key in seen:
            return
        seen.add(key)
        candidates.append({"text": text, "category": category})

    for msg in messages:
        if _message_role(msg) != "user":
            continue
        text = _message_text(msg)
        if not text:
            continue

        m = re.search(
            r"\bmy name is\s+([A-Za-z][A-Za-z0-9 '\-]{0,49}?)"
            r"(?=\s+(?:and|but|please)\b|[.!?;,\n]|$)", text, re.I,
        )
        if m:
            name = _clean_memory_value(m.group(1), 50)
            if name:
                add(f"User's name is {name}.", "identity")

        m = re.search(r"\bcall me\s+([A-Za-z][A-Za-z0-9 .'\-]{1,50})\b", text, re.I)
        if m:
            name = _clean_memory_value(m.group(1), 50)
            if name:
                add(f"User wants to be called {name}.", "identity")

        m = re.search(r"\bi (?:live in|am from|'m from)\s+([^.!?\n]{2,80})", text, re.I)
        if m:
            place = _clean_memory_value(m.group(1), 80)
            if place:
                place = re.sub(r"\s+(?:now|currently|these days|at the moment)$", "", place, flags=re.I)
                add(f"User lives in {place}.", "identity")

        m = re.search(r"\bi (prefer|like|love|hate|do not like|don't like)\s+([^.!?\n]{4,100})", text, re.I)
        if m:
            preference = _clean_memory_value(m.group(2), 100)
            if preference:
                # The same pattern catches likes and dislikes; keep the stored
                # sentiment faithful instead of recording every match as a
                # preference ("I hate cilantro" must not become "User prefers
                # cilantro").
                verb = m.group(1).lower()
                if verb in ("hate", "do not like", "don't like"):
                    add(f"User dislikes {preference}.", "preference")
                else:
                    add(f"User prefers {preference}.", "preference")

        m = re.search(
            r"\bi (?:(?:want|would like|plan|hope) to|wanna) "
            r"(?:go|travel|move|visit) to\s+([^.!?\n]{2,80})",
            text,
            re.I,
        )
        if m:
            destination = _clean_memory_value(m.group(1), 80)
            if destination:
                add(f"User wants to visit {destination}.", "goal")

    return candidates[:2]


def _parse_extraction_json(raw: str) -> list:
    """Parse the extraction LLM's reply into a list of facts, tolerating
    reasoning-model noise.

    The model emits <think>…</think> (and sometimes a prose preamble or a
    ```json fence) AROUND the JSON array; without stripping it, json.loads
    bombs and the run silently yields "0 candidates". Pure str -> list (no
    LLM/network); returns [] on any parse failure instead of raising.
    """
    text = (raw or "").strip()
    try:
        from src.text_helpers import strip_think as _strip_think
        text = _strip_think(text, prose=True, prompt_echo=True).strip()
    except Exception:
        pass
    if text.startswith("```"):
        text = text.split("\n", 1)[-1].rsplit("```", 1)[0].strip()
    # JSON may still be embedded in surrounding commentary (leading prose or
    # trailing remarks like "[...] Done!") — slice from the first '[' to the
    # last ']' whenever both exist. Slice unconditionally: a reply that starts
    # with '[' can still carry trailing commentary that breaks json.loads.
    _start = text.find("[")
    _end = text.rfind("]")
    if 0 <= _start < _end:
        text = text[_start : _end + 1]

    try:
        facts = json.loads(text)
    except json.JSONDecodeError:
        logger.debug("Memory extraction returned non-JSON: %r", (raw or "")[:120])
        return []
    except Exception:
        logger.debug("Memory extraction returned non-JSON: %r", (raw or "")[:120])
        return []
    return facts if isinstance(facts, list) else []


@dataclass(frozen=True)
class _Fact:
    text: str
    category: str
    said: str
    replaces: Optional[str] = None


@dataclass
class _Reading:
    messages: int = 0  # user messages read so far
    empty: int = 0  # readings in a row that taught nothing
    last: int = 0  # the hash of the newest message that was read


# Kept in memory only. After a restart the last messages of a chat are read once
# more, and what they say is known by then.
_readings: OrderedDict[str, _Reading] = OrderedDict()
_READ_CHATS = 1000
_LONGEST_WAIT = 4


def _chat_key(session) -> str:
    return str(getattr(session, "id", "") or id(session))


def _already_handled(messages) -> set[int]:
    """Positions of the turns in which the assistant changed the memories itself.

    Learning from "forget that I like jazz" would only save jazz again.
    """
    from src.tool_capabilities import _action_from_content
    handled, turn = set(), []
    for position, message in enumerate(messages):
        if _message_role(message) == "user":
            turn = []
        turn.append(position)
        metadata = message.get("metadata") if isinstance(message, dict) else getattr(message, "metadata", None)
        events = metadata.get("tool_events") if isinstance(metadata, dict) else None
        if any(isinstance(event, dict) and event.get("tool") == "manage_memory" and not event.get("exit_code")
               and _action_from_content("manage_memory", event.get("command")) in {"add", "edit", "delete"}
               for event in events or []):
            handled.update(turn)
    return handled


def learning_is_due(session) -> bool:
    """Whether to read the newest messages of this chat now. If so, they count as read.

    Most messages hold no lasting fact, and asking a model each time would keep
    a local one busy. A personal statement is read at once. When that taught
    nothing, the chat waits for more messages before the next try.
    """
    history = list(getattr(session, "history", None) or [])
    handled = _already_handled(history)
    asked = [position for position, message in enumerate(history) if _message_role(message) == "user"]
    texts = [_message_text(history[position]) for position in asked]
    reading = _readings.get(_chat_key(session))
    if reading and [hash(text) for text in texts[reading.messages - 1:reading.messages]] != [reading.last]:
        # The history was replaced, for example by a summary, so the count points elsewhere.
        reading = None
    # Of a chat not seen before, older messages were read before the restart.
    first = reading.messages if reading else max(0, len(texts) - 2)
    new = [text for position, text in zip(asked[first:], texts[first:]) if position not in handled]
    reading = reading or _Reading()
    if len(new) < min(1 + reading.empty, _LONGEST_WAIT) or not any(map(says_something_personal, new)):
        return False
    _readings[_chat_key(session)] = _Reading(len(texts), reading.empty + 1, hash(texts[-1]))
    _readings.move_to_end(_chat_key(session))
    while len(_readings) > _READ_CHATS:
        _readings.popitem(last=False)
    return True


def _transcript(messages) -> tuple[str, list[str]]:
    """The recent messages for the model, and what the user said in them."""
    lines, said = [], []
    handled = _already_handled(messages)
    messages = [message for position, message in enumerate(messages) if position not in handled]
    for message in messages[-CONTEXT_WINDOW:]:
        role, text = _message_role(message), _message_text(message).strip()
        if role not in {"user", "assistant"} or not text:
            continue
        limit = _USER_CHARS if role == "user" else _REPLY_CHARS
        if len(text) > limit:
            text = text[:limit] + " ..."
        if role == "user":
            said.append(text)
        lines.append(f"{role}: {text}")
    return "\n\n".join(lines), said


def _known_memories(said: list[str], entries: list[dict], memory_vector) -> list[dict]:
    """Saved facts that the new ones may repeat or change."""
    query = "\n".join(said)
    found = {entry["id"]: entry for entry in related(query, entries, _KNOWN_LIMIT)}
    if memory_vector and memory_vector.healthy:
        by_id = {entry.get("id"): entry for entry in entries}
        try:
            for hit in memory_vector.search(query[:_USER_CHARS], k=_KNOWN_LIMIT):
                if hit.get("memory_id") in by_id:
                    found.setdefault(hit["memory_id"], by_id[hit["memory_id"]])
        except Exception as error:
            logger.warning("Memory search is unavailable, using word overlap: %s", error)
    for entry in entries:
        if _is_auto_pinned_identity(entry):
            found.setdefault(entry["id"], entry)
    return list(found.values())[:2 * _KNOWN_LIMIT]


def _checked_facts(proposed: list, said: list[str], known: list[dict]) -> list[_Fact]:
    """The proposed facts that rest on a statement of the user."""
    facts = []
    for item in proposed:
        if not isinstance(item, dict):
            continue
        text = " ".join(str(item.get("text") or "").split()).removeprefix("User: ")
        source = statement_containing(item.get("evidence"), said) or statement_behind(text, said)
        if len(text) < 5 or text.endswith("?") or source is None:
            continue
        number = item.get("replaces")
        number = number[0] if isinstance(number, list) and number else number
        number = int(number) if isinstance(number, str) and number.strip().isdigit() else number
        older = known[number - 1] if type(number) is int and 0 < number <= len(known) else None
        facts.append(_Fact(text, str(item.get("category") or "fact").strip().lower(), source,
                           older["id"] if older else None))
    return facts[:MAX_FACTS]


def _learn(entries: list[dict], facts: Iterable[_Fact], owner: Optional[str], chat: Optional[str],
           add_entry) -> list[dict]:
    """Bring the stored entries up to date. Returns the entries that are new or changed."""
    touched: list[dict] = []
    pinned = sum(1 for entry in entries if belongs_to(entry, owner) and _is_auto_pinned_identity(entry))
    for fact in facts:
        new = add_entry(fact.text, source="auto", category=fact.category, owner=owner)
        if chat:
            new["session_id"] = chat
        kept = keep_statement(entries, new, said=fact.said, replaces=fact.replaces)
        # Only the first few identity facts go with every request. Later ones
        # are found when they fit the message.
        if kept.outcome == "added" and fact.category in {"identity", "contact"} and (
                pinned < AUTO_PINNED_IDENTITY_LIMIT):
            new["pinned"] = True
            pinned += 1
        if kept.outcome != "known":
            touched.append(kept.entry)
    return touched


async def extract_and_store(
    session,
    memory_manager,
    memory_vector,
    endpoint_url: str,
    model: str,
    headers: Optional[dict] = None,
):
    """Learn from the recent messages of a chat. A background job: it logs errors and never raises."""
    if not endpoint_url or not model:
        logger.debug("[memory-extract] No model or URL provided, skipping")
        return

    try:
        from src.llm_core import llm_call_async
        from src.utility_effort import effort_for_call

        messages = session.get_context_messages()
        transcript, said = _transcript(messages)
        if len(messages) < 2 or not said:
            return
        owner = getattr(session, "owner", None)
        known = _known_memories(
            said, [entry for entry in memory_manager.load_all()
                   if belongs_to(entry, owner) and entry.get("id") and entry.get("text")], memory_vector)
        # One message that asks for an analysis. Given as a chat, the model
        # continues the conversation instead and finds nothing.
        question = f"Today is {date.today().isoformat()}.\n\n"
        if known:
            question += "Already known:\n" + "\n".join(
                f"{number}. {' '.join(str(entry.get('text')).split())[:300]}"
                for number, entry in enumerate(known, 1)) + "\n\n"
        question += f"Conversation:\n\n{transcript}\n\nReturn the JSON array of lasting facts now, or []."

        effort = effort_for_call(endpoint_url, model, owner, session)
        answered = False
        proposed: list = []
        try:
            raw = await llm_call_async(
                endpoint_url,
                model,
                [{"role": "system", "content": EXTRACT_SYSTEM_PROMPT}, {"role": "user", "content": question}],
                temperature=0.1,
                # Some models think even when asked not to, and that counts too.
                max_tokens=4096,
                headers=headers,
                # Copying facts needs no thinking, which takes a local model
                # minutes. A chosen effort is respected.
                reasoning_effort=effort,
                thinking_mode=None if effort else "off",
            )
            proposed = _parse_extraction_json(raw)
            answered = bool(proposed) or "[" in (raw or "")
        except Exception as error:
            logger.warning("LLM memory extraction failed; using simple patterns: %s", error)

        facts = _checked_facts(proposed, said, known)
        # Names and places are worth a pattern of their own. The other patterns
        # also match passing remarks, so they only stand in for a missing answer.
        found = [fact.text for fact in facts] + [entry["text"] for entry in known]
        facts += [_Fact(item["text"], item["category"], "\n".join(said))
                  for item in _fallback_memory_candidates([{"role": "user", "content": text} for text in said])
                  if (item["category"] == "identity" or not answered)
                  and not any(covers(text, item["text"]) for text in found)]
        if not facts:
            logger.info("Auto memory extraction ran: 0 candidates")
            return

        try:
            learned = memory_manager.change(lambda entries: _learn(
                entries, facts, owner, getattr(session, "id", None), memory_manager.add_entry))
        except MemoryStoreUnreadable as error:
            logger.error("Skipping auto memory extraction, store unreadable: %s", error)
            return
        for entry in learned:
            index_id(memory_vector, memory_manager, entry["id"])
        logger.info("Learned %d memories from a chat", len(learned))
        if learned:
            if _chat_key(session) in _readings:
                _readings[_chat_key(session)].empty = 0
            announce(owner, len(learned))

    except Exception as error:
        logger.error("Memory extraction failed: %s", error)


async def update_persona_memory(
    session,
    preset_manager,
    character_name: str,
    endpoint_url: str,
    model: str,
    headers: Optional[dict] = None,
    schema: str = "general",
):
    """Update the active persona's continuity notes from recent conversation.

    Persona memory is stored with the persona/template data, not in the global
    memory DB, so deleting a saved persona also deletes its notes.
    """
    character_name = (character_name or "").strip()
    if not character_name or not endpoint_url or not model or preset_manager is None:
        return

    try:
        from src.llm_core import llm_call_async
        from src.utility_effort import effort_for_call
        from src.text_helpers import strip_think

        custom = {}
        try:
            custom = preset_manager.presets.get("custom", {}) if isinstance(preset_manager.presets, dict) else {}
        except Exception:
            custom = {}
        existing_memory = ""
        if isinstance(custom, dict) and custom.get("character_name") == character_name:
            existing_memory = custom.get("persona_memory", "") or ""

        messages = session.get_context_messages()
        recent = messages[-CONTEXT_WINDOW:] if len(messages) > CONTEXT_WINDOW else messages
        if len(recent) < 2:
            return

        lines = []
        for msg in recent:
            role = msg.get("role")
            content = msg.get("content", "")
            if isinstance(content, list):
                content = " ".join(
                    b.get("text", "") for b in content
                    if isinstance(b, dict) and b.get("type") == "text"
                )
            content = str(content or "").strip()
            if content:
                lines.append(f"{role}: {content}")
        if not lines:
            return

        system_prompt = HEALTH_PERSONA_MEMORY_SYSTEM_PROMPT if schema == "health" else PERSONA_MEMORY_SYSTEM_PROMPT
        raw = await llm_call_async(
            endpoint_url,
            model,
            [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": (
                    f"Persona name: {character_name}\n\n"
                    f"Existing continuity notes:\n{existing_memory or '(none)'}\n\n"
                    "Recent transcript:\n"
                    + "\n\n".join(lines)
                    + "\n\nReturn only the updated continuity notes."
                )},
            ],
            temperature=0.1,
            max_tokens=1200,
            headers=headers,
            reasoning_effort=effort_for_call(
                endpoint_url, model, getattr(session, "owner", None), session
            ),
        )

        updated = strip_think(str(raw or ""), prose=True, prompt_echo=True).strip()
        # No leading `\s*` before the closing fence: .strip() drops that
        # whitespace anyway, and scanning it from every offset was quadratic.
        updated = re.sub(r"^```(?:text|markdown)?\s*|```$", "", updated, flags=re.I | re.S).strip()
        if len(updated) > 6000:
            updated = updated[:6000].rstrip()
        if updated == existing_memory:
            return
        if preset_manager.update_persona_memory(character_name, updated):
            logger.info("Updated persona memory for %s", character_name)
    except Exception as e:
        logger.warning("Persona memory update failed: %s", e)
