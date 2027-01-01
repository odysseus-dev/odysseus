"""Small helpers the Ajax engine uses that the shared modules no longer have."""
from __future__ import annotations

from dataclasses import dataclass
from dataclasses import field
from dataclasses import replace
from enum import Enum
from src.turn_contract import canonical_tool
from typing import Any
from typing import Dict
from typing import List
from typing import Optional
import re


class ContextEvidence(str, Enum):
    RUNTIME_CONFIRMED = "runtime_confirmed"
    PROVIDER_ADVERTISED = "provider_advertised"
    OPERATOR_DECLARED = "operator_declared"
    KNOWN_TABLE = "known_table"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class ContextObservation:
    evidence: ContextEvidence
    value: int
    source: str

    def to_dict(self) -> dict:
        return {"evidence": self.evidence.value, "value": self.value, "source": self.source}


@dataclass(frozen=True)
class ContextConflict:
    first: ContextObservation
    second: ContextObservation

    def to_dict(self) -> dict:
        return {"first": self.first.to_dict(), "second": self.second.to_dict()}


def _strongest(observations, evidence: ContextEvidence) -> Optional[ContextObservation]:
    matching = [observation for observation in observations if observation.evidence is evidence]
    return min(matching, key=lambda observation: observation.value) if matching else None


_MEASURED = (ContextEvidence.RUNTIME_CONFIRMED, ContextEvidence.PROVIDER_ADVERTISED)


def _conflicts(observations: tuple[ContextObservation, ...]) -> tuple[ContextConflict, ...]:
    conflicts = []
    for index, first in enumerate(observations):
        for second in observations[index + 1:]:
            if first.value == second.value:
                continue
            classes = {first.evidence, second.evidence}
            if ContextEvidence.OPERATOR_DECLARED in classes:
                operator, other = (
                    (first, second) if first.evidence is ContextEvidence.OPERATOR_DECLARED
                    else (second, first)
                )
                # A declared window replaces the static table and may cap a
                # measured window. Only a declaration above what the runtime
                # or provider supports contradicts it.
                if other.evidence not in _MEASURED or operator.value < other.value:
                    continue
            conflicts.append(ContextConflict(first, second))
    return tuple(conflicts)


def combine_observations(observations) -> ContextResolution:
    """Choose the effective window deterministically from observations.

    The smallest runtime-confirmed value wins, else the smallest provider
    value. An operator declaration caps either, and replaces the known table
    or an unknown window. The known table is used only when nothing stronger
    exists. No observation yields an unknown window of 0.
    """
    observations = tuple(observations)
    measured = (
        _strongest(observations, ContextEvidence.RUNTIME_CONFIRMED)
        or _strongest(observations, ContextEvidence.PROVIDER_ADVERTISED)
    )
    operator = _strongest(observations, ContextEvidence.OPERATOR_DECLARED)
    if measured and operator:
        chosen = operator if operator.value < measured.value else measured
    else:
        chosen = measured or operator or _strongest(observations, ContextEvidence.KNOWN_TABLE)
    conflicts = _conflicts(observations)
    if chosen is None:
        return replace(UNRESOLVED_CONTEXT, observations=observations, conflicts=conflicts)
    return ContextResolution(
        chosen.value, chosen.evidence, chosen.source,
        observations=observations, conflicts=conflicts,
    )


