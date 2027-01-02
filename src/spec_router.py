"""Odysseus spec: small-model tool router (Ajax_jev-style) for the agent harness.

The router (a 0.8B decision model served by jeff-serve) reads the user's
message and scores offered tools in one forward pass. The harness may narrow
the existing turn contract, but cannot add authority or drop its obligations.
On an error, timeout or low-confidence answer it retains the existing contract.

Env:
  ODYSSEUS_SPEC_ROUTER_URL    jeff-serve base URL, e.g. http://localhost:8765  (unset = the router started from Cookbook, if any)
  ODYSSEUS_SPEC_ROUTER_MODEL  adapter name (default: ajax-router)
  ODYSSEUS_SPEC_ROUTER_TIMEOUT seconds (default: 3; a Mac needs 1 to 2)
  ODYSSEUS_SPEC_ROUTER_MIN_CONF minimum top-1 probability to act (default: 0.3)
  ODYSSEUS_SPEC_ROUTER_SECOND minimum 2nd-choice probability to also add it (default: 0.25)
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import time
import asyncio
import urllib.request
import urllib.error
from contextvars import ContextVar
from typing import Any, Dict, Iterable, List, Optional, Set

import httpx

from src.first_prompt_warm_up import warming_up

logger = logging.getLogger(__name__)

_HEAD = {
    "answer_directly": "No tool is needed: answer the user directly from the conversation",
    "ask_user": "A tool is needed but required information is missing: ask the user first",
}
_INSTRUCTIONS = (
    "Which tool should the agent call next to handle the user's latest message? "
    "Use the conversation for context. If no tool is needed, choose answer directly. "
    "If a tool is needed but information it requires is missing, choose ask the user."
)
_AGENT = "Odysseus, a personal tool-using assistant."
_LAST_DECISION: ContextVar[Optional[Dict[str, Any]]] = ContextVar('spec_router_decision', default=None)


def latest_decision() -> Optional[Dict[str, Any]]:
    """Return the router decision in the current request context."""
    return _LAST_DECISION.get()


def clear_decision() -> None:
    _LAST_DECISION.set(None)
_MCP_BROWSER_TOOLS = (
    "mcp__builtin_browser__browser_navigate",
    "mcp__builtin_browser__browser_snapshot",
    "mcp__builtin_browser__browser_click",
    "mcp__builtin_browser__browser_type",
    "mcp__builtin_browser__browser_press_key",
    "mcp__builtin_browser__browser_wait_for",
    "mcp__builtin_browser__browser_take_screenshot",
)


def _fn(schema: Dict[str, Any]) -> Dict[str, Any]:
    return schema.get("function") if isinstance(schema.get("function"), dict) else schema


def tool_line(schema: Dict[str, Any]) -> str:
    fn = _fn(schema)
    name = str(fn.get("name") or "")
    props = ((fn.get("parameters") or {}).get("properties") or {})
    if os.getenv("ODYSSEUS_SPEC_TOOL_FORMAT", "names").strip().lower() == "names":
        return name + "(" + ", ".join(props) + ")"  # the Ajax Router is trained on names and parameters only
    desc = " ".join(str(fn.get("description") or "").split())
    if len(desc) > 220:
        desc = desc[:217] + "..."
    return f"{name}({', '.join(props)}): {desc}"


def prior_tool_names(messages: Optional[Iterable[Dict[str, Any]]]) -> Set[str]:
    """Tools already called in this conversation (kept offered: no 'forgetting')."""
    seen: Set[str] = set()
    for m in messages or []:
        if not isinstance(m, dict) or m.get("role") != "assistant":
            continue
        for tc in m.get("tool_calls") or []:
            name = (tc.get("function") or tc).get("name") if isinstance(tc, dict) else None
            if name:
                seen.add(str(name))
    return seen


def _conversation(messages: Optional[Iterable[Dict[str, Any]]], limit: int = 4) -> List[Dict[str, str]]:
    out: List[Dict[str, str]] = []
    for m in list(messages or []):
        if isinstance(m, dict) and m.get("role") in ("user", "assistant") and isinstance(m.get("content"), str) and m["content"].strip():
            out.append({"role": m["role"], "content": m["content"][:600]})
    # the last user message is passed separately as user_message
    if out and out[-1]["role"] == "user":
        out = out[:-1]
    return out[-limit:]


AJAX_ROUTER = "ajax-router"
AJAX_THINK_ROUTER = "ajax-think-router"


def router_model() -> str:
    """Tool adapter name; the released Ajax Router unless a setting names another."""
    return os.getenv("ODYSSEUS_SPEC_ROUTER_MODEL", "").strip() or AJAX_ROUTER


def router_url() -> str:
    """Router address: the environment first, else the one Cookbook saved when it started the router."""
    url = os.getenv("ODYSSEUS_SPEC_ROUTER_URL")
    if url is None:
        from src.settings import get_setting
        url = str(get_setting("ajax_router_url", "") or "")
    return url.strip().rstrip("/")


def _shortened(text: str, head: int = 1500, tail: int = 400) -> str:
    """Keep the start and end of a long message; the router refuses requests over its token limit."""
    return text if len(text) <= head + tail else f"{text[:head]}\n...\n{text[-tail:]}"


_SLOW_ANSWERS_BEFORE_PAUSE = 2
_PAUSE_SECONDS = 600.0
_slow_answers = 0
_paused_until = 0.0
_paused_as_slow = False


def paused() -> bool:
    """True while the router is skipped because it kept failing to answer in time."""
    return time.monotonic() < _paused_until


def paused_as_slow() -> bool:
    """True while the router is skipped because it runs but is too slow, as on a computer short on memory."""
    return paused() and _paused_as_slow


def _note_answer(error: Optional[BaseException] = None) -> None:
    """Count unanswered questions in a row; a router that is too slow is left alone for a while."""
    global _slow_answers, _paused_until, _paused_as_slow
    if error is None:
        _slow_answers = 0
        return
    if warming_up.get():
        return  # Cookbook starts the router and the model together; the router is often not up yet.
    if not isinstance(error, (OSError, httpx.TransportError)) or isinstance(error, urllib.error.HTTPError):
        return
    _slow_answers += 1
    if _slow_answers >= _SLOW_ANSWERS_BEFORE_PAUSE:
        _slow_answers = 0
        _paused_until = time.monotonic() + _PAUSE_SECONDS
        _paused_as_slow = isinstance(error, (TimeoutError, httpx.TimeoutException)) or isinstance(
            getattr(error, 'reason', None), TimeoutError)
        logger.warning("Router did not answer in time; using the built-in tool selection for %d minutes",
                       _PAUSE_SECONDS // 60)


def end_pause() -> None:
    """Ask the router again: one was just started and answers."""
    global _slow_answers, _paused_until
    _slow_answers = 0
    _paused_until = 0.0


def enabled() -> bool:
    return bool(router_url()) and not paused()


def max_router_options() -> int:
    """Largest choice question the router model accepts.

    The router rejects a longer question with HTTP 422 ("handles at most 93"),
    which used to fail every routing call open once the static catalog grew.
    """
    try:
        return max(len(_HEAD) + 1, int(os.getenv("ODYSSEUS_SPEC_ROUTER_MAX_OPTIONS", "93")))
    except ValueError:
        return 93


def fit_router_schemas(schemas: Iterable[Dict[str, Any]],
                       available: Optional[Iterable[str]] = None) -> List[Dict[str, Any]]:
    """Shortlist the router menu to the tools this turn can actually run.

    Applied only when the catalog exceeds the router's option limit; a catalog
    that fits is sent unchanged. Email tools are matched by their bare name or
    their ``mcp__email__`` runtime name.
    """
    schemas = list(schemas)
    budget = max_router_options() - len(_HEAD)
    names = {str(_fn(s).get("name") or "") for s in schemas} - {"", "ask_user"}
    if len(names) <= budget or not available:
        return schemas
    allowed = {str(n) for n in available}
    kept = [s for s in schemas
            if str(_fn(s).get("name") or "") in allowed
            or "mcp__email__" + str(_fn(s).get("name") or "") in allowed]
    return kept or schemas


def _cap_router_names(names: List[str]) -> List[str]:
    """Last-resort guard: never send more options than the router accepts."""
    budget = max_router_options() - len(_HEAD)
    if len(names) <= budget:
        return names
    logger.warning("spec router menu has %d tools, over the %d-option limit; dropping %s",
                   len(names), budget, names[budget:])
    return names[:budget]


def spec_route_tools(
    user_message: str,
    schemas: Iterable[Dict[str, Any]],
    disabled_tools: Optional[Set[str]] = None,
    messages: Optional[Iterable[Dict[str, Any]]] = None,
    return_decision: bool = False,
):
    """Return tool names the router wants offered (plus tools already used).

    With return_decision=True returns (tools, decided) where decided is True when
    the router answered confidently (a tool pick, or answer_directly)."""
    added: Set[str] = set(prior_tool_names(messages))
    decided = False
    clear_decision()
    url = router_url()
    if not enabled() or not (user_message or "").strip():
        return (added, False) if return_decision else added
    t0 = time.time()
    decision: Dict[str, Any] = {"ts": time.time(), "message": user_message[:160], "sticky": sorted(added)}
    try:
        disabled = set(disabled_tools or ())
        lines: Dict[str, str] = {}
        for s in schemas:
            n = str(_fn(s).get("name") or "")
            if n and n not in disabled and n != "ask_user" and n not in lines:
                lines[n] = tool_line(s)
        names = _cap_router_names(sorted(lines))
        criteria = dict(_HEAD)
        for i, n in enumerate(names, 1):
            criteria[f"t{i}"] = lines[n]
        req = {
            "model": router_model(),
            "state": {"agent": _AGENT, "conversation": _conversation(messages), "user_message": _shortened(user_message)},
            "questions": {"tool": {"type": "choice", "instructions": _INSTRUCTIONS, "criteria": criteria}},
        }
        http = urllib.request.Request(
            url + "/v1/systemone", data=json.dumps(req).encode(), headers={"content-type": "application/json"}
        )
        timeout = float(os.getenv("ODYSSEUS_SPEC_ROUTER_TIMEOUT", "3.0"))
        deadline = time.time() + timeout
        while True:
            try:
                out = json.load(urllib.request.urlopen(http, timeout=max(0.2, deadline - time.time())))["answers"]["tool"]
                break
            except urllib.error.HTTPError as busy:
                # 529 = router busy with another request; retry within budget.
                if busy.code != 529 or time.time() + 0.15 >= deadline:
                    raise
                decision["retries"] = decision.get("retries", 0) + 1
                time.sleep(0.1)
        _note_answer()
        probs = out.get("probabilities") or {}
        choice = out.get("choice")
        if not isinstance(probs, dict) or choice not in criteria:
            raise ValueError("invalid router choice")
        for key, probability in probs.items():
            if key not in criteria or isinstance(probability, bool):
                raise ValueError("invalid router probability key")
            number = float(probability)
            if not math.isfinite(number) or not 0 <= number <= 1:
                raise ValueError("invalid router probability")
        probs = {key: float(value) for key, value in probs.items()}
        min_conf = float(os.getenv("ODYSSEUS_SPEC_ROUTER_MIN_CONF", "0.3"))
        second_min = float(os.getenv("ODYSSEUS_SPEC_ROUTER_SECOND", "0.25"))
        ranked = sorted(
            ((p, k) for k, p in probs.items() if k.startswith("t") and k[1:].isdigit()), reverse=True
        )
        picks: List[str] = []
        if choice and choice.startswith("t") and choice[1:].isdigit() and float(probs.get(choice, 0.0)) >= min_conf:
            picks.append(names[int(choice[1:]) - 1])
            for p, k in ranked[:3]:
                nm = names[int(k[1:]) - 1]
                if nm not in picks and p >= second_min:
                    picks.append(nm)
        _bmode = os.getenv("ODYSSEUS_SPEC_BROWSER_FALLBACK", "0")
        if _bmode != "0" and "private_browser" in picks:
            # This build disables page execution in private_browser (see
            # src/browser_identity.py). "mcp": use the connected Playwright MCP
            # browser (no run_code/evaluate); "web": fetch/search only.
            picks = [n for n in picks if n != "private_browser"]
            extra = list(_MCP_BROWSER_TOOLS) if _bmode == "mcp" else []
            for n in extra + ["web_search", "web_fetch"]:
                if n not in picks:
                    picks.append(n)
        added.update(picks)
        decided = bool(picks) or (choice == "answer_directly" and float(probs.get("answer_directly", 0.0)) >= min_conf)
        decision.update(choice=choice, tools=picks, ms=round((time.time() - t0) * 1000, 1),
                        top=[(names[int(k[1:]) - 1], round(p, 3)) for p, k in ranked[:3]],
                        ranked=[(names[int(k[1:]) - 1], round(p, 4)) for p, k in ranked],
                        answer_directly=round(float(probs.get("answer_directly", 0.0)), 3),
                        ask_user=round(float(probs.get("ask_user", 0.0)), 3))
    except Exception as exc:  # fail open
        _note_answer(exc)
        added = set(prior_tool_names(messages))
        decided = False
        decision.update(error=str(exc)[:200], ms=round((time.time() - t0) * 1000, 1))
        logger.warning("Spec router failed open (%s)", type(exc).__name__)
    decision["decided"] = decided
    _LAST_DECISION.set(decision)
    logger.info("Spec router decided=%s tools=%d elapsed_ms=%s", decided, len(added), decision.get("ms"))
    return (added, decided) if return_decision else added


_ORIGINAL_SPEC_ROUTE_TOOLS = spec_route_tools


async def spec_route_tools_async(
    user_message: str,
    schemas: Iterable[Dict[str, Any]],
    disabled_tools: Optional[Set[str]] = None,
    messages: Optional[Iterable[Dict[str, Any]]] = None,
    return_decision: bool = False,
):
    """Asynchronous non-blocking tool routing.

    Preserves request-local ContextVar semantics, decision propagation,
    cancellation behavior, timeout limits, and safe fallback on router failure.
    """
    if spec_route_tools is not _ORIGINAL_SPEC_ROUTE_TOOLS:
        return spec_route_tools(
            user_message,
            schemas,
            disabled_tools=disabled_tools,
            messages=messages,
            return_decision=return_decision,
        )

    added: Set[str] = set(prior_tool_names(messages))
    decided = False
    clear_decision()
    url = router_url()
    if not enabled() or not (user_message or "").strip():
        return (added, False) if return_decision else added
    t0 = time.time()
    decision: Dict[str, Any] = {"ts": time.time(), "message": user_message[:160], "sticky": sorted(added)}
    try:
        disabled = set(disabled_tools or ())
        lines: Dict[str, str] = {}
        for s in schemas:
            n = str(_fn(s).get("name") or "")
            if n and n not in disabled and n != "ask_user" and n not in lines:
                lines[n] = tool_line(s)
        names = _cap_router_names(sorted(lines))
        criteria = dict(_HEAD)
        for i, n in enumerate(names, 1):
            criteria[f"t{i}"] = lines[n]
        req = {
            "model": router_model(),
            "state": {"agent": _AGENT, "conversation": _conversation(messages), "user_message": _shortened(user_message)},
            "questions": {"tool": {"type": "choice", "instructions": _INSTRUCTIONS, "criteria": criteria}},
        }
        timeout = float(os.getenv("ODYSSEUS_SPEC_ROUTER_TIMEOUT", "3.0"))
        deadline = time.time() + timeout
        async with httpx.AsyncClient(timeout=timeout) as client:
            while True:
                remaining = max(0.2, deadline - time.time())
                try:
                    resp = await client.post(
                        url + "/v1/systemone",
                        json=req,
                        headers={"content-type": "application/json"},
                        timeout=remaining,
                    )
                    if resp.status_code == 529:
                        if time.time() + 0.15 >= deadline:
                            resp.raise_for_status()
                        decision["retries"] = decision.get("retries", 0) + 1
                        await asyncio.sleep(0.1)
                        continue
                    resp.raise_for_status()
                    out = resp.json()["answers"]["tool"]
                    break
                except httpx.HTTPStatusError as busy:
                    if busy.response.status_code != 529 or time.time() + 0.15 >= deadline:
                        raise
                    decision["retries"] = decision.get("retries", 0) + 1
                    await asyncio.sleep(0.1)
        _note_answer()
        probs = out.get("probabilities") or {}
        choice = out.get("choice")
        if not isinstance(probs, dict) or choice not in criteria:
            raise ValueError("invalid router choice")
        for key, probability in probs.items():
            if key not in criteria or isinstance(probability, bool):
                raise ValueError("invalid router probability key")
            number = float(probability)
            if not math.isfinite(number) or not 0 <= number <= 1:
                raise ValueError("invalid router probability")
        probs = {key: float(value) for key, value in probs.items()}
        min_conf = float(os.getenv("ODYSSEUS_SPEC_ROUTER_MIN_CONF", "0.3"))
        second_min = float(os.getenv("ODYSSEUS_SPEC_ROUTER_SECOND", "0.25"))
        ranked = sorted(
            ((p, k) for k, p in probs.items() if k.startswith("t") and k[1:].isdigit()), reverse=True
        )
        picks: List[str] = []
        if choice and choice.startswith("t") and choice[1:].isdigit() and float(probs.get(choice, 0.0)) >= min_conf:
            picks.append(names[int(choice[1:]) - 1])
            for p, k in ranked[:3]:
                nm = names[int(k[1:]) - 1]
                if nm not in picks and p >= second_min:
                    picks.append(nm)
        _bmode = os.getenv("ODYSSEUS_SPEC_BROWSER_FALLBACK", "0")
        if _bmode != "0" and "private_browser" in picks:
            picks = [n for n in picks if n != "private_browser"]
            extra = list(_MCP_BROWSER_TOOLS) if _bmode == "mcp" else []
            for n in extra + ["web_search", "web_fetch"]:
                if n not in picks:
                    picks.append(n)
        added.update(picks)
        decided = bool(picks) or (choice == "answer_directly" and float(probs.get("answer_directly", 0.0)) >= min_conf)
        decision.update(choice=choice, tools=picks, ms=round((time.time() - t0) * 1000, 1),
                        top=[(names[int(k[1:]) - 1], round(p, 3)) for p, k in ranked[:3]],
                        ranked=[(names[int(k[1:]) - 1], round(p, 4)) for p, k in ranked],
                        answer_directly=round(float(probs.get("answer_directly", 0.0)), 3),
                        ask_user=round(float(probs.get("ask_user", 0.0)), 3))
    except Exception as exc:  # fail open
        _note_answer(exc)
        added = set(prior_tool_names(messages))
        decided = False
        decision.update(error=str(exc)[:200], ms=round((time.time() - t0) * 1000, 1))
        logger.warning("Spec router failed open (%s)", type(exc).__name__)
    decision["decided"] = decided
    _LAST_DECISION.set(decision)
    logger.info("Spec router decided=%s tools=%d elapsed_ms=%s", decided, len(added), decision.get("ms"))
    return (added, decided) if return_decision else added


# --- Router-decided thinking (progressive thinking trigger) -------------------------------------------------
# The router classifies the user's request as THINK (needs reasoning: math/logic, tricky planning, subtle explanation or
# weighing options, first-instinct-likely-wrong questions) or DIRECT (plain doing, lookup, chit-chat).
# Zero-shot on 143 DeepSeek-labelled app requests (2026-10-13): odysseus-agentic-v1f acc 0.916, think recall 0.985,
# think precision 0.859, ~33 ms. ODYSSEUS_SPEC_THINK_ROUTER=1/0 forces it on/off. Never raises; returns None on any error.
_THINK_DEF = ("This request needs genuine reasoning or figuring something out before answering: math and logic puzzles; "
              "planning a tricky multi-step approach; explaining something subtle or weighing options; or questions where "
              "a quick first instinct is likely wrong.")
_DIRECT_DEF = ("This request is plain doing, lookup, or chit-chat that can be answered directly without reasoning: simple "
               "tool actions (set a reminder, search email, open a page, rename a file), simple facts, or small talk.")
_THINK_INSTRUCTIONS = ("Classify whether this single user request needs the assistant to THINK (deep reasoning / figuring "
                       "something out) before answering, or can be answered DIRECTLY (plain doing, lookup, or chit-chat). "
                       "Answer with exactly one of the two options.")


# 5-way request kind, exactly as trained into adapter thinkclass5 (2026-10-13; held-out 143: think/direct 96.5%,
# think precision 98.8%, recall 95.2%). Enabled with ODYSSEUS_SPEC_THINK_QUESTION=kind5 + ODYSSEUS_SPEC_THINK_MODEL=thinkclass5.
_KIND5_QUESTION = {"type": "choice", "instructions": "Read the user's request and classify it into exactly one of five kinds: math_logic, tricky_planning, explain_or_weigh, trap_question, or direct. Pick the option whose description fits best.", "criteria": {"math_logic": "Mathematical or logical computation/reasoning: arithmetic, word problems, logic puzzles, counting, proofs.", "tricky_planning": "Planning a multi-step approach with real constraints: schedules, itineraries, sequencing, resource or budget allocation, multi-part procedures.", "explain_or_weigh": "Explaining something subtle or weighing options/tradeoffs: comparisons, 'should I', pros and cons, recommendations with reasoning, nuanced why-explanations.", "trap_question": "A question where the obvious or first-instinct answer is likely wrong: riddles, trick questions, common misconceptions, counterintuitive facts.", "direct": "Plain doing, lookup, or chit-chat: simple tool actions, simple facts, small talk — no deep reasoning needed."}}


def _uses_released_router() -> bool:
    return router_model() == AJAX_ROUTER


def think_router_model() -> str:
    """Thinking adapter: the setting, the released one next to ajax-router, else the tool router itself."""
    return os.getenv("ODYSSEUS_SPEC_THINK_MODEL", "").strip() or (
        AJAX_THINK_ROUTER if _uses_released_router() else router_model())


def _think_question() -> str:
    default = "kind5" if think_router_model() == AJAX_THINK_ROUTER else "binary"
    return os.getenv("ODYSSEUS_SPEC_THINK_QUESTION", "").strip().lower() or default


def think_router_enabled() -> bool:
    """The setting wins. Unset, it is on for the released Ajax Router, which ships with the thinking adapter."""
    value = os.getenv("ODYSSEUS_SPEC_THINK_ROUTER", "").strip().lower()
    if value:
        return value not in ("0", "false", "off")
    return enabled() and _uses_released_router()


def route_thinking(user_message: str) -> Optional[Dict[str, Any]]:
    """Return {'think': bool, 'p_think': float, 'ms': float} or None (disabled / error / empty message)."""
    if not think_router_enabled():
        return None
    url = router_url()
    text = (user_message or "").strip()
    if not enabled() or not text:
        return None
    kind5 = _think_question() == "kind5"
    question = _KIND5_QUESTION if kind5 else {"type": "choice", "instructions": _THINK_INSTRUCTIONS,
                                              "criteria": {"think": _THINK_DEF, "direct": _DIRECT_DEF}}
    req = {
        "model": think_router_model(),
        "state": {"agent": _AGENT, "conversation": [], "user_message": text[:4000]},
        "questions": {"thinking": question},
    }
    t0 = time.time()
    try:
        timeout = float(os.getenv("ODYSSEUS_SPEC_ROUTER_TIMEOUT", "3.0"))
        http = urllib.request.Request(url + "/v1/systemone", data=json.dumps(req).encode(),
                                      headers={"content-type": "application/json"})
        ans = json.load(urllib.request.urlopen(http, timeout=timeout))["answers"]["thinking"]
        probs = ans.get("probabilities") or {}
        # kind5: think = any of the four reasoning kinds (trained adapter thinkclass5); binary: P(think).
        p = float(1.0 - probs.get("direct", 1.0)) if kind5 else float(probs.get("think", 0.0))
        min_p = float(os.getenv("ODYSSEUS_SPEC_THINK_MIN_P", "0.5"))
        out = {"think": p >= min_p, "p_think": round(p, 4), "ms": round((time.time() - t0) * 1000, 1)}
        if kind5:
            out["kind"] = ans.get("choice")
        _note_answer()
        logger.info("spec think router: %s", out)
        return out
    except Exception as exc:  # fail open: the existing progressive-thinking rules still apply
        _note_answer(exc)
        logger.warning("spec think router failed (%s); falling back to rule-based thinking", exc)
        return None


_ORIGINAL_ROUTE_THINKING = route_thinking


async def route_thinking_async(user_message: str) -> Optional[Dict[str, Any]]:
    """Asynchronous non-blocking route_thinking."""
    if route_thinking is not _ORIGINAL_ROUTE_THINKING:
        return route_thinking(user_message)
    if not think_router_enabled():
        return None
    url = router_url()
    text = (user_message or "").strip()
    if not enabled() or not text:
        return None
    kind5 = _think_question() == "kind5"
    question = _KIND5_QUESTION if kind5 else {"type": "choice", "instructions": _THINK_INSTRUCTIONS,
                                              "criteria": {"think": _THINK_DEF, "direct": _DIRECT_DEF}}
    req = {
        "model": think_router_model(),
        "state": {"agent": _AGENT, "conversation": [], "user_message": text[:4000]},
        "questions": {"thinking": question},
    }
    t0 = time.time()
    try:
        timeout = float(os.getenv("ODYSSEUS_SPEC_ROUTER_TIMEOUT", "3.0"))
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.post(
                url + "/v1/systemone",
                json=req,
                headers={"content-type": "application/json"},
                timeout=timeout,
            )
            resp.raise_for_status()
            ans = resp.json()["answers"]["thinking"]
        probs = ans.get("probabilities") or {}
        p = float(1.0 - probs.get("direct", 1.0)) if kind5 else float(probs.get("think", 0.0))
        min_p = float(os.getenv("ODYSSEUS_SPEC_THINK_MIN_P", "0.5"))
        out = {"think": p >= min_p, "p_think": round(p, 4), "ms": round((time.time() - t0) * 1000, 1)}
        if kind5:
            out["kind"] = ans.get("choice")
        _note_answer()
        logger.info("spec think router: %s", out)
        return out
    except Exception as exc:
        _note_answer(exc)
        logger.warning("spec think router failed (%s); falling back to rule-based thinking", exc)
        return None


# ---- Web search is off: can the model answer this by itself? ------------------------------------------------
_MEMORY_QUESTION = {
    "type": "choice",
    "instructions": "Can a well-read person answer this correctly without looking anything up today?",
    "criteria": {
        "person": "No, it is about who holds an office, a job or a title now, or how old someone is.",
        "news": ("No, the answer keeps changing: news, scores, weather, prices, schedules, opening hours, rankings, "
                 "latest versions, or what a web page says."),
        "known": ("Yes: history, geography, where a place is, science, the meaning of a word, how something works, "
                  "a calculation, a translation, advice or writing."),
    },
}
# "Who is the pope?", "How old is she?": the router is often sure, but the model names whoever it once learned about.
_PERSON_NOW = re.compile(r"\bhow old (?:is|are)\b|\bwho(?:['\u2019]s|\s+(?:is|are|runs|owns|leads))\b", re.I)


async def can_answer_from_memory_async(
    user_message: str,
    messages: Optional[Iterable[Dict[str, Any]]] = None,
) -> bool:
    """Ask the router whether the model can answer this without looking anything up. False when it cannot say."""
    url = router_url()
    if not enabled() or not (user_message or "").strip() or _PERSON_NOW.search(user_message):
        return False
    # Only what was really said. The skill list and other context the app adds would change the answer.
    chat = [m for m in messages or [] if isinstance(m, dict) and (m.get("metadata") or {}).get("trusted") is not False]
    req = {
        "model": router_model(),
        "state": {"agent": _AGENT, "conversation": _conversation(chat), "user_message": _shortened(user_message)},
        "questions": {"memory": _MEMORY_QUESTION},
    }
    try:
        timeout = float(os.getenv("ODYSSEUS_SPEC_ROUTER_TIMEOUT", "3.0"))
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.post(url + "/v1/systemone", json=req, timeout=timeout)
            resp.raise_for_status()
            p = float(resp.json()["answers"]["memory"]["probabilities"]["known"])
        _note_answer()
        logger.info("Spec router p_known=%.3f", p)
        return p >= 0.55
    except Exception as exc:
        _note_answer(exc)
        logger.warning("Spec router could not say whether this can be answered from memory (%s)", type(exc).__name__)
        return False


# ---- Ajax Spec driver: the router picks every step --------------------------------------------------------
