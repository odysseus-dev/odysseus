"""Deterministic evidence and completion contracts for agent runs."""

from __future__ import annotations

import hashlib
import json
import logging
import re
from dataclasses import asdict, dataclass
from enum import Enum
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from backend.agent.application_claims import ApplicationWrite, application_write, supports_application_claim
from backend.agent.mail_outcomes import MailOutcome, MailReport, mail_outcome, refused_mail_change
from src.agent_runtime.identity import artifact_identity, artifact_version, executable_words, is_test_command, is_validation_command
from src.agent_runtime.verification_requests import (
    VerificationRequests, command_matches, requested_verification_commands, user_request_text,
)
from src.tool_capabilities import SIDE_EFFECTS, _action_from_content, capabilities_for_action, line_action
from src.turn_contract import canonical_tool


def workspace_artifact_is_usable(path: Path) -> bool:
    """Reject empty files and obvious text placeholders with binary suffixes."""
    try:
        if not path.is_file() or path.stat().st_size <= 0:
            return False
        suffix = path.suffix.casefold()
        header = path.read_bytes()[:32]
    except OSError:
        return False

    signatures = {
        ".png": (b"\x89PNG\r\n\x1a\n",),
        ".jpg": (b"\xff\xd8\xff",),
        ".jpeg": (b"\xff\xd8\xff",),
        ".gif": (b"GIF87a", b"GIF89a"),
        ".pdf": (b"%PDF-",),
        ".bmp": (b"BM",),
        ".tif": (b"II*\x00", b"MM\x00*"),
        ".tiff": (b"II*\x00", b"MM\x00*"),
        ".webm": (b"\x1aE\xdf\xa3",),
        ".wav": (b"RIFF",),
        ".docx": (b"PK\x03\x04",),
        ".xlsx": (b"PK\x03\x04",),
        ".pptx": (b"PK\x03\x04",),
    }
    if suffix in signatures:
        if not any(header.startswith(signature) for signature in signatures[suffix]):
            return False
        if suffix == ".wav" and header[8:12] != b"WAVE":
            return False
    elif suffix == ".webp":
        if not (header.startswith(b"RIFF") and header[8:12] == b"WEBP"):
            return False
    elif suffix in {".mp4", ".mov", ".m4v"}:
        if len(header) < 12 or header[4:8] != b"ftyp":
            return False
    return True


logger = logging.getLogger(__name__)

class EvidenceKind(str, Enum):
    TOOL_RESULT = "tool_result"
    ARTIFACT_MUTATION = "artifact_mutation"
    RESOURCE_MUTATION = "resource_mutation"
    ARTIFACT_VALIDATION = "artifact_validation"
    VERIFIER_RESULT = "verifier_result"


class CompletionStatus(str, Enum):
    VERIFIED = "verified"
    SATISFIED = "satisfied"
    UNVERIFIED = "unverified"
    FAILED = "failed"
    BLOCKED = "blocked"
    EXHAUSTED = "exhausted"
    AWAITING_USER = "awaiting_user"


@dataclass(frozen=True)
class CompletionRequirements:
    required_artifacts: tuple[str, ...] = ()
    verifier_required: bool = False
    executable_verifier_available: bool = False
    verifier_commands: tuple[str, ...] = ()
    # Host workspace used by unattended/native runs.  When supplied, a
    # successful tool event is not enough: the declared artifact must also
    # exist in this workspace at completion time.
    workspace_root: str = ""
    # Commands the user's own instruction literally asked to have run. Each one
    # needs its own successful, current execution evidence; an unrelated
    # passing verifier never stands in for it. Derived only from the user
    # instruction (never from model output, tool results or the event stream).
    required_commands: tuple[str, ...] = ()
    # Run directives whose command could not be read literally and safely. They
    # are recorded so the gap is explicit; no evidence is ever attributed to them.
    unresolved_commands: tuple[str, ...] = ()
    # Set only from the trusted request or the server turn contract.
    action_requested: bool = False
    # Whether the user's own words order a change to their mail ('change') or ask about something ('question').
    mail_request: str = ''

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data.pop("action_requested")
        data.pop("mail_request")
        data["required_artifacts"] = list(self.required_artifacts)
        data["verifier_commands"] = list(self.verifier_commands)
        # Emitted only when present so every other payload keeps its prior shape.
        for key in ("required_commands", "unresolved_commands"):
            if getattr(self, key):
                data[key] = list(getattr(self, key))
            else:
                data.pop(key, None)
        return data


@dataclass(frozen=True)
class EvidenceEvent:
    event_id: str
    kind: EvidenceKind
    success: bool
    authoritative: bool
    round: int | None = None
    tool: str = ""
    artifact_path: str = ""
    exit_code: int | None = None
    command_sha256: str = ""
    output_sha256: str = ""
    detail: str = ""
    action_id: str = ""
    execution_id: str = ""
    artifact_id: str = ""
    verification_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["kind"] = self.kind.value
        return data


EXTERNAL_EFFECT_UNVERIFIED = "an external operation's resulting state was not independently verified"


@dataclass(frozen=True)
class CompletionDecision:
    status: CompletionStatus
    can_complete: bool
    reason: str
    evidence_ids: tuple[str, ...] = ()
    missing_artifacts: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["status"] = self.status.value
        data["evidence_ids"] = list(self.evidence_ids)
        data["missing_artifacts"] = list(self.missing_artifacts)
        return data


_ARTIFACT_PATH = r"(?:/|\./|\.\./)?[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*\.[A-Za-z0-9]{1,12}"
_ARTIFACT_REQUEST_RE = re.compile(
    rf"\b(?:writ(?:e|ten)|creat(?:e|ed)|make|made|sav(?:e|ed)|produc(?:e|ed)|"
    rf"generat(?:e|ed)|export(?:ed)?|edit(?:ed)?|modif(?:y|ied)|updat(?:e|ed)|"
    rf"fix(?:ed)?|put|plac(?:e|ed))\b"
    rf"[^\n]{{0,80}}?(?P<path>{_ARTIFACT_PATH})",
    re.IGNORECASE,
)
_OUTPUT_PATH_RE = re.compile(
    rf"\b(?:output|artifact)(?:\s+(?:file|path))?\b[^\n]{{0,40}}?(?P<path>{_ARTIFACT_PATH})",
    re.IGNORECASE,
)
_EXPLICIT_OUTPUT_FILE_RE = re.compile(
    rf"\b(?:to|at|as|into)\s+(?:the\s+|a\s+)?(?:single\s+)?(?:file|path)\s+(?P<path>{_ARTIFACT_PATH})",
    re.IGNORECASE,
)
_NAMED_OUTPUT_FILE_RE = re.compile(
    rf"\b(?:in|into)\s+(?:a|the)\s+file\s+(?:called|named)\s+(?P<path>{_ARTIFACT_PATH})",
    re.IGNORECASE,
)
_EXPLICIT_OUTPUT_DIRECTORY_RE = re.compile(
    r"\b(?:sav(?:e|ed)|writ(?:e|ten)|creat(?:e|ed)|make|made|produc(?:e|ed)|"
    r"generat(?:e|ed)|export(?:ed)?|put|plac(?:e|ed))\b"
    r"[^\n]{0,100}?\b(?:in|into|to|under|inside)\s+"
    r"[`'\"]?(?P<path>/(?:[A-Za-z0-9_.-]+/)*[A-Za-z0-9_.-]+/?)"
    r"(?=[`'\"\s.,;:]|$)",
    re.IGNORECASE,
)
_LOCALIZED_OUTPUT_DIRECTORY_RE = re.compile(
    r"(?:保存(?:到|至|入)?|创建|生成|输出(?:到|至|入)?)"
    r"[^\n]{0,80}?"
    r"[`'\"]?(?P<path>/(?:[A-Za-z0-9_.-]+/)*[A-Za-z0-9_.-]+/)"
    r"(?=[`'\"\s.,;:，。；：]|$)",
    re.IGNORECASE,
)
_LOCALIZED_ARTIFACT_REQUEST_RE = re.compile(
    rf"(?:保存(?:为|到)?|写入|创建|生成|输出(?:为|到)?|"
    rf"保存|書き込|作成|生成|出力|저장|작성|생성|출력)"
    rf"[^\n]{{0,80}}?(?P<path>{_ARTIFACT_PATH})",
    re.IGNORECASE,
)
_MUTATION_COMMAND_RE = re.compile(
    r"(?:\b(?:write_file|edit_file|apply_patch|touch|tee|cp|mv|mkdir|ln|install)\b|"
    r"\b(?:ffmpeg|sox)\b[^\n;&|]*(?:/workspace/|\.(?:mp4|webm|mov|mkv|avi|mp3|wav|m4a|aac|flac|ogg|opus)\b)|"
    r"\bsed\s+-[A-Za-z]*i[A-Za-z]*(?:\.[^\s;&|]+)?\b|\bperl\s+-p?i(?:[A-Za-z]*)?\b|"
    r"(?:^|\s)>{1,2}\s*|"
    r"\.(?:save|savefig|write_text|write_bytes|to_csv|to_json|to_excel|to_parquet|"
    r"to_html|to_markdown|to_pickle|to_feather|mkdir|symlink_to|rename|replace|"
    r"unlink)\s*\(|"
    r"\b(?:os\.(?:makedirs|mkdir|rename|replace|remove|unlink|symlink)|"
    r"shutil\.(?:copy|copy2|copyfile|copytree|move))\s*\(|"
    r"\bopen\s*\([^\n]{0,240}?[\"'](?:w|a|x)[+b]?[\"'])",
    re.IGNORECASE,
)