@dataclass(frozen=True)
class ContextResolution:
    """The effective window of one turn and why it was chosen."""

    effective: int
    evidence: ContextEvidence
    source: str
    observations: tuple[ContextObservation, ...] = ()
    conflicts: tuple[ContextConflict, ...] = ()
    provider_io: bool = False
    cached: bool = False
    probe_errors: tuple[str, ...] = ()
    # The route this resolution describes. Empty for resolutions built
    # directly from observations by internal callers. The URL can carry
    # credentials, so it stays out of repr() and to_dict().
    endpoint_url: str = field(default="", repr=False)
    model: str = ""

    @property
    def mismatch(self) -> bool:
        return bool(self.conflicts)

    @property
    def budget_limit(self) -> int:
        """Window the runtime may budget against; 0 means budget reactively."""
        return self.effective if self.evidence is not ContextEvidence.UNKNOWN else 0

    @property
    def shaping_window(self) -> int:
        """Window for the legacy history compaction/trim helpers.

        Those helpers predate typed evidence and always size against some
        window, using DEFAULT_CONTEXT when none is known. This only feeds them
        a number; it never creates provenance for that number.
        """
        if self.budget_limit:
            return self.budget_limit
        from src.model_context import DEFAULT_CONTEXT
        return DEFAULT_CONTEXT

    def applies_to(self, endpoint_url: str, model: str) -> bool:
        """Whether this resolution may be reused for the given route."""
        if not self.endpoint_url and not self.model:
            return True
        return self.endpoint_url == endpoint_url and self.model == model

    def observe_runtime_limit(self, limit: Any, source: str = "provider_rejection") -> "ContextResolution":
        """Fold a limit the provider stated during this turn. Performs no I/O."""
        try:
            value = int(limit or 0)
        except (TypeError, ValueError):
            return self
        if value <= 0:
            return self
        observation = ContextObservation(ContextEvidence.RUNTIME_CONFIRMED, value, source)
        if observation in self.observations:
            return self
        combined = combine_observations((*self.observations, observation))
        return replace(
            combined,
            provider_io=self.provider_io,
            cached=self.cached,
            probe_errors=self.probe_errors,
            endpoint_url=self.endpoint_url,
            model=self.model,
        )

    def to_dict(self) -> dict:
        return {
            "effective": self.effective,
            "evidence": self.evidence.value,
            "source": self.source,
            "mismatch": self.mismatch,
            "conflicts": [conflict.to_dict() for conflict in self.conflicts],
            "observations": [observation.to_dict() for observation in self.observations],
            "provider_io": self.provider_io,
            "cached": self.cached,
            "probe_errors": list(self.probe_errors),
        }


UNRESOLVED_CONTEXT = ContextResolution(0, ContextEvidence.UNKNOWN, "none")


def context_metrics(resolution: Optional[ContextResolution], request_tokens: int) -> dict:
    """Metrics fields derived only from a stored resolution. Performs no I/O."""
    resolution = resolution or UNRESOLVED_CONTEXT
    length = resolution.budget_limit
    percent = (
        min(round((request_tokens / length) * 100, 1), 100.0)
        if length and request_tokens else 0
    )
    return {
        "context_length": length,
        "context_percent": percent,
        "context_resolution": resolution.to_dict(),
    }


def _content_as_text(content: Any) -> str:
    """Flatten a message's content to plain text.

    Handles the three shapes that flow through history: a plain string, a
    multimodal list of content blocks (vision/image attachments), and None
    (assistant turns that carried only native tool_calls persist content as
    None). Returns "" for anything without text so callers can safely slice
    the result.
    """
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(
            b.get("text", "") for b in content
            if isinstance(b, dict) and b.get("text")
        )
    return ""


_MULTIMODAL_IMAGE_TYPES = {"image_url", "input_image", "image"}


_IMAGE_TURN_LABEL_RE = re.compile(r"\[Image(?:s)?(?:[ \t]{1,64}attached)?:[ \t]{0,64}([^\]]{1,512})\]", re.IGNORECASE)


def _image_turn_label(message: Dict) -> str:
    """Best-effort '[Image: name]' label for a message whose image parts are dropped."""
    name = ""
    content = message.get("content") if isinstance(message, dict) else None
    if isinstance(content, list):
        for item in content:
            if isinstance(item, dict) and item.get("type") in _MULTIMODAL_IMAGE_TYPES:
                image_url = item.get("image_url")
                candidate = item.get("name") or (image_url.get("name") if isinstance(image_url, dict) else None)
                if candidate:
                    name = str(candidate)
                    break
        if not name:
            text = _content_as_text(content)
            match = _IMAGE_TURN_LABEL_RE.search(text)
            if match:
                name = match.group(1).strip()
    return f"[Image: {name}]" if name else "[Image]"


