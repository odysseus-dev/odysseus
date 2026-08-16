"""Research-domain tool implementations.

Extracted from tool_implementations.py as part of slice 1 (#4082/#4071).
Holds the manage_research (library CRUD) and trigger_research (live job)
tools.
``src.tool_implementations`` re-exports these for backward compatibility.
``_internal_headers`` and ``_INTERNAL_BASE`` still live in
tool_implementations.py and are pulled back function-locally where needed.
"""
import re
from datetime import datetime, timezone
from typing import Any, Dict, Optional

from src.constants import DEEP_RESEARCH_DIR
from src.owner_identity import DEFAULT_LOCAL_OWNER, auth_disabled
from src.tools._common import _parse_tool_args


async def do_manage_research(content: str, owner: Optional[str] = None) -> Dict:
    """List, read/open, or delete saved deep-research results from the Library.
    Args (JSON): {"action": "list|read|delete", "id": "<id>", "search": "..."}.
    Research is stored as data/deep_research/<id>.json (query, summary, sources)."""
    import json as _json
    from pathlib import Path as _Path
    try:
        args = _parse_tool_args(content) if content.strip().startswith("{") else {}
    except ValueError:
        args = {}
    if not isinstance(args, dict):
        args = {}
    action = (args.get("action") or "list").lower()
    rid = (args.get("id") or args.get("session_id") or args.get("research_id") or "").strip()
    data_dir = _Path(DEEP_RESEARCH_DIR)
    storage_root = data_dir.resolve()

    # SECURITY: the research id is interpolated straight into a filesystem
    # path (data/deep_research/<rid>.json) for read AND delete. Without this
    # gate an agent-supplied id like "../settings" or "../../etc/passwd"
    # escapes the research dir — reading exfiltrates arbitrary *.json into
    # chat, deleting unlinks arbitrary *.json on disk. Allow only a bare
    # token (research session ids are hex/uuid/slug — no separators).
    if rid and not re.fullmatch(r"[A-Za-z0-9_-]+", rid):
        return {"error": "Invalid research id."}

    def _confined_path(candidate: _Path) -> Optional[_Path]:
        """Resolve a stored report only when it remains inside the research root."""
        try:
            resolved = candidate.resolve()
            resolved.relative_to(storage_root)
        except (OSError, ValueError):
            return None
        if not resolved.is_file():
            return None
        return resolved

    def _load(p):
        try:
            return _json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            return None

    def _is_visible(d: Any) -> bool:
        """Apply the same exact-owner policy as the HTTP research library.

        Ownerless access is retained only for the operator's explicit
        single-user mode.  A missing tool owner while auth is enabled must
        fail closed rather than exposing every saved report.
        """
        if not isinstance(d, dict):
            return False
        if owner:
            return d.get("owner") == owner
        # An absent caller is not a licence to read everything. Single-user mode
        # keeps its legacy ownerless records, and nothing else: the route has no
        # auth-state fallback at all, so at user="" it matches only owner="".
        # Without the stamp check this returns True for every record including
        # named owners', which is wider than the route on any instance that ran
        # multi-user and later had auth switched off.
        return auth_disabled() and d.get("owner") in (None, "", DEFAULT_LOCAL_OWNER)

    def _not_found() -> Dict:
        # Do not let callers distinguish a foreign id from a missing id.
        return {"error": f"Research '{rid}' not found."}

    if action in ("read", "open", "view", "get"):
        if not rid:
            return {"error": "Provide the research id (from action='list')."}
        p = _confined_path(data_dir / f"{rid}.json")
        if p is None:
            return _not_found()
        d = _load(p)
        if not _is_visible(d):
            return _not_found()
        summary = d.get("result") or d.get("raw_report") or d.get("summary") or d.get("report") or "(no report body)"
        srcs = d.get("sources", []) or []
        out = f"# {d.get('query', '(untitled)')}\n\n{summary}"
        if srcs:
            out += "\n\nSources:\n" + "\n".join(
                f"- {s.get('title') or s.get('url', '')}: {s.get('url', '')}" for s in srcs[:30]
            )
        return {"output": out[:16000], "exit_code": 0}

    if action == "delete":
        if not rid:
            return {"error": "Provide the research id to delete (from action='list')."}
        p = _confined_path(data_dir / f"{rid}.json")
        if p is None:
            return _not_found()
        d = _load(p)
        if not _is_visible(d):
            return _not_found()
        try:
            p.unlink()
        except Exception as e:
            return {"error": f"Failed to delete: {e}"}
        return {"output": f"Deleted research '{rid}'.", "exit_code": 0}

    # default: list — clickable [query](#research-<id>) rows, most-recent first
    search = (args.get("search") or "").lower()
    items = []
    if data_dir.exists():
        for stored_path in data_dir.glob("*.json"):
            p = _confined_path(stored_path)
            if p is None:
                continue
            d = _load(p)
            if not _is_visible(d):
                continue
            q = d.get("query", "")
            if search and search not in q.lower():
                continue
            items.append(
                (
                    d.get("completed_at", 0) or 0,
                    stored_path.stem,
                    q,
                    len(d.get("sources", []) or []),
                )
            )
    items.sort(reverse=True)
    if not items:
        return {"output": "No research found in the library." + (f" (search: {search})" if search else ""), "exit_code": 0}
    # Keep the UI anchor and the API read identifier distinct. The anchor has
    # the `research-` UI prefix, while action=read expects the underlying file
    # stem. Exposing the exact id prevents agents from guessing or retrying
    # alternate spellings after a list call.
    def _completed_label(value):
        try:
            return datetime.fromtimestamp(float(value), timezone.utc).isoformat().replace('+00:00', 'Z')
        except (TypeError, ValueError, OSError):
            return 'completion time unavailable'

    rows = "\n".join(
        f"- [{q or '(untitled)'}](#research-{sid}) — id: {sid} — completed {_completed_label(completed)} — {n} sources"
        for completed, sid, q, n in items[:50]
    )
    return {"output": f"Research library ({len(items)} item{'s' if len(items) != 1 else ''}):\n{rows}", "exit_code": 0}