def command_is_test(command: str) -> bool:
    """Return whether a shell command executes a recognized test runner."""
    return is_test_command(_command_text(str(command or "")))


def _clean_path(value: str) -> str:
    return str(value or "").strip().strip("`'\"").rstrip(".,;:)")


def _is_prose_abbreviation(value: str) -> bool:
    return _clean_path(value).lower() in {"e.g", "i.e"}


def _artifact_match_is_negated(instruction: str, match: re.Match[str]) -> bool:
    """Reject paths attached to an explicitly negated mutation verb."""

    prefix = instruction[max(0, match.start() - 32):match.start()]
    return bool(re.search(r"(?:do\s+not|don't|must\s+not|never)\s+$", prefix, re.IGNORECASE))


def _artifact_match_is_callable(instruction: str, match: re.Match[str], path: str) -> bool:
    """Reject dotted callable names such as ``json.dumps(...)`` as artifacts."""

    if "/" in path or "\\" in path:
        return False
    if instruction[match.end("path"):].startswith("("):
        return True
    # Procedural prompts often name existence helpers without parentheses,
    # e.g. "verify with os.path.exists or ls". They are code references, not
    # output filenames, even though the generic path regex sees an extension.
    return bool(re.fullmatch(r"(?:os\.path|pathlib\.Path|Path)\.[A-Za-z_]\w*", path))


def _artifact_match_is_email_host(instruction: str, match: re.Match[str]) -> bool:
    """Reject either dotted portion of an email address as an output path."""

    start = match.start("path")
    prefix = instruction[max(0, start - 80):start]
    return instruction[match.end("path"):].startswith("@") or bool(
        re.search(r"[A-Za-z0-9_.+-]+@$", prefix)
    )


def _workspace_path_identity(value: str) -> str:
    """Return a stable identity for native workspace path aliases."""

    path = _clean_path(value).replace("\\", "/")
    for prefix in ("/tmp_workspace/", "/workspace/"):
        if path.startswith(prefix):
            return path[len(prefix):]
    return path


def _known_input_is_explicit_mutation_target(instruction: str, path: str) -> bool:
    """Preserve a known input only when the user explicitly asks to edit it.

    Input descriptions commonly say that a file is "saved in" or is a
    "post-write checklist".  Those phrases must not turn read-only evidence
    into a required output artifact.  Direct edit/update requests remain
    supported.
    """

    escaped = re.escape(_clean_path(path))
    active_edit = rf"(?<![-\w])(?:edit|modify|update|fix)\s+(?:the\s+)?[`'\"]?{escaped}"
    direct_create = (
        rf"(?<![-\w])(?:write|create|make|save|produce|generate|export|put|place)"
        rf"\s+[`'\"]?{escaped}"
    )
    directed_create = (
        rf"(?<![-\w])(?:write|create|make|save|produce|generate|export|put|place)"
        rf"\b[^\n]{{0,80}}?\b(?:to|into|at|as|under|inside)\s+"
        rf"(?:the\s+|a\s+)?[`'\"]?{escaped}"
    )
    return any(
        re.search(pattern, instruction, re.IGNORECASE)
        for pattern in (active_edit, direct_create, directed_create)
    )


def _unquoted_statements(text: str) -> Iterable[tuple[str, str]]:
    """Yield original statements and their reportable prose, with quotes masked.

    Mask before splitting so punctuation inside an example cannot change the
    scope of the surrounding sentence. Inline code identifiers stay visible.
    """
    def mask(match: re.Match[str]) -> str:
        value = match.group()
        # Quotation marks around an artifact identify a target, rather than
        # quote a report. Keep that target available for exact path matching.
        if value[0] in {'"', "'"} and re.fullmatch(_ARTIFACT_PATH, value[1:-1]):
            return ' ' + value[1:-1] + ' '
        return re.sub(r'[^\n]', ' ', value)

    masked = re.sub(
        r'```[\s\S]*?```|~~~[\s\S]*?~~~|"[^"\n]*"|(?<!\w)\'[^\'\n]*\'(?!\w)',
        mask, text,
    )
    start = 0
    for boundary in re.finditer(r'(?<=[.!?;])(?=\s)|(?<=\n)', masked):
        end = boundary.start()
        if end > start:
            yield text[start:end], masked[start:end].replace('`', ' ')
        start = end
    if start < len(text):
        yield text[start:], masked[start:].replace('`', ' ')


# The existing resource-claim vocabulary, shared by the identity check and the
# receipt association. It is not a dictionary of accepted phrasings.
_RESOURCE_CLAIM_VERB = re.compile(r'\b(created|added|updated|edited|modified|wrote|written|saved|stored)\b', re.I)
_RESOURCE_CLAIM_ACTIONS = {'created': 'create', 'added': 'create',
                           'updated': 'update', 'edited': 'update', 'modified': 'update'}
_RESOURCE_IDENTITY = re.compile(
    r'"([^"\n]+)"|\'([^\'\n]+)\'|`([^`\n]+)`|\*\*([^*\n]+)\*\*|'
    r'([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})', re.I)
_CONFIRMED_ACTIONS = {'create': 'created', 'update': 'updated'}


def resource_receipt(commit: Any) -> dict[str, Any]:
    """The server-owned identity of one confirmed owner-bound resource commit."""
    return {'family': commit.resource, 'owner': commit.owner, 'session_id': commit.session_id,
            'project_id': commit.project_id, 'operation': commit.action, 'record_id': commit.record_id,
            'revision': commit.revision, 'settlement': 'committed_current_revision'}


_LABEL_UNSAFE = re.compile(r'[\x00-\x1f\x7f-\x9f\u200b-\u200f\u2028-\u202e\u2060-\u206f\ufeff]+')
# Text that the web renderer and CommonMark both show unchanged between quotes:
# no emphasis, link, domain, math, HTML or emoji-shortcode syntax.
_LABEL_PLAIN = re.compile(r"(?:[^\W_]|[ ,'?!()%+=\-…]|[.:](?= |$))*")


def _display_label(value: Any) -> str:
    """Untrusted record text as one inert literal.

    Control, bidirectional and line-separator characters collapse to a single
    space. Plain text stays in quotes. Anything else is a code span, which is
    shown verbatim: the web renderer has no backslash escapes, and reads an
    escaped parenthesis or bracket as math. A backtick would end the span, so
    it is shown as an apostrophe.
    """
    label = ' '.join(_LABEL_UNSAFE.sub(' ', str(value)).split())
    label = label if len(label) <= 160 else label[:159].rstrip() + '…'
    if _LABEL_PLAIN.fullmatch(label):
        return '"' + label + '"'
    return '`' + label.replace('`', "'") + '`'


def resource_confirmation(commits: Iterable[Any]) -> str:
    """Deterministic user-visible confirmation of confirmed resource commits."""
    facts = []
    for commit in commits:
        verb = _CONFIRMED_ACTIONS.get(commit.action, 'saved')
        facts.append(f'The application {verb} {commit.resource} {_display_label(commit.label or commit.record_id)}.')
    return ' '.join(dict.fromkeys(facts))


def _execution_obligation(requirements: CompletionRequirements) -> bool:
    """A derived view of the existing contract, never a separate declaration."""
    return bool(requirements.required_artifacts or requirements.verifier_required
                or requirements.executable_verifier_available or requirements.verifier_commands
                or requirements.required_commands)


_EXPLANATORY_REQUEST = re.compile(
    r'^\s*(?:please\s+|(?:can|could|would)\s+you\s+)?'
    r'(?:explain|describe|summari[sz]e|teach|discuss|'
    r'show\s+(?:me\s+)?(?:an?\s+)?example|how\b)', re.I)


def requested_commands_in(instruction: str) -> "VerificationRequests":
    """Literal commands in the user's own words: no attachment text, no explanatory statements."""
    return requested_verification_commands(''.join(
        statement for statement, scoped in _unquoted_statements(user_request_text(instruction))
        if not _EXPLANATORY_REQUEST.search(scoped)))


_requested_commands = requested_commands_in