def keep_recent_image_turns(messages: List[Dict], *, keep: int = 2) -> List[Dict]:
    """Keep image parts only for the last `keep` messages that carry an image.

    Older image blocks are dropped and replaced with a short ``[Image: name]``
    text label so the model still knows a picture was shared (and its name)
    without paying the image tokens on every later turn. Non-text, non-image
    multimodal blocks (e.g. audio) are left untouched.
    """
    limit = max(0, int(keep))
    image_messages = [
        index for index, message in enumerate(messages)
        if isinstance(message, dict)
        and isinstance(message.get("content"), list)
        and any(
            isinstance(item, dict) and item.get("type") in _MULTIMODAL_IMAGE_TYPES
            for item in message["content"]
        )
    ]
    if len(image_messages) <= limit:
        return list(messages)
    selected = set(image_messages[len(image_messages) - limit:]) if limit else set()

    trimmed: List[Dict] = []
    for message_index, message in enumerate(messages):
        if message_index in selected or not isinstance(message, dict):
            trimmed.append(message)
            continue
        content = message.get("content")
        if not isinstance(content, list):
            trimmed.append(message)
            continue
        kept_blocks = [
            dict(item) if isinstance(item, dict) else item for item in content
            if not (isinstance(item, dict) and item.get("type") in _MULTIMODAL_IMAGE_TYPES)
        ]
        if len(kept_blocks) == len(content):
            trimmed.append(message)
            continue
        label = _image_turn_label(message)
        # Attach the label to the trailing text block when possible so we do not
        # introduce an extra content block; otherwise append a fresh text block.
        labelled = False
        for item in reversed(kept_blocks):
            if isinstance(item, dict) and item.get("type") == "text":
                item["text"] = (item.get("text") or "").rstrip() + f"\n{label}"
                labelled = True
                break
        if not labelled:
            kept_blocks.append({"type": "text", "text": label})
        cloned = dict(message)
        cloned["content"] = kept_blocks
        trimmed.append(cloned)
    return trimmed


_VIDEO_DETAIL_BASE_RE = re.compile(
    r"\b(?:how\s+many|count|break\s*points?|timestamps?|what\s+time|score(?:board)?s?)\b",
    re.IGNORECASE,
)


_VIDEO_DETAIL_EXTENDED_RE = re.compile(
    r"\b(?:sequence|in\s+order|chronological|at\s+what\s+time)\b|"
    r"(?:多少|几次|何时|什么时候|时间|顺序)",
    re.IGNORECASE,
)


_WHEN_RE = re.compile(r"\bwhen\s+", re.IGNORECASE)


_WHEN_TARGET_RE = re.compile(r"(?:end|happen)\b", re.IGNORECASE)


_FIRST_RE = re.compile(r"\bfirst\s+", re.IGNORECASE)


_FIRST_TARGET_RE = re.compile(r"(?:save|attempt|event)\b", re.IGNORECASE)


def contains_detailed_sequence_request(text: str, *, include_first: bool = True) -> bool:
    """Recognize count/order/timing requests without overlapping ``.*`` scans."""
    value = str(text or "")
    if _VIDEO_DETAIL_BASE_RE.search(value):
        return True
    if include_first and _VIDEO_DETAIL_EXTENDED_RE.search(value):
        return True
    pos = 0
    while when := _WHEN_RE.search(value, pos):
        line_end = value.find("\n", when.end())
        if line_end < 0:
            line_end = len(value)
        if _WHEN_TARGET_RE.search(value, when.end(), line_end) is not None:
            return True
        pos = line_end + 1
    if include_first:
        pos = 0
        while first := _FIRST_RE.search(value, pos):
            line_end = value.find("\n", first.end())
            if line_end < 0:
                line_end = len(value)
            if _FIRST_TARGET_RE.search(value, first.end(), line_end) is not None:
                return True
            pos = line_end + 1
    return False


_HTTP_URL_PREFIX_RE = re.compile(r"https?://", re.IGNORECASE)


def contains_search_engine_navigation(text: str) -> bool:
    """Match the legacy Google/Bing/DuckDuckGo navigation URL grammar.

    The old expression backtracked through every possible optional subdomain
    split. Parsing the host up to its first slash gives the same accepted
    hosts and path prefixes with one pass per URL candidate.
    """
    pos = 0
    while candidate := _HTTP_URL_PREFIX_RE.search(text, pos):
        host_start = candidate.end()
        path_start = text.find("/", host_start)
        if path_start < 0:
            return False
        host = text[host_start:path_start].casefold()
        path = text[path_start + 1:path_start + 7].casefold()
        google_at = host.rfind(".google.")
        recognized_host = (
            (host.startswith("google.") and len(host) > len("google."))
            or (google_at >= 0 and google_at + len(".google.") < len(host))
            or host == "bing.com"
            or host.endswith(".bing.com")
            or host == "duckduckgo.com"
            or host.endswith(".duckduckgo.com")
        )
        if recognized_host and path.startswith(("search", "sorry", "html", "lite", "?")):
            return True
        # A later URL may begin in the path. Resume after this scheme rather
        # than skipping the whole non-whitespace region.
        pos = candidate.end()
    return False


_ASCII_EMAIL_LOCAL_RE = re.compile(r"[A-Za-z0-9.!#$%&\x27*+/=?^_`{|}~-]+")


_EMAIL_LOCAL_RE = re.compile(r"[\w.+-]+")