async def do_trigger_research(content: str, owner: Optional[str] = None, *, chat_session_id: Optional[str] = None) -> Dict:
    """Start a live deep-research job that appears in the Deep Research
    sidebar. Hits /api/research/start (the same path the sidebar's
    'Research' button uses) so the session is discoverable + streamable
    there, rather than creating a scheduled task that never surfaces."""
    import httpx
    from src.tool_implementations import _internal_headers, _INTERNAL_BASE  # shared constants, still live in the facade
    try:
        args = _parse_tool_args(content)
    except ValueError:
        return {"error": "Invalid JSON arguments", "exit_code": 1}
    topic = args.get("topic", "") or args.get("query", "")
    if not topic:
        return {"error": "topic (or query) is required", "exit_code": 1}
    payload: Dict[str, Any] = {"query": topic}
    if chat_session_id:
        # The dispatcher supplies the origin, never model-authored arguments.
        payload.update(origin_chat_id=chat_session_id, max_rounds=2, max_time=120)
    # Optional knobs the research panel supports.
    if args.get("max_rounds") is not None:
        try: payload["max_rounds"] = int(args["max_rounds"])
        except (ValueError, TypeError): pass
    if chat_session_id and payload.get('max_rounds') not in (1, 2):
        # Explicit deeper/Auto requests also regain the panel's normal time
        # budget; do not promise more rounds while keeping the quick cap.
        payload.pop('max_time', None)
    if args.get("max_time") is not None:
        try: payload["max_time"] = int(args["max_time"])
        except (ValueError, TypeError): pass
    if args.get("category"):
        payload["category"] = args["category"]
    if args.get("search_provider"):
        payload["search_provider"] = args["search_provider"]
    try:
        async with httpx.AsyncClient(timeout=30) as client:
            resp = await client.post(f"{_INTERNAL_BASE}/api/research/start",
                                     json=payload, headers=_internal_headers(owner))
        if resp.status_code >= 400:
            return {
                "error": f"research/start returned HTTP {resp.status_code}: {resp.text[:200]}",
                "exit_code": 1,
                "untrusted_content": True,
            }
        data = resp.json()
        sid = data.get("session_id", "?")
        return {
            "output": (
                f"Deep research started: [{topic}](#research-{sid}). "
                "Click to open the Deep Research sidebar and watch progress / read the report."
            ),
            "session_id": sid,
            "anchor": f"[{topic}](#research-{sid})",
            # UI hint so the frontend can open/refresh the research panel.
            "ui_event": "research_started",
            "research_session_id": sid,
            "exit_code": 0,
        }
    except Exception as e:
        return {"error": str(e), "exit_code": 1}