def infer_completion_requirements(
    instruction: str,
    *,
    executable_verifier_available: bool = False,
    verifier_commands: Sequence[str] = (),
    known_input_paths: Sequence[str] = (),
    command_instruction: str | None = None,
) -> CompletionRequirements:
    """Infer only explicitly requested output/edit paths from an instruction."""

    # Explanations can contain imperative examples. Their embedded actions
    # are not requests to execute those actions. Keep independent requests in
    # other statements, and keep explicitly supplied verifier requirements.
    explanatory_request = re.compile(
        r'^\s*(?:please\s+|(?:can|could|would)\s+you\s+)?'
        r'(?:explain|describe|summari[sz]e|teach|discuss|'
        r'show\s+(?:me\s+)?(?:an?\s+)?example|how\b)', re.I)
    text = ''.join(scoped for _, scoped in _unquoted_statements(str(instruction or ''))
                   if not explanatory_request.search(scoped))
    paths: list[str] = []
    for pattern in (
        _ARTIFACT_REQUEST_RE,
        _OUTPUT_PATH_RE,
        _EXPLICIT_OUTPUT_FILE_RE,
        _NAMED_OUTPUT_FILE_RE,
        _LOCALIZED_ARTIFACT_REQUEST_RE,
        _EXPLICIT_OUTPUT_DIRECTORY_RE,
        _LOCALIZED_OUTPUT_DIRECTORY_RE,
    ):
        for match in pattern.finditer(text):
            path = _clean_path(match.group("path"))
            if _artifact_match_is_negated(text, match):
                continue
            if _artifact_match_is_callable(text, match, path):
                continue
            if _artifact_match_is_email_host(text, match):
                continue
            if path and not _is_prose_abbreviation(path) and path not in paths:
                paths.append(path)
    paths = [path.rstrip("/") if path != "/" else path for path in paths]
    paths = list(dict.fromkeys(paths))
    input_identities = {
        _workspace_path_identity(path)
        for path in known_input_paths
        if _clean_path(path)
    }
    if input_identities:
        paths = [
            path
            for path in paths
            if _workspace_path_identity(path) not in input_identities
            or _known_input_is_explicit_mutation_target(text, path)
        ]
    # When the instruction names an absolute output directory and then gives
    # relative example filenames (for example ``1.tex, 2.tex, ...``), the
    # directory is the actual completion contract.  Treating the first example
    # filename as a root-level required artifact causes false blocked runs and
    # can provoke destructive repair calls outside the output directory.
    explicit_directories = [
        path
        for path in paths
        if path.startswith("/") and not Path(path).suffix
    ]
    if explicit_directories:
        paths = [
            path
            for path in paths
            if path in explicit_directories
            or any(path.startswith(directory.rstrip("/") + "/") for directory in explicit_directories)
        ]
        explicit_files = [path for path in paths if Path(path).suffix]
        if explicit_files:
            paths = [
                path for path in paths
                if path not in explicit_directories
                or not any(file.startswith(path.rstrip("/") + "/") for file in explicit_files)
            ]
    cleaned_verifier_commands = tuple(dict.fromkeys(
        str(command or "").strip()
        for command in verifier_commands
        if str(command or "").strip()
    ))
    requested = _requested_commands(instruction if command_instruction is None else command_instruction)
    explicit_test_request = re.search(
        r'(?:^|[.;\n]|\b(?:and|then))\s*'
        r'(?:please\s+|(?:can|could|would)\s+you\s+)?'
        r'(?:run|execute)\s+(?:(?:the|all|a|full)\s+)*'
        r'(?:tests?\b|test\s+suite\b|pytest\b|unittest\b|npm\s+test\b)', text, re.I)
    verifier_required = executable_verifier_available or bool(cleaned_verifier_commands) or bool(requested.commands) or bool(
        explicit_test_request or (paths and re.search(
            r"\b(?:then|after(?:wards)?|and)\b[^\n]{0,100}\b(?:test|verify|check|validate)\b",
            text,
            re.IGNORECASE,
        ))
    )
    return CompletionRequirements(
        required_artifacts=tuple(paths),
        verifier_required=verifier_required,
        executable_verifier_available=(
            executable_verifier_available or bool(cleaned_verifier_commands) or bool(explicit_test_request)
        ),
        verifier_commands=cleaned_verifier_commands,
        required_commands=requested.commands,
        unresolved_commands=requested.unresolved,
    )


def requirements_from_runtime_context(
    context: Mapping[str, Any] | None,
    *,
    instruction: str = "",
    command_instruction: str | None = None,
) -> CompletionRequirements:
    """``command_instruction`` is the trusted user text the literal commands are read from
    (default: ``instruction``). Nothing else can introduce a required command."""
    runtime_context = context or {}
    known_inputs: list[str] = []
    for value in runtime_context.get("input_files") or ():
        path = _clean_path(str(value or ""))
        if path:
            known_inputs.append(path)

    raw = runtime_context.get("completion_requirements")
    if not isinstance(raw, Mapping):
        return infer_completion_requirements(
            instruction,
            known_input_paths=known_inputs,
            command_instruction=command_instruction,
        )
    # A declared contract does not replace the user's own words: a command the
    # instruction literally asked to run stays required. Declared dictionaries
    # (client or event stream) cannot add or remove it.
    requested = _requested_commands(instruction if command_instruction is None else command_instruction)
    paths = raw.get("required_artifacts")
    if not isinstance(paths, (list, tuple)):
        paths = ()
    cleaned = tuple(
        path
        for value in paths
        if (path := _clean_path(str(value or "")))
    )
    input_identities = {
        _workspace_path_identity(path) for path in known_inputs
    }
    if input_identities:
        cleaned = tuple(
            path
            for path in cleaned
            if _workspace_path_identity(path) not in input_identities
            or _known_input_is_explicit_mutation_target(instruction, path)
        )
    verifier_commands = raw.get("verifier_commands")
    if not isinstance(verifier_commands, (list, tuple)):
        verifier_commands = ()
    cleaned_verifier_commands = tuple(dict.fromkeys(
        str(command or "").strip()
        for command in verifier_commands
        if str(command or "").strip()
    ))
    return CompletionRequirements(
        required_artifacts=cleaned,
        verifier_required=bool(raw.get("verifier_required")) or bool(requested.commands),
        executable_verifier_available=(
            bool(raw.get("executable_verifier_available"))
            or bool(cleaned_verifier_commands)
        ),
        verifier_commands=cleaned_verifier_commands,
        workspace_root=_clean_path(str(raw.get("workspace_root") or "")),
        required_commands=requested.commands,
        unresolved_commands=requested.unresolved,
    )


def _digest(value: str) -> str:
    return hashlib.sha256(str(value or "").encode("utf-8", errors="replace")).hexdigest()


def _path_is_mentioned(command: str, required_path: str) -> bool:
    command = str(command or "")
    path = _clean_path(required_path)
    if not path:
        return False
    return path in command or Path(path).name in command


def _artifact_path_matches_required(artifact_path: str, required_path: str, workspace: str = "") -> bool:
    artifact = str(artifact_path or '').strip()
    required = _clean_path(required_path)
    if not artifact or not required:
        return False
    return artifact_identity(artifact, workspace) == artifact_identity(required, workspace)


def _explicit_tool_paths(tool: str, command: str) -> list[str]:
    if tool == "write_file":
        try:
            args = json.loads(command or "{}")
        except (TypeError, json.JSONDecodeError):
            args = None
        if isinstance(args, Mapping):
            path = str(args.get("path") or "").strip()
            return [path] if path else []
        # Keep compatibility with the legacy ``path\ncontent`` transport.
        path = (str(command or "").splitlines()[0] if command else "").strip()
        return [path] if path else []
    if tool == "edit_file":
        try:
            args = json.loads(command or "{}")
        except (TypeError, json.JSONDecodeError):
            return []
        path = str(args.get("path") or "").strip() if isinstance(args, dict) else ""
        return [path] if path else []
    if tool == "apply_patch":
        try:
            args = json.loads(command or "{}")
        except (TypeError, json.JSONDecodeError):
            args = None
        if isinstance(args, Mapping):
            patch = args.get("patch")
            command = patch if isinstance(patch, str) else ""
        # Line by line: a MULTILINE pattern with \s*(.+)$ backtracks
        # polynomially on long whitespace runs and can cross line ends.
        patch_paths = []
        for raw_line in (command or "").splitlines():
            pm = re.match(r"^\*\*\* (?:Add|Update|Delete) File:", raw_line)
            if pm:
                candidate = raw_line[pm.end():].strip()
                if candidate and _clean_path(candidate):
                    patch_paths.append(candidate)
        return patch_paths
    if tool == "inspect_media":
        try:
            args = json.loads(command or "{}")
        except (TypeError, json.JSONDecodeError):
            return []
        path = (
            _clean_path(str(args.get("output_path") or ""))
            if isinstance(args, dict)
            else ""
        )
        paths = [path] if path else []
        if isinstance(args, dict) and isinstance(args.get("exports"), list):
            for item in args["exports"]:
                if not isinstance(item, dict):
                    continue
                export_path = _clean_path(str(item.get("output_path") or ""))
                if export_path and export_path not in paths:
                    paths.append(export_path)
        return paths
    if tool == "private_browser":
        try:
            args = json.loads(command or "{}")
        except (TypeError, json.JSONDecodeError):
            return []
        if not isinstance(args, Mapping):
            return []
        action = str(args.get("action") or "").strip().lower()
        if action == "screenshot":
            path = _clean_path(str(args.get("path") or ""))
            return [path] if path else []
        if action != "batch" or not isinstance(args.get("commands"), list):
            return []
        paths: list[str] = []
        for item in args["commands"]:
            if isinstance(item, Mapping):
                item_action = str(item.get("action") or "").strip().lower()
                item_path = item.get("path")
            elif isinstance(item, (list, tuple)) and item:
                item_action = str(item[0] or "").strip().lower()
                item_path = item[1] if len(item) > 1 else ""
            else:
                continue
            if item_action != "screenshot":
                continue
            path = _clean_path(str(item_path or ""))
            if path and path not in paths:
                paths.append(path)
        return paths
    return []