_ASCII_EMAIL_ADDRESS_RE = re.compile(
    r"[A-Za-z0-9.!#$%&\x27*+/=?^_`{|}~-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"
)


_EMAIL_ADDRESS_RE = re.compile(r"[\w.+-]+@[\w.-]+\.\w+")


def iter_email_addresses(text: str, *, ascii_only: bool = False):
    """Find legacy email-shaped strings without retrying every word suffix.

    Match the address only at the start of each maximal local-part token.
    When that attempt fails, every suffix has the same '@'/domain boundary
    and must fail too. Local/domain character runs are each scanned a bounded
    number of times, including malformed text with no '@' or domain dot.
    """
    local_re = _ASCII_EMAIL_LOCAL_RE if ascii_only else _EMAIL_LOCAL_RE
    address_re = _ASCII_EMAIL_ADDRESS_RE if ascii_only else _EMAIL_ADDRESS_RE
    pos = 0
    while token := local_re.search(text, pos):
        address = address_re.match(text, token.start())
        if address is not None:
            yield address.group(0)
            pos = address.end()
        else:
            pos = token.end()


_ANGLE_TAG_OPEN_RE = re.compile(r"<")


_NONEMPTY_ANGLE_TAG_OPEN_RE = re.compile(r"<(?=[^>])")


def _iter_delimited(text, open_re, close_re):
    """Yield ``(match_start, inner_start, inner_end, match_end)`` for each
    non-overlapping ``open_re ... close_re`` pair, scanning strictly forward.

    For the lazy, non-nesting delimiters here this is equivalent to
    ``re.finditer`` of ``open_re([\\s\\S]*?)close_re`` (each opener pairs with
    the first closer after it; the next scan resumes past that closer), but it
    runs in O(n): the moment an opener has no reachable closer, no later opener
    can have one either, so we stop. ``re.finditer`` instead retries from every
    opener and rescans to end-of-string each time -> O(n^2) on attacker-
    controlled "many openers, no closer" model output (CodeQL py/polynomial-redos).

    A whole-string "is the closer present?" guard is not enough: a stale closer
    placed before an opener flood, or a closer with no matching inner delimiter
    (e.g. `[/TOOL_CALL]` but no `}`), keeps the guard true while every opener
    still rescans. Pairing each opener only with a closer *after* it closes both
    holes.
    """
    pos = 0
    while True:
        om = open_re.search(text, pos)
        if om is None:
            return
        cm = close_re.search(text, om.end())
        if cm is None:
            return
        yield om.start(), om.end(), cm.start(), cm.end()
        pos = cm.end()


def _strip_delimited(text: str, open_re, close_re, replacement: str = "") -> str:
    """Replace every ``open_re ... close_re`` span (forward-only; see
    _iter_delimited). Equivalent to ``open_re([\\s\\S]*?)close_re`` substitution
    for these delimiters, without the O(n^2) rescan on unclosed openers."""
    spans = list(_iter_delimited(text, open_re, close_re))
    if not spans:
        return text
    out = []
    last = 0
    for match_start, _inner_start, _inner_end, match_end in spans:
        out.append(text[last:match_start])
        out.append(replacement)
        last = match_end
    out.append(text[last:])
    return "".join(out)


_ANGLE_TAG_CLOSE_RE = re.compile(r">")


def strip_angle_tags(text: str, replacement: str = "", *, allow_empty: bool = False) -> str:
    """Linear equivalent of replacing ``<[^>]+>`` (or ``<[^>]*>``).

    This preserves the existing flat text cleanup, including nested '<' and
    malformed tails; it does not interpret HTML. Stop once no '>' is reachable
    instead of retrying a suffix scan at every '<' in untrusted text.
    """
    opener = _ANGLE_TAG_OPEN_RE if allow_empty else _NONEMPTY_ANGLE_TAG_OPEN_RE
    return _strip_delimited(text, opener, _ANGLE_TAG_CLOSE_RE, replacement)


MODEL_CHOICE_MODEL = 'odysseus-qwen3.5-tools-pre-heretic'


MODEL_CHOICE_MODE = 'recent_model_choice'


def model_choice_private_tools(owner, model, contract):
    """Only offered private-record tools; never grant external/code authority."""
    if (owner not in {'pewds', 'sft_alex_creator'} or model != MODEL_CHOICE_MODEL
            or contract.routing_experiment != MODEL_CHOICE_MODE):
        return frozenset()
    from backend.agent.compact_tool_surface import SAFE_WRITE_TOOLS
    return frozenset(canonical_tool(n) for n in contract.offered) & SAFE_WRITE_TOOLS