def _command_text(value: str) -> str:
    text = str(value or "").strip()
    if not text.startswith("{"):
        return text
    try:
        payload = json.loads(text)
    except (TypeError, json.JSONDecodeError):
        return text
    if not isinstance(payload, Mapping):
        return text
    for key in ("command", "cmd", "shell"):
        command = payload.get(key)
        if isinstance(command, str) and command.strip():
            return command.strip()
    return text


def _matches_declared_verifier(command: str, expected: Sequence[str]) -> bool:
    actual = executable_words(_command_text(command))
    if not actual:
        return False
    return any(
        normalized == actual
        for item in expected
        if (normalized := executable_words(str(item or "")))
    )


def command_has_mutation_effect(command: str) -> bool:
    """Return whether a shell or Python command visibly mutates workspace state."""

    return bool(_MUTATION_COMMAND_RE.search(_command_text(command)))


def _event_id(payload: Mapping[str, Any], occurrence: int) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return "ev-" + _digest(f"{occurrence}:{canonical}")[:16]


# Words that can sit before "actions" / "operations" / "calls" without
# naming an operation ("the two actions", "the requested operations").
_GENERIC_OPERATION_WORDS = frozenset({
    "a", "an", "the", "this", "that", "these", "those", "both", "all", "each", "every", "some",
    "several", "many", "few", "other", "same", "same-named", "its", "my", "your", "their", "our",
    "one", "two", "three", "four", "five", "multiple", "tool", "api", "http", "previous", "next",
    "first", "last", "following", "above", "below", "required", "needed", "necessary", "relevant",
    "requested", "remaining", "individual", "separate", "further", "additional", "more", "any",
})


class EvidenceLedger:
    def __init__(self, requirements: CompletionRequirements | None = None) -> None:
        self.requirements = requirements or CompletionRequirements()
        self.events: list[EvidenceEvent] = []
        self._verification_versions: dict[str, str] = {}
        self._verification_versions_captured = False
        # Retain receipt command identity privately for presentation matching;
        # model prose and client dictionaries never populate this evidence.
        self._verifier_commands: dict[str, tuple[str, ...]] = {}
        # Which of the user's required commands each verifier event literally ran.
        self._required_matches: dict[str, tuple[str, ...]] = {}
        # Wave 4 effect assessments from the run's journal, plus the journal
        # order of actions so receipt evidence and effects share one ordering.
        self.effects: list[dict[str, Any]] = []
        self._action_order: dict[str, int] = {}
        # Receipt operation identity (tool, action, succeeded, action id), kept
        # privately so prose naming an operation can be matched to its receipt.
        self._operations: list[tuple[str, str, bool, str, dict]] = []
        # Attempted changes of the app's own records, and whether anything
        # else was changed too.
        self._application_writes: list[ApplicationWrite] = []
        self._other_effects = False
        self._mail_outcomes: list[MailOutcome] = []
        # The same with the changes that the app refused to run, and how many there were after each action.
        self._mail_calls: list[MailOutcome] = []
        self._mail_calls_after: dict[str, int] = {}
        self._changed_elsewhere = False
        self.uncertain_patch_effect = False
        self.resource_commits = ()
        # Whether every attempted side-effecting operation of the logical turn
        # settled as a confirmed resource commit or another success. Only then
        # can an unnamed acknowledgement be replaced by the confirmed receipts.
        self._acknowledgement_safe = False

    def record_effects(self, entries: Iterable[Mapping[str, Any]], action_order: Mapping[str, int],
                       partial_reads: Iterable[str] = ()) -> None:
        """Consume server-derived effect assessments (never model/client data).

        ``partial_reads`` names read actions whose admitted observation was
        partial (offset/limit, truncation or extraction): such a read cannot
        validate omitted content, so its validation event is not authoritative.
        """
        from dataclasses import replace
        from src.agent_runtime.effects import EffectAssessment
        self.effects = [dict(entry) for entry in entries
                        if isinstance(entry, Mapping) and isinstance(entry.get("assessment"), EffectAssessment)]
        self._action_order = {str(k): v for k, v in action_order.items() if type(v) is int}
        partial = set(partial_reads)
        self.events = [replace(event, authoritative=False, detail="partial read; omitted content is unvalidated")
                       if event.kind == EvidenceKind.ARTIFACT_VALIDATION and event.tool == "read_file"
                       and event.action_id in partial else event for event in self.events]

    def _last_success_ordinal(self, required: str) -> int:
        return max((self._action_order.get(event.action_id, 0) for event in self.events
                    if event.kind == EvidenceKind.ARTIFACT_MUTATION and event.authoritative and event.success
                    and _artifact_path_matches_required(event.artifact_path, required, self.requirements.workspace_root)),
                   default=0)

    def _later_effects(self, required: str) -> list[tuple[dict[str, Any], bool]]:
        """Effects after the artifact's last successful mutation, with targeting."""
        floor = self._last_success_ordinal(required)
        later = []
        for entry in self.effects:
            ordinal = entry.get("ordinal")
            if type(ordinal) is not int or ordinal <= floor:
                continue
            explicit = any(_artifact_path_matches_required(path, required, self.requirements.workspace_root)
                           for path in entry.get("paths") or ())
            if explicit or entry.get("unknown_scope"):
                later.append((entry, explicit))
        return later

    @staticmethod
    def _entry_unsettled(entry: Mapping[str, Any], explicit: bool) -> bool:
        """One effect may have changed state with no settled evidence.

        Explicit targets are unsettled by unknown/timed-out/cancelled outcomes
        and by failures after the producer reached its mutation stage (atomic
        refusals keep the earlier artifact). Unknown-scope effects are
        unsettled when nothing captured their settlement: cancellation,
        interruption, or failed process teardown; settled shell/Python changes
        are already tracked through artifact version capture.
        """
        from src.agent_runtime.effects import CleanupState, ExecutionOutcome
        unknown = {ExecutionOutcome.ATTEMPTED, ExecutionOutcome.INTERRUPTED, ExecutionOutcome.CANCELLED,
                   ExecutionOutcome.RUNNING}
        assessment = entry["assessment"]
        if not assessment.unresolved_impact:
            return False
        if assessment.execution in unknown:
            return True
        if explicit:
            return (assessment.execution is ExecutionOutcome.TIMED_OUT
                    or (assessment.execution is ExecutionOutcome.FAILED and bool(entry.get("mutation_attempted"))))
        return assessment.cleanup is CleanupState.FAILED

    def _effect_unsettled(self, required: str) -> bool:
        """A later operation may have partially changed this artifact."""
        return any(self._entry_unsettled(entry, explicit) for entry, explicit in self._later_effects(required))

    def _current_effects(self) -> list[dict[str, Any]]:
        """Effects of this journal's own actions, in action order."""
        return sorted((entry for entry in self.effects if type(entry.get("ordinal")) is int),
                      key=lambda entry: entry["ordinal"])

    def _contradicted_target(self) -> str:
        """A changed file whose latest effect a fresh readback contradicts.

        Only the latest effect per target counts: an earlier effect superseded
        by a later requested write is history, not a contradiction.
        """
        from src.agent_runtime.effects import EffectVerdict
        latest: dict[str, dict[str, Any]] = {}
        for entry in self._current_effects():
            for path in entry.get("paths") or ():
                latest[path] = entry
        return next((path for path, entry in latest.items()
                     if entry["assessment"].verdict is EffectVerdict.CONTRADICTED), "")

    @property
    def mail(self) -> MailReport:
        """The mail changes that the built-in email server reported on."""
        return MailReport(
            self._mail_calls, changed_elsewhere=self._changed_elsewhere, request=self.requirements.mail_request,
            mail_was_read=any(ok and tool in {"mcp__email__list_emails", "mcp__email__search_emails", "mcp__email__read_email"}
                              for tool, _action, ok, _id, _arguments in self._operations))

    def only_mail_effects(self) -> bool:
        """Nothing outside the built-in email server could be what a claim refers to.

        Its other changes, such as a blocked sender, have their own line when they fail.
        """
        return not self.uncertain_patch_effect and all(
            str(entry.get("tool") or "").startswith("mcp__email__")
            for entry in self.unverified_external_effects())

    def unverified_external_effects(self) -> list[dict[str, Any]]:
        """Executed external effects whose resulting state is not verified.

        A remote acknowledgement is execution evidence only. Without an
        admitted independent readback these effects never support a
        definitive statement that the external state changed.
        """
        from src.agent_runtime.effects import EffectVerdict
        return [entry for entry in self.effects if entry.get("external")
                and entry["assessment"].verdict not in {EffectVerdict.VERIFIED, EffectVerdict.NOT_EXECUTED}]

    def effect_disclosures(self) -> tuple[str, ...]:
        """Server-authored facts for unverified mutations."""
        from src.agent_runtime.effects import ExecutionOutcome
        from src.agent_runtime.user_mcp import describe, only_looks_up
        facts = []
        if self.uncertain_patch_effect:
            facts.append("Patch effect is unverified; the mutation may have occurred.")
        facts.extend(self.mail.notices())
        reported_mail = {item.action_id for item in self._mail_outcomes}
        for entry in self.unverified_external_effects():
            if str(getattr(entry["assessment"], "action_id", "") or "") in reported_mail:
                continue
            source = describe(entry.get("tool"))
            tool = (f"{source['tool']} (MCP server: {source['server']})" if source
                    else str(entry.get("tool") or "external operation"))
            execution = entry["assessment"].execution
            if (execution is ExecutionOutcome.REPORTED_SUCCESS
                    and str(entry.get("tool") or "").startswith("mcp__email__")):
                # The built-in email server reports what the mail server confirmed.
                continue
            if execution is ExecutionOutcome.REPORTED_SUCCESS and only_looks_up(entry.get("tool")):
                continue
            if execution is ExecutionOutcome.REPORTED_SUCCESS:
                facts.append(f"External operation {tool} reported success; any external change it made was "
                             "not independently verified.")
            elif execution is ExecutionOutcome.FAILED:
                facts.append(f"External operation {tool} reported failure; it may have partially taken effect.")
            else:
                facts.append(f"External operation {tool} has an unknown outcome; it may or may not have "
                             "taken effect.")
        return tuple(dict.fromkeys(facts))

    def _effect_contradicted(self, required: str) -> str:
        """The latest effect targeting the artifact, if fresh readback contradicts it."""
        from src.agent_runtime.effects import EffectVerdict
        targeting = [entry for entry in self.effects if type(entry.get("ordinal")) is int
                     and any(_artifact_path_matches_required(path, required, self.requirements.workspace_root)
                             for path in entry.get("paths") or ())]
        if not targeting:
            return ""
        latest = max(targeting, key=lambda entry: entry["ordinal"])["assessment"]
        return latest.effect_id if latest.verdict is EffectVerdict.CONTRADICTED else ""

    @classmethod
    def from_tool_events(
        cls,
        tool_events: Iterable[Mapping[str, Any]],
        requirements: CompletionRequirements | None = None,
    ) -> "EvidenceLedger":
        ledger = cls(requirements)
        for event in tool_events or []:
            if isinstance(event, Mapping):
                ledger.record_tool_event(event)
        return ledger

    def _append(
        self,
        *,
        kind: EvidenceKind,
        success: bool,
        authoritative: bool,
        source: Mapping[str, Any],
        artifact_path: str = "",
        detail: str = "",
    ) -> EvidenceEvent:
        command = str(source.get("command") or "")
        output = str(source.get("output") or source.get("error") or "")
        exit_code = source.get("exit_code")
        if not isinstance(exit_code, int) or isinstance(exit_code, bool):
            exit_code = None
        payload = {
            "kind": kind.value,
            "round": source.get("round"),
            "tool": source.get("tool"),
            "artifact_path": artifact_path,
            "exit_code": exit_code,
            "command_sha256": _digest(command),
            "output_sha256": _digest(output),
        }
        action_id = str(source.get('action_id') or '')
        execution_id = str(source.get('execution_id') or '')
        if action_id:
            payload.update(action_id=action_id, execution_id=execution_id)
        evidence = EvidenceEvent(
            event_id=_event_id(payload, len(self.events)),
            kind=kind,
            success=success,
            authoritative=authoritative,
            round=int(source["round"]) if isinstance(source.get("round"), int) else None,
            tool=str(source.get("tool") or ""),
            artifact_path=artifact_path,
            exit_code=exit_code,
            command_sha256=payload["command_sha256"],
            output_sha256=payload["output_sha256"],
            detail=detail,
            action_id=action_id,
            execution_id=execution_id,
            artifact_id=artifact_identity(artifact_path, self.requirements.workspace_root) if artifact_path else '',
            verification_id=('verification-' + _event_id(payload, len(self.events)))
            if kind in {EvidenceKind.VERIFIER_RESULT, EvidenceKind.ARTIFACT_VALIDATION} else '',
        )
        self.events.append(evidence)
        return evidence

    def record_tool_event(self, event: Mapping[str, Any]) -> None:
        tool = str(event.get("tool") or "")
        command = str(event.get("command") or "")
        exit_code = event.get("exit_code")
        authoritative = (
            isinstance(exit_code, int) and not isinstance(exit_code, bool)
            and not event.get("blocked") and not event.get("approval_required")
            and event.get("execution_attempted") is not False
        )
        success = authoritative and exit_code == 0 and not event.get('error')
        if not authoritative:
            success = not bool(event.get("error"))
        # ActionJournal supplies these server-owned fields. Application
        # operations can settle without producing any subprocess status.
        if "operation_authoritative" in event and tool != "host_shell":
            authoritative = (
                event.get("operation_authoritative") is True
                and event.get("execution_attempted") is True
                and not event.get("blocked") and not event.get("approval_required")
            )
            success = authoritative and event.get("operation_success") is True and not event.get("error")
            if tool in {"bash", "python"}:
                process_exit = event.get("subprocess_exit_code")
                authoritative = authoritative and type(process_exit) is int
                success = success and authoritative and process_exit == 0
                event = {**event, "exit_code": process_exit}
        try:
            arguments = json.loads(command) if command.lstrip().startswith("{") else {}
        except (TypeError, json.JSONDecodeError):
            arguments = {}
        action = arguments.get("action") if isinstance(arguments, Mapping) else ""
        if not action and not arguments:
            action = line_action(tool, command)
        self._record_application_write(event, tool, command, arguments, bool(authoritative and success))
        self._mail_calls_after[str(event.get("action_id") or "")] = len(self._mail_calls)
        self._operations.append((tool, action if isinstance(action, str) else "",
                                 bool(authoritative and success), str(event.get("action_id") or ""),
                                 arguments if isinstance(arguments, dict) else {}))
        self._append(
            kind=EvidenceKind.TOOL_RESULT,
            success=success,
            authoritative=authoritative,
            source=event,
        )

        if tool == 'apply_patch' and authoritative and event.get('effect_uncertain') is True:
            self.uncertain_patch_effect = True

        if tool == 'write_file' and event.get('write_noop') is True:
            return

        explicit_paths = _explicit_tool_paths(tool, command)
        mutation_paths = list(explicit_paths)
        observed_changes = event.get('artifact_changes')
        if isinstance(observed_changes, list) and tool in {'bash', 'python', 'host_shell'}:
            mutation_paths.extend(path for path in self.requirements.required_artifacts
                                  if artifact_identity(path, self.requirements.workspace_root) in observed_changes)
        elif tool in {'bash', 'python', 'host_shell'} and command_has_mutation_effect(command):
            mutation_paths.extend(
                path
                for path in self.requirements.required_artifacts
                if _path_is_mentioned(command, path)
            )
        seen_paths: set[str] = set()
        for path in mutation_paths:
            path = str(path or '').strip()
            if not path or path in seen_paths:
                continue
            seen_paths.add(path)
            self._append(
                kind=EvidenceKind.ARTIFACT_MUTATION,
                success=success,
                authoritative=authoritative and artifact_identity(
                    path, self.requirements.workspace_root) not in event.get('stale_artifacts', ()),
                source=event,
                artifact_path=path,
            )

        if tool == "read_file":
            try:
                read_args = json.loads(command or "{}")
            except (TypeError, json.JSONDecodeError):
                read_args = None
            read_path = (
                str(read_args.get("path") or "").strip()
                if isinstance(read_args, Mapping)
                else command.strip() if read_args is None else ""
            )
            if read_path and any(
                _artifact_path_matches_required(read_path, required, self.requirements.workspace_root)
                for required in self.requirements.required_artifacts
            ):
                self._append(
                    kind=EvidenceKind.ARTIFACT_VALIDATION,
                    success=success,
                    authoritative=authoritative,
                    source=event,
                    artifact_path=read_path,
                    detail="post-write artifact inspection",
                )

        required_ran = tuple(required for required in self.requirements.required_commands
                             if tool in {"bash", "host_shell"} and command_matches(_command_text(command), required))
        if tool in {"bash", "host_shell"} and (command_is_test(_command_text(command)) or required_ran or _matches_declared_verifier(
            command,
            self.requirements.verifier_commands,
        )):
            if authoritative:
                versions = event.get('artifact_versions')
                self._verification_versions = dict(versions) if isinstance(versions, Mapping) else {}
                self._verification_versions_captured = isinstance(versions, Mapping)
            verifier = self._append(
                kind=EvidenceKind.VERIFIER_RESULT,
                success=success,
                authoritative=authoritative,
                source=event,
                detail="executable test/verifier command",
            )
            self._verifier_commands[verifier.event_id] = executable_words(_command_text(command))
            if required_ran:
                self._required_matches[verifier.event_id] = required_ran
        elif tool in {"bash", "host_shell"} and is_validation_command(command) and not mutation_paths:
            for path in self.requirements.required_artifacts:
                if _path_is_mentioned(command, path):
                    self._append(
                        kind=EvidenceKind.ARTIFACT_VALIDATION,
                        success=success,
                        authoritative=authoritative,
                        source=event,
                        artifact_path=path,
                    )

    def _supports_verifier_claim(self, identities: Sequence[str] = (), paths: Sequence[str] = ()) -> bool:
        """Only the current passing verifier may support its named runner.

        A test result stays a test result when an unrelated external effect
        keeps the whole run unverified; it never speaks for that effect.
        """
        if self._evaluate_obligations().status != CompletionStatus.VERIFIED:
            return False
        latest = next((event for event in reversed(self.events)
                       if event.kind == EvidenceKind.VERIFIER_RESULT and event.authoritative), None)
        if latest is None or not latest.success:
            return False
        words = self._verifier_commands.get(latest.event_id, ())
        names = {Path(words[0]).name} if words else set()
        if words and re.fullmatch(r'python(?:\d+(?:\.\d+)*)?', Path(words[0]).name) and '-m' in words:
            module_index = words.index('-m') + 1
            if module_index < len(words):
                names.add(words[module_index])
        return (all(identity in names for identity in identities)
                and all(any(_artifact_path_matches_required(word, path, self.requirements.workspace_root)
                            for word in words) for path in paths))

    def record_resource_commits(self, events, *, owner: str, session_id: str | None = None,
                                project_id: str | None = None, check_scope: bool = False) -> None:
        """Check committed revisions from local producers against the owner's store.

        With ``check_scope`` a receipt must also carry the session and project
        of the request that judges it, so evidence from another chat or project
        cannot support this turn's claims.
        """
        from src.agent_runtime.journal import ResourceCommit
        from src.owner_identity import is_local_operator, owns_record, record_owner_for

        everything, absent = is_local_operator(owner), object()
        events = list(events)
        commits = [(event, commit) for event in events
                   if event.get('operation_authoritative') is True
                   and event.get('operation_success') is True
                   and event.get('execution_attempted') is True
                   and isinstance((commit := event.get('resource_commit')), ResourceCommit)
                   # A collaborator's commit to a shared resource keeps its
                   # owner; the request that made it is the actor.
                   and (commit.actor or commit.owner) == owner
                   and (not check_scope or (commit.session_id == session_id
                                            and commit.project_id == project_id))]
        attempted_effects = [event for event in events if event.get('execution_attempted') is True
                             and capabilities_for_action(str(event.get('tool') or ''),
                                                         str(event.get('command') or '')).effects
                             & SIDE_EFFECTS]
        if not commits:
            return

        from sqlalchemy.exc import SQLAlchemyError
        from src.database import Document, DocumentVersion, Note, SessionLocal

        documents = [commit.record_id for _, commit in commits if commit.resource == 'document']
        notes = [commit.record_id for _, commit in commits if commit.resource == 'note']
        # What is stored now, with the owner it is stored under.
        current = {}
        if documents or notes:
            try:
                with SessionLocal() as db:
                    if documents:
                        rows = db.query(Document.id, DocumentVersion.id, Document.title, Document.owner).join(
                            DocumentVersion, DocumentVersion.document_id == Document.id,
                        ).filter(
                            *(() if everything else (Document.owner == owner,)), Document.is_active.is_(True),
                            Document.id.in_(documents), DocumentVersion.version_number == Document.version_count,
                        )
                        current.update((('document', identifier, revision, title), row_owner)
                                       for identifier, revision, title, row_owner in rows)
                    if notes:
                        from core.notes_sharing import normalize_user, readable_notes_query
                        from src.tools.notes import note_revision

                        # The requester's own notes, plus those shared with them now.
                        readable = (readable_notes_query(db, record_owner_for(owner)) if normalize_user(owner)
                                    else db.query(Note).filter(Note.owner == owner))
                        rows = readable.filter(Note.id.in_(notes)).all()
                        current.update((('note', row.id, note_revision(row), row.title), row.owner) for row in rows)
            except SQLAlchemyError:
                logger.warning("Could not verify committed document or note revisions", exc_info=True)
                current.clear()
        if any(commit.resource == 'memory' for _, commit in commits):
            from src.ai_interaction import _memory_manager
            from src.agent_runtime.identity import digest

            if _memory_manager is not None:
                current.update((('memory', row.get('id'), digest(row), row.get('text')), row.get('owner'))
                               for row in _memory_manager.load(owner=record_owner_for(owner))
                               if owns_record(owner, row.get('owner')))

        confirmed, confirmed_events = [], []
        for event, commit in commits:
            if current.get((commit.resource, commit.record_id, commit.revision, commit.label), absent) == commit.owner:
                confirmed.append(commit)
                confirmed_events.append(event)
                self._append(
                    kind=EvidenceKind.RESOURCE_MUTATION, success=True, authoritative=True, source=event,
                    detail=json.dumps(resource_receipt(commit), sort_keys=True, ensure_ascii=False),
                )
        self.resource_commits = tuple(confirmed)
        # Any failed, uncertain or unconfirmed side effect keeps unnamed prose
        # under the ordinary claim checks: it might describe that operation.
        self._acknowledgement_safe = all(
            event.get('operation_success') is True and not event.get('effect_uncertain')
            and (event.get('resource_commit') is None or any(event is item for item in confirmed_events))
            for event in attempted_effects)

    def acknowledged_resource_commits(self, family: str | None, scope: str, original: str) -> tuple:
        """Confirmed commits an unnamed resource acknowledgement can be replaced with.

        The prose is never the confirmation. A mutation statement that names no
        verifiable identity is associated only with this turn's confirmed
        commits of a compatible operation (and the named family, if any). The
        caller withholds the statement and presents these receipts instead.
        An explicit identity must equal a candidate's label or record ID, and a
        file path is judged by artifact evidence alone. Nothing is associated
        while another attempted side effect of the turn is unsettled.
        """
        verb = _RESOURCE_CLAIM_VERB.search(scope)
        if verb is None or not self.resource_commits or not self._acknowledgement_safe:
            return ()
        if self.uncertain_patch_effect or self.unverified_external_effects():
            return ()
        if re.search(_ARTIFACT_PATH, scope):
            return ()
        action = _RESOURCE_CLAIM_ACTIONS.get(verb.group().lower())
        candidates = tuple(item for item in self.resource_commits
                           if (action is None or item.action == action)
                           and (family is None or item.resource == family))
        identities = [next(value for value in match.groups() if value is not None)
                      for match in _RESOURCE_IDENTITY.finditer(original)]
        if identities:
            named = tuple(item for item in candidates if any(
                value == item.record_id or value.casefold() == (item.label or '').casefold()
                for value in identities))
            if len(named) != len(identities) or len({item.record_id for item in named}) != len(named):
                return ()
            candidates = named
        return tuple({item.record_id: item for item in candidates}.values())

    def supports_resource_claim(self, resource: str, scope: str, original: str) -> bool:
        """Require one scoped resource identity and the matching committed action."""
        verb = _RESOURCE_CLAIM_VERB.search(scope)
        if verb is None:
            return False
        action = _RESOURCE_CLAIM_ACTIONS.get(verb.group().lower())
        match = re.search(
            rf'\b{resource}\s+(?:(?:titled|named|called|with\s+ID)\s+)?(?:{_RESOURCE_IDENTITY.pattern})',
            original, re.I,
        )
        if match is None or sum(1 for _ in _RESOURCE_IDENTITY.finditer(original)) != 1:
            return False
        target = next(value for value in match.groups() if value is not None)
        matching = {item.record_id for item in self.resource_commits if item.resource == resource
                    and (action is None or item.action == action)
                    and (target == item.record_id or target.casefold() == (item.label or '').casefold())}
        return len(matching) == 1

    def _record_application_write(self, event, tool, command, arguments, succeeded) -> None:
        if event.get("execution_attempted") is False:
            refused = refused_mail_change(tool, arguments, str(event.get("reported") or ""))
            if refused is not None:
                self._mail_calls.append(refused)
            return
        if not capabilities_for_action(tool, command).effects & SIDE_EFFECTS:
            return
        mail = mail_outcome(tool, arguments, str(event.get("reported") or ""), succeeded=succeeded,
                            action_id=str(event.get("action_id") or ""))
        if mail is not None:
            self._mail_outcomes.append(mail)
            self._mail_calls.append(mail)
        else:
            self._changed_elsewhere = True
        write = application_write(
            canonical_tool(tool), _action_from_content(tool, command) or "",
            arguments if isinstance(arguments, dict) else {}, command=command,
            reported=str(event.get("reported") or ""), succeeded=succeeded,
            action_id=str(event.get("action_id") or ""),
        )
        if write is None:
            self._other_effects = True
        else:
            self._application_writes.append(write)

    def record_refused_calls(self, calls: Iterable[Mapping[str, Any]]) -> None:
        """Add the mail changes that were refused before they became actions, each in its place."""
        added = 0
        for call in calls:
            try:
                arguments = json.loads(str(call.get("command") or ""))
            except ValueError:
                continue
            refused = refused_mail_change(str(call.get("tool") or ""), arguments, str(call.get("reported") or ""))
            if refused is not None:
                self._mail_calls.insert(self._mail_calls_after.get(str(call.get("after") or ""), 0) + added, refused)
                added += 1

    def supports_application_claim(self, scope: str, original: str) -> bool:
        """A claim about the app's own records that this turn's operations show."""
        external = {str(getattr(entry["assessment"], "action_id", "") or "")
                    for entry in self.unverified_external_effects()}
        return supports_application_claim(
            self._application_writes, scope, original, external=external,
            only_application_writes=not (self._other_effects or external or self.uncertain_patch_effect))

    def _supports_operation_claim(self, statement: str) -> bool:
        """A run claim that names operations this turn's receipts show succeeded.

        A tool name scopes its actions, selectors and count to the successful
        calls of that tool. Each named operation needs an authoritative
        successful receipt. A claim naming none, or any remote success, stays
        unsupported: a remote acknowledgement never shows the remote state.
        """
        if not self._operations or re.search(r'\bremote\b', statement, re.I):
            return False
        external = {str(getattr(entry["assessment"], "action_id", "") or "")
                    for entry in self.unverified_external_effects()}

        # Bind an action and its selectors to one receipt. An unsuccessful
        # sibling (including the same action on another target) proves nothing.
        text = statement.replace("`", "").strip().rstrip(".!?")
        tools = {tool.lower() for tool, *_ in self._operations if tool}
        named = [m for m in re.finditer(r"\b[\w-]+\b", text)
                 if m.group().lower() in tools or m.group().lower().startswith("manage_")]
        if not named:
            return self._supports_invocations(text, "", external)
        for index, match in enumerate(named):
            tool = match.group().lower()
            start = match.start() if index else 0
            end = named[index + 1].start() if index + 1 < len(named) else len(text)
            if tool not in tools or not self._supports_invocations(text[start:end], tool, external):
                return False
        return True

    def _supports_invocations(self, text, tool, external):
        receipts = []
        seen = set()
        for name, action, ok, identity, args in self._operations:
            if not ok or identity in external or (tool and name.lower() != tool):
                continue
            if identity and identity in seen:
                continue
            seen.add(identity)
            receipts.append((action.lower(), args))
        if not receipts:
            return False
        fields = {}
        for match in re.finditer(
                r"""\b(action|(?:\w+_)?id|index|uid|path|title|query|label)['"]?\s*[=:]\s*"""
                r"""(?:"([^"]*)"|'([^']*)'|([\w./-]+))""", text, re.I):
            key = match[1].lower()
            value = next(v for v in match.groups()[1:] if v is not None)
            if key in fields and fields[key] != value:
                return False
            fields[key] = value
        for match in re.finditer(r"\b(?:on|for)\s+(?:the\s+)?(item|note|event|document|file)\s+#?([\w/-]+)", text, re.I):
            key = "index" if match[1].lower() == "item" else "path" if match[1].lower() == "file" else "id"
            if key in fields and fields[key] != match[2]:
                return False
            fields[key] = match[2]
        explicit = fields.pop("action", "").lower()
        receipts = [(action, args) for action, args in receipts
                    if all(key in args and str(args[key]) == value for key, value in fields.items())]

        actions = []
        if explicit:
            actions.append(explicit)
        word = r"[A-Za-z][\w-]*"
        series = word + rf"(?:(?:,\s*(?:and\s+|then\s+)?|\s+and\s+(?:then\s+)?|\s+then\s+){word})*"
        nouns = r"\s+(?:actions?|operations?|calls?|commands?|requests?)\b(?!\s*[=:])"
        for match in re.finditer(rf"\b({series}){nouns}", text, re.I):
            actions.extend(w for w in re.findall(word, match[1].lower())
                           if w not in _GENERIC_OPERATION_WORDS and w not in {"and", "then", tool})
        if tool:
            # Bare action lists follow a tool name or a labelled list of calls.
            match = re.search(rf"\b{re.escape(tool)}(?:\s+calls?:)?\s+({series})", text, re.I)
            if match:
                words = re.findall(word, match[1].lower())
                if words[0] not in {"tool", "with", "using", "and", "for", "on", "twice", "once",
                                    "three", "call", "calls", "to", "action", "then"}:
                    actions.extend(w for w in words if w not in {"and", "then", "it", "which"})
        if not tool and not actions:
            return False
        if actions:
            receipts = [(action, args) for action, args in receipts if action in actions]
            if any(not any(action == required for action, _ in receipts) for required in actions):
                return False
        count = re.search(r"\b(once|twice|thrice)\b|\b(\d+|one|two|three|four|five)\s+(?:[\w-]+\s+)?(?:times?|calls?|operations?|actions?)\b", text, re.I)
        if count:
            value = (count[1] or count[2]).lower()
            numbers = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
                       "once": 1, "twice": 2, "thrice": 3}
            if str(len(receipts)) != str(numbers.get(value, value)):
                return False
        return bool(receipts)

    def completed_operations(self) -> tuple[str, ...]:
        """"tool action" for each operation with a successful receipt, in order.

        Operations with an unverified external effect are left out: the
        server's own disclosure states those.
        """
        external = {str(getattr(entry["assessment"], "action_id", "") or "")
                    for entry in self.unverified_external_effects()}
        return tuple(dict.fromkeys(f"{tool} {action}".strip() for tool, action, ok, action_id, _ in self._operations
                                   if ok and tool and action_id not in external))

    def ran_a_tool(self) -> bool:
        """Whether any operation of this turn reported success."""
        return any(ok and tool for tool, _, ok, *_ in self._operations)

    def _supports_artifact_claim(self, kind: EvidenceKind, paths: Sequence[str]) -> bool:
        """Match every claimed artifact by identity, never by basename."""
        targets = tuple(paths) or self.requirements.required_artifacts
        if not targets or (not paths and len(targets) != 1):
            return False
        if not paths and self.unverified_external_effects():
            # An unnamed "I updated it" may mean the external effect.
            return False
        for path in targets:
            matching = [event for event in self.events if event.kind == kind and event.authoritative
                        and _artifact_path_matches_required(event.artifact_path, path, self.requirements.workspace_root)]
            successful = [event for event in matching if event.success]
            # Match evaluate(): atomic helper failures preserve the previous
            # successful artifact; a partial shell/Python failure may not.
            destructive_failure = bool(matching and not matching[-1].success
                                       and matching[-1].tool in {'bash', 'python'})
            if not successful or destructive_failure:
                return False
            if self.effects and (self._effect_unsettled(path) or self._effect_contradicted(path)):
                return False
        return True

    def evaluate(
        self,
        *,
        exhausted: bool = False,
        awaiting_user: bool = False,
    ) -> CompletionDecision:
        decision = self._evaluate_obligations(exhausted=exhausted, awaiting_user=awaiting_user)
        if decision.status in {CompletionStatus.VERIFIED, CompletionStatus.SATISFIED}:
            if self.uncertain_patch_effect:
                return CompletionDecision(CompletionStatus.UNVERIFIED, True, "Patch effect is unverified.",
                                          decision.evidence_ids, decision.missing_artifacts)
            if self.unverified_external_effects():
                return CompletionDecision(CompletionStatus.UNVERIFIED, True, EXTERNAL_EFFECT_UNVERIFIED,
                                          decision.evidence_ids, decision.missing_artifacts)
        return decision

    def _evaluate_obligations(
        self,
        *,
        exhausted: bool = False,
        awaiting_user: bool = False,
    ) -> CompletionDecision:
        if awaiting_user:
            return CompletionDecision(
                CompletionStatus.AWAITING_USER,
                False,
                "the run is waiting for user input",
            )
        if exhausted:
            return CompletionDecision(
                CompletionStatus.EXHAUSTED,
                False,
                "the run exhausted its model-round budget",
            )

        verifier_events = [
            event for event in self.events
            if event.kind == EvidenceKind.VERIFIER_RESULT and event.authoritative
        ]
        latest_verifier = verifier_events[-1] if verifier_events else None
        if latest_verifier is not None and not latest_verifier.success:
            return CompletionDecision(
                CompletionStatus.FAILED,
                False,
                "the latest executable verifier failed",
                (latest_verifier.event_id,),
            )

        if latest_verifier and self.requirements.workspace_root:
            for path in self.requirements.required_artifacts:
                identity = artifact_identity(path, self.requirements.workspace_root)
                expected = self._verification_versions.get(identity)
                if expected in {'unobserved', 'missing-or-unreadable'} or (
                    expected is None and self._verification_versions_captured
                ):
                    return CompletionDecision(CompletionStatus.BLOCKED, False,
                                              'artifact version could not be established for verification',
                                              (latest_verifier.event_id,))
                if expected is not None and expected != artifact_version(path, self.requirements.workspace_root):
                    return CompletionDecision(CompletionStatus.BLOCKED, False,
                                              'artifact content changed after verification',
                                              (latest_verifier.event_id,))

        for required in self.requirements.required_artifacts if self.effects else ():
            contradicted = self._effect_contradicted(required)
            if contradicted:
                return CompletionDecision(CompletionStatus.FAILED, False,
                                          "fresh readback contradicts the requested artifact content",
                                          (), (required,))

        if self.effects:
            # Effect obligations hold whether or not artifacts were declared.
            contradicted = self._contradicted_target()
            if contradicted:
                return CompletionDecision(CompletionStatus.FAILED, False,
                                          "fresh readback contradicts the requested state of a changed file",
                                          (), (contradicted,))
            if latest_verifier is not None:
                floor = self._action_order.get(latest_verifier.action_id, 0)
                if any(entry["ordinal"] > floor and self._entry_unsettled(entry, bool(entry.get("paths")))
                       for entry in self._current_effects()):
                    return CompletionDecision(
                        CompletionStatus.BLOCKED, False,
                        "a later operation may have changed state after the latest executable verifier",
                        (latest_verifier.event_id,))

        satisfied_ids: list[str] = []
        missing: list[str] = []
        unsettled: list[str] = []
        workspace_root = str(self.requirements.workspace_root or "").strip()
        for required in self.requirements.required_artifacts:
            matches = [
                event for event in self.events
                if event.kind == EvidenceKind.ARTIFACT_MUTATION
                and _artifact_path_matches_required(event.artifact_path, required, self.requirements.workspace_root)
            ]
            authoritative = [
                event for event in matches
                if event.authoritative
            ]
            latest = authoritative[-1] if authoritative else None
            successful = [event for event in authoritative if event.success]
            latest_success = successful[-1] if successful else None
            # Failed shell/Python mutations may have already truncated or
            # partially overwritten a file before returning non-zero. Atomic
            # helper failures (write_file/edit_file/apply_patch) preserve the
            # last successful artifact and therefore do not erase its evidence.
            destructive_failure = bool(
                latest is not None
                and not latest.success
                and latest.tool in {"bash", "python"}
            )
            filesystem_missing = False
            if latest_success is not None and workspace_root:
                try:
                    root = Path(workspace_root).resolve()
                    identity = artifact_identity(required, workspace_root)
                    candidate = (root / identity.removeprefix('workspace:')).resolve() if identity.startswith('workspace:') else Path(required).resolve()
                    candidate.relative_to(root)
                    filesystem_missing = not workspace_artifact_is_usable(candidate)
                except (OSError, RuntimeError, ValueError):
                    filesystem_missing = True
            if latest_success is None or destructive_failure or filesystem_missing:
                missing.append(required)
            elif self.effects and self._effect_unsettled(required):
                # Earlier success is historical; a later possible change to
                # this artifact has no settled evidence.
                unsettled.append(required)
            else:
                satisfied_ids.append(latest_success.event_id)
        if missing or unsettled:
            return CompletionDecision(
                CompletionStatus.BLOCKED,
                False,
                "required artifacts lack successful mutation evidence" if missing else
                "a later operation may have changed a required artifact without settled evidence",
                tuple(satisfied_ids),
                tuple([*missing, *unsettled]),
            )

        latest_mutation_index = max(
            (
                index
                for index, event in enumerate(self.events)
                if event.kind == EvidenceKind.ARTIFACT_MUTATION
                and event.authoritative
                and event.success
            ),
            default=-1,
        )
        latest_verifier_index = (
            max(
                index
                for index, event in enumerate(self.events)
                if event is latest_verifier
            )
            if latest_verifier is not None
            else -1
        )
        if (
            latest_verifier is not None
            and latest_mutation_index > latest_verifier_index
        ):
            return CompletionDecision(
                CompletionStatus.BLOCKED,
                False,
                "the latest executable verifier predates the latest artifact mutation",
                tuple(satisfied_ids),
            )

        current_validation_ids: list[str] = []
        for required in self.requirements.required_artifacts:
            matching_mutation_indices = [
                index
                for index, event in enumerate(self.events)
                if event.kind == EvidenceKind.ARTIFACT_MUTATION
                and event.authoritative
                and event.success
                and _artifact_path_matches_required(event.artifact_path, required, self.requirements.workspace_root)
            ]
            matching_validations = [
                (index, event)
                for index, event in enumerate(self.events)
                if event.kind == EvidenceKind.ARTIFACT_VALIDATION
                and event.authoritative
                and _artifact_path_matches_required(event.artifact_path, required, self.requirements.workspace_root)
            ]
            if not matching_validations:
                continue
            latest_validation_index, latest_validation = matching_validations[-1]
            latest_artifact_mutation_index = max(matching_mutation_indices, default=-1)
            if latest_validation_index < latest_artifact_mutation_index:
                if latest_verifier_index > latest_artifact_mutation_index:
                    continue
                # Reading the original before editing does not add a verification
                # requirement. Never count that read as evidence for the edit.
                if (not self.requirements.verifier_required
                        and latest_validation_index < matching_mutation_indices[0]
                        and all(e.tool == "read_file" and e.success for _, e in matching_validations)):
                    continue
                return CompletionDecision(
                    CompletionStatus.BLOCKED,
                    False,
                    "the latest artifact validation predates the latest artifact mutation",
                    tuple(satisfied_ids),
                )
            if not latest_validation.success:
                return CompletionDecision(
                    CompletionStatus.FAILED,
                    False,
                    "the latest artifact validation failed",
                    tuple([*satisfied_ids, latest_validation.event_id]),
                )
            current_validation_ids.append(latest_validation.event_id)

        required_gap = self._required_command_gap()
        if required_gap is not None:
            return required_gap

        if self.requirements.verifier_required and latest_verifier is None:
            if self.requirements.executable_verifier_available:
                return CompletionDecision(CompletionStatus.BLOCKED, False,
                                          'the request requires an executable verifier result',
                                          tuple(satisfied_ids))
            validation_ids: list[str] = []
            for required in self.requirements.required_artifacts:
                matching_validation = [
                    (index, event)
                    for index, event in enumerate(self.events)
                    if event.kind == EvidenceKind.ARTIFACT_VALIDATION
                    and event.authoritative
                    and event.success
                    and _artifact_path_matches_required(event.artifact_path, required, self.requirements.workspace_root)
                ]
                latest_validation = matching_validation[-1] if matching_validation else None
                if latest_validation is None or latest_validation[0] < latest_mutation_index:
                    return CompletionDecision(
                        CompletionStatus.BLOCKED,
                        False,
                        "the request requires verification but no current artifact validation exists",
                        tuple(satisfied_ids),
                    )
                validation_ids.append(latest_validation[1].event_id)
            if not validation_ids:
                return CompletionDecision(
                    CompletionStatus.BLOCKED,
                    False,
                    "the request requires verification but no executable verifier result exists",
                    tuple(satisfied_ids),
                )
            return CompletionDecision(
                CompletionStatus.SATISFIED,
                True,
                "all declared artifacts have successful mutation and validation evidence",
                tuple([*satisfied_ids, *validation_ids]),
            )
        if latest_verifier is not None:
            return CompletionDecision(
                CompletionStatus.VERIFIED,
                True,
                "the latest executable verifier passed",
                tuple([*satisfied_ids, latest_verifier.event_id]),
            )
        if self.requirements.required_artifacts:
            return CompletionDecision(
                CompletionStatus.SATISFIED,
                True,
                (
                    "all declared artifacts have successful mutation and validation evidence"
                    if len(current_validation_ids) == len(self.requirements.required_artifacts)
                    else "all declared artifacts have successful execution evidence; no executable verifier was reported"
                ),
                tuple([*satisfied_ids, *current_validation_ids]),
            )
        successful = [event.event_id for event in self.events if event.success and event.authoritative]
        return CompletionDecision(
            CompletionStatus.UNVERIFIED,
            True,
            "no declared artifact or executable verifier was available",
            tuple(successful[-3:]),
        )

    def _required_command_gap(self) -> CompletionDecision | None:
        """The first user-required command without current successful evidence.

        Evidence for a required command is an authoritative execution of that
        exact command (equal command text up to whitespace; see
        ``verification_requests.command_matches``). The latest such execution
        governs: it must have succeeded, and no successful mutation or unsettled
        effect may follow it. Denied, skipped, never-dispatched, cancelled and
        interrupted attempts are not authoritative and never count as a success;
        a timeout is an authoritative failure. An unrelated passing verifier, or
        a prefixed or reordered variant of the command, never substitutes for it.
        """
        for command in self.requirements.required_commands:
            executions = [(index, event) for index, event in enumerate(self.events)
                          if event.kind == EvidenceKind.VERIFIER_RESULT and event.authoritative
                          and command in self._required_matches.get(event.event_id, ())]
            if not executions:
                return CompletionDecision(
                    CompletionStatus.BLOCKED, False,
                    f"the requested verification command has no execution result: {command}")
            index, latest = executions[-1]
            if not latest.success:
                return CompletionDecision(
                    CompletionStatus.FAILED, False,
                    f"the requested verification command failed: {command}", (latest.event_id,))
            if any(event.kind == EvidenceKind.ARTIFACT_MUTATION and event.authoritative and event.success
                   for event in self.events[index + 1:]):
                return CompletionDecision(
                    CompletionStatus.BLOCKED, False,
                    f"the requested verification command predates the latest artifact mutation: {command}",
                    (latest.event_id,))
            floor = self._action_order.get(latest.action_id, 0)
            if self.effects and any(entry["ordinal"] > floor and self._entry_unsettled(entry, bool(entry.get("paths")))
                                    for entry in self._current_effects()):
                return CompletionDecision(
                    CompletionStatus.BLOCKED, False,
                    f"a later operation may have changed state after the requested verification command: {command}",
                    (latest.event_id,))
        return None

    def to_list(self) -> list[dict[str, Any]]:
        return [event.to_dict() for event in self.events]
