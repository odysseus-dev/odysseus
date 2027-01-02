# src/chat_processor.py
import logging
import math
import re
import time
from collections import Counter
from typing import List, Dict, Any, Optional, Tuple
from services.memory.facts import alike, asks_about_themselves, content_words
from src.chat_helpers import extract_urls
from src.hidden_text import NOTE as HIDDEN_TEXT_NOTE
from src.youtube_handler import is_youtube_url
from src.search import comprehensive_web_search, fetch_webpage_content
from src.prompt_security import UNTRUSTED_CONTEXT_POLICY, untrusted_context_message
from src.text_helpers import strip_think

logger = logging.getLogger(__name__)

_SEARCH_QUERY_HISTORY_TURNS = 4
_SEARCH_QUERY_HISTORY_TURN_CHARS = 500


def _search_query_messages(message: str, history: List[Any]) -> List[Dict[str, str]]:
    """Build the query extraction prompt, with recent turns to resolve references.

    A follow-up such as "Does he work with Jane?" has no searchable subject on
    its own. The current turn is already the last history entry when the session
    persists it, so a trailing user entry is dropped rather than repeated.
    """
    turns = [m for m in history if getattr(m, "role", "") in {"user", "assistant"}]
    if turns and turns[-1].role == "user":
        turns.pop()

    lines = []
    for turn in turns[-_SEARCH_QUERY_HISTORY_TURNS:]:
        content = turn.content
        if isinstance(content, list):
            content = " ".join(
                str(part.get("text") or "") for part in content if isinstance(part, dict)
            )
        text = " ".join(strip_think(str(content or ""), prose=False, prompt_echo=False).split())
        if text:
            lines.append(f"{turn.role}: {text[:_SEARCH_QUERY_HISTORY_TURN_CHARS]}")

    if not lines:
        return [
            {
                "role": "system",
                "content": "Extract a concise search query from the user's message. Reply ONLY with the query.",
            },
            {"role": "user", "content": message},
        ]
    conversation = "\n".join(lines)
    return [
        {
            "role": "system",
            "content": (
                "Extract a concise search query from the user's latest message. "
                "Use the earlier conversation only to resolve references such as pronouns, "
                "and leave out earlier topics the latest message does not refer to. "
                "Reply ONLY with the query."
            ),
        },
        {
            "role": "user",
            "content": f"Earlier conversation:\n{conversation}\n\nLatest message:\n{message}",
        },
    ]


def _provenance_tag(value) -> Optional[str]:
    """Normalize a project/org metadata value for the sources bibliography.

    Vector-store metadata is scalar but not necessarily str: a tag ingested as
    a number or a flag would reach the renderers as-is, and ``esc()`` calls
    ``.replace`` on it, which throws and hides the whole sources box. Strings
    and numbers become stripped text; booleans, None and blanks are dropped,
    since ``True`` is not a provenance label.
    """
    if value is None or isinstance(value, bool):
        return None
    text = str(value).strip()
    return text or None


def _clean_search_query(query: str, max_len: int = 200) -> str:
    """Strip fenced code blocks from a search query while preserving inline
    code text.

    This is a focused, defensive cleanup for the *final* web-search query
    selected in ``build_context_preface`` (issue #4547): regardless of whether
    the query came from the LLM-generated path (#4557) or the first-line
    fallback, residual fenced / inline markdown should not leak into the search
    call. Rather than using regex (which is brittle and strips inline code
    text like ``git reset`` from the query), we render the query to HTML via
    ``markdown`` and parse it with ``BeautifulSoup`` so that:

    * ``<pre>`` blocks (fenced / indented code) are removed entirely.
    * ``<code>`` elements (inline code) are preserved as plain text.

    Both libraries are already project dependencies. The result is whitespace
    collapsed and truncated to ``max_len``; an all-code input collapses to an
    empty string, which the caller treats as "no query".
    """
    import markdown as _md
    from bs4 import BeautifulSoup as _BS

    html = _md.markdown(query, extensions=["fenced_code"])
    soup = _BS(html, "html.parser")

    # Remove fenced / indented code blocks.
    for pre in soup.find_all("pre"):
        pre.decompose()

    # Preserve inline code by unwrapping <code> to text.
    for code in soup.find_all("code"):
        code.replace_with(code.get_text())

    text = soup.get_text(" ", strip=True)
    text = re.sub(r"\s+", " ", text)
    return text[:max_len]


# ── Stopwords & tokenizer ──

_STOPWORDS = frozenset(
    "a an the is am are was were be been being have has had do does did "
    "will would shall should can could may might must need ought dare "
    "i me my mine we us our ours you your yours he him his she her hers "
    "it its they them their theirs this that these those "
    "and but or nor not no so if then else than too also very "
    "in on at to for of by with from up out about into over after "
    "what when where which who whom how why all each every some any "
    "just very really actually like well also still already even "
    "oh ok okay yes yeah hey hi hello thanks thank please sorry "
    "much more most own other another such only same here there "
    "because while during before until since through between both "
    "few many several some none nothing something anything everything "
    "get got make made go going went been come came take took "
    "know think want let say tell give see look find way thing "
    "don doesn didn won wouldn couldn shouldn wasn weren isn aren haven hasn "
    "don't doesn't didn't won't wouldn't couldn't shouldn't "
    "it's i'm i've i'll i'd you're you've you'll he's she's we're we've they're they've "
    "that's there's here's what's who's how's let's can't".split()
)


def _content_tokens(text: str) -> set:
    """Meaningful words of a message or a memory, in any language."""
    return {word for word in content_words(text) if word not in _STOPWORDS}


class ChatProcessor:
    def __init__(self, memory_manager, personal_docs_manager, memory_vector=None, skills_manager=None):
        self.memory_manager = memory_manager
        self.personal_docs_manager = personal_docs_manager
        self.memory_vector = memory_vector
        self.skills_manager = skills_manager

    # Minimum similarity score for RAG results to be injected
    RAG_SIMILARITY_THRESHOLD = 0.35
    MEMORY_CONTEXT_LIMIT = 5
    # For a question about the user, whose words often differ from the memory:
    # "What car do I drive?" and "User has a red Honda".
    ABOUT_USER_LIMIT = 40
    PINNED_MEMORY_LIMIT = MEMORY_CONTEXT_LIMIT
    CORE_MEMORY_AUTO_INJECT_LIMIT = 5
    # The item cap above is only a secondary bound. Memory is budgeted by
    # tokens because a few long manual/agent/import entries can otherwise
    # dominate the prompt while five short facts fit comfortably.
    MEMORY_CONTEXT_TOKEN_BUDGET = 1000
    MEMORY_ITEM_MAX_CHARS = 300

    @staticmethod
    def _estimate_memory_tokens(text: str) -> int:
        """Cheap token estimate; intentionally provider-agnostic."""
        return max(1, (len(text) + 3) // 4)

    def _truncate_memory_text(self, text: str) -> str:
        text = re.sub(r"\s+", " ", str(text or "")).strip()
        if len(text) <= self.MEMORY_ITEM_MAX_CHARS:
            return text
        cut = text[:self.MEMORY_ITEM_MAX_CHARS]
        if " " in cut:
            cut = cut.rsplit(" ", 1)[0]
        return cut.rstrip(" ,;:.") + "…"

    def _fit_memory_items(self, items, budget: int, used: int = 0, seen=None):
        """Truncate, de-duplicate, and fit memory items within a token budget."""
        seen = set() if seen is None else seen
        fitted = []
        total = used
        for item in items:
            text = self._truncate_memory_text(item.get("text", ""))
            if not text:
                continue
            key = text.casefold()
            if key in seen:
                continue
            tokens = self._estimate_memory_tokens(text)
            if total + tokens > budget:
                break
            seen.add(key)
            fitted.append((item, text, tokens))
            total += tokens
        return fitted, total, seen

    def _is_core_memory(self, memory: Dict[str, Any]) -> bool:
        """Return whether a pinned memory is safe to keep globally available."""
        category = (memory.get("category") or "").lower()
        if category in {"identity", "contact"}:
            return True
        text = (memory.get("text") or "").lower()
        return any(marker in text for marker in (
            "my name is",
            "name is",
            "call me",
            "i am ",
            "i'm ",
            "email",
            "phone",
            "address",
        ))

    def _select_pinned_memories(self, message: str, pinned: list) -> list:
        """Keep pinned memories high-priority without injecting all of them.

        Pinned used to mean "always send every pinned memory to the model".
        That bloats every request and leaks unrelated personal context into
        tasks that do not need it. Now only a small set of core identity/contact
        memories is always available; other pinned memories must match the
        current request, but are retrieved before ordinary memories.
        """
        if not pinned:
            return []

        core = [
            m for m in pinned
            if self._is_core_memory(m)
        ][:self.CORE_MEMORY_AUTO_INJECT_LIMIT]

        core_ids = {m.get("id") for m in core if m.get("id")}
        contextual_candidates = [
            m for m in pinned
            if not (m.get("id") and m.get("id") in core_ids)
        ]
        remaining_slots = max(self.PINNED_MEMORY_LIMIT - len(core), 0)
        contextual = self._hybrid_retrieve(
            message,
            contextual_candidates,
            k=remaining_slots,
        ) if remaining_slots else []

        selected = []
        seen = set()
        for memory in [*core, *contextual]:
            key = memory.get("id") or memory.get("text")
            if key in seen:
                continue
            seen.add(key)
            selected.append(memory)
        return selected[:self.PINNED_MEMORY_LIMIT]

    @staticmethod
    def _is_memory_management_request(message: str) -> bool:
        """Do not preload memory for an explicit memory-management command."""
        text = re.sub(r"\s+", " ", str(message or "").strip().lower())
        if not text or not re.search(r"\bmemories?\b|\bremember\b", text):
            return False
        return bool(re.search(
            r"\b(list|show|find|search|look up|lookup|what do you remember|"
            r"delete|remove|edit|update|add|save|store|forget|clear)\b",
            text,
        ))

    def _hybrid_retrieve(self, message: str, mem_entries: list, k: int = 5) -> list:
        """Retrieve memories relevant to the message.

        Uses BM25-style keyword scoring + optional vector similarity.
        Recency is a tiebreaker only, never the primary signal.
        """
        if not mem_entries or not message.strip():
            return []

        now = time.time()
        msg_lower = message.lower()
        query_tokens = _content_tokens(message)

        # If the query has no meaningful tokens, skip keyword retrieval entirely
        if not query_tokens:
            # Fall back to vector-only if available
            if not (self.memory_vector and self.memory_vector.healthy):
                return []

        # ── Build IDF from the memory corpus ──
        N = len(mem_entries)
        mem_words = {mem["id"]: _content_tokens(mem["text"]) for mem in mem_entries}
        # The words of the message that each known word stands for: "cats" for "cat".
        meant = {word: {qt for qt in query_tokens if alike(word, qt)} for word in set().union(*mem_words.values())}
        matches = {mem_id: set().union(*(meant[word] for word in found)) for mem_id, found in mem_words.items()}
        doc_freq = Counter(qt for found in matches.values() for qt in found)
        avg_len = max(sum(map(len, mem_words.values())) / N, 1)

        def _bm25_score(mem_id):
            """BM25-inspired score between query and a memory."""
            score = 0.0
            mem_len = len(mem_words[mem_id])
            k1, b = 1.5, 0.75
            for qt in matches[mem_id]:
                df = doc_freq[qt]
                idf = math.log((N - df + 0.5) / (df + 0.5) + 1)
                tf = 1  # binary presence (memory entries are short)
                tf_norm = (tf * (k1 + 1)) / (tf + k1 * (1 - b + b * mem_len / avg_len))
                score += idf * tf_norm
            return score

        # ── Score all candidates ──
        has_vector = self.memory_vector and self.memory_vector.healthy
        vector_scores = {}

        if has_vector:
            results = self.memory_vector.search(message, k=min(k * 3, 20))
            mem_by_id = {m["id"]: m for m in mem_entries}
            for r in results:
                if r["memory_id"] in mem_by_id:
                    vector_scores[r["memory_id"]] = max(r["score"], 0.0)

        scored = []
        for mem in mem_entries:
            mid = mem["id"]
            vs = vector_scores.get(mid, 0.0)
            kw = _bm25_score(mid)

            # Normalize BM25 to roughly 0-1 range (cap at a reasonable max)
            kw_norm = min(kw / 6.0, 1.0) if kw > 0 else 0.0

            # Category-aware boost for identity/contact queries
            category = mem.get("category", "fact")
            mem_lower = mem["text"].lower()
            cat_boost = 1.0
            if any(w in msg_lower for w in ["name", "who am i", "my name"]):
                if category == "identity" or any(w in mem_lower for w in ["name is", "i am", "called"]):
                    cat_boost = 1.4
            elif any(w in msg_lower for w in ["phone", "email", "address", "contact"]):
                if category == "contact" or "@" in mem_lower:
                    cat_boost = 1.3
            elif any(w in msg_lower for w in ["like", "prefer", "favorite"]):
                if category == "preference":
                    cat_boost = 1.2

            kw_norm = min(kw_norm * cat_boost, 1.0)

            # Recency — tiebreaker only (max 5% contribution)
            ts = mem.get("timestamp", 0)
            days_old = max((now - ts) / 86400, 0)
            recency = 1.0 / (1.0 + days_old * 0.05)

            # Gate: need real relevance, not just recency
            if has_vector:
                if vs < 0.20 and kw_norm < 0.08:
                    continue
                final = (0.55 * vs) + (0.40 * kw_norm) + (0.05 * recency)
            else:
                if kw_norm < 0.08:
                    continue
                final = (0.95 * kw_norm) + (0.05 * recency)

            if final > 0.12:
                scored.append((final, mem))

        scored.sort(key=lambda x: x[0], reverse=True)
        return [mem for _, mem in scored[:k]]

    def build_context_preface(
        self,
        message: str,
        session: Any,
        use_web: bool = False,
        use_rag: bool = True,
        use_memory: bool = True,
        time_filter: Optional[str] = None,
        preset_system_prompt: Optional[str] = None,
        owner: Optional[str] = None,
        character_name: Optional[str] = None,
        persona_memory: Optional[str] = None,
        agent_mode: bool = False,
        incognito: bool = False,
        use_skills: bool = True,
    ) -> Tuple[List[Dict[str, str]], List[Dict[str, Any]], List[Dict[str, str]]]:
        """Build the context preface for LLM calls.

        Returns:
            Tuple of (preface messages, rag_sources list)

        Note on KV-cache friendliness: the ``system``-role messages assembled
        here are later concatenated into a single system message and sent as
        the very first thing in the payload (see ``llm_core``'s "consolidate
        system messages" step). Local OpenAI-compatible backends (llama.cpp /
        LM Studio) key their KV cache off the byte-identical token prefix, so
        *anything* that changes turn-to-turn — timestamps, retrieved snippets,
        per-turn counts — must NOT be folded into a system message here. Such
        content belongs in a separate ``user``/context message appended near
        the end of the array (see ``current_datetime_context_message`` and
        ``untrusted_context_message`` callers in ``build_chat_context``),
        which keeps the static system prefix byte-identical across turns of
        the same session and lets the backend reuse its cached prefix.
        """
        preface = []
        rag_sources = []

        # Add preset system prompt if specified
        if preset_system_prompt:
            preface.append({
                "role": "system",
                "content": preset_system_prompt
            })
        preface.append({
            "role": "system",
            "content": UNTRUSTED_CONTEXT_POLICY,
        })

        if character_name and persona_memory:
            preface.append(untrusted_context_message(
                "persona memory: continuity notes",
                (
                    f"Continuity notes for the active persona, {character_name}. "
                    "Use these only to maintain established context for this persona; "
                    "do not mention them unless relevant.\n"
                    f"{persona_memory}"
                ),
            ))

        # Memory: core pinned facts + relevant pinned/extended recall.
        self._last_used_memories = []  # track what was injected
        if use_memory and not self._is_memory_management_request(message):
            mem_entries = self.memory_manager.load(owner=owner)

            pinned = [m for m in mem_entries if m.get("pinned")]
            extended = [m for m in mem_entries if not m.get("pinned")]

            _used_records: list = []
            _seen_memory_text = set()
            selected_pinned = self._select_pinned_memories(message, pinned)
            _fitted_pinned, _memory_tokens, _seen_memory_text = self._fit_memory_items(
                selected_pinned,
                self.MEMORY_CONTEXT_TOKEN_BUDGET,
                used=0,
                seen=_seen_memory_text,
            )
            if _fitted_pinned:
                pinned_text = "\n- ".join([text for _, text, _ in _fitted_pinned])
                preface.append(untrusted_context_message(
                    "saved memory: pinned context",
                    (
                        "Pinned memory context. Some pinned memories are only "
                        f"included when relevant:\n- {pinned_text}"
                    ),
                ))
                for m, text, tokens in _fitted_pinned:
                    self._last_used_memories.append({
                        "text": text,
                        "category": m.get("category", "fact"),
                        "type": "pinned",
                        "tokens": tokens,
                    })
                    if m.get("id"):
                        _used_records.append(m)

            # Pins and recall share one request budget. Agent mode can look up more itself.
            expand = not agent_mode and asks_about_themselves(message)
            limit = self.ABOUT_USER_LIMIT if expand else self.MEMORY_CONTEXT_LIMIT
            remaining = max(limit - len(selected_pinned), 0)
            if extended and remaining:
                relevant = self._hybrid_retrieve(message, extended, k=min(remaining, self.MEMORY_CONTEXT_LIMIT))
                if expand:
                    newest = sorted(extended, key=lambda m: m.get("timestamp") or 0, reverse=True)
                    relevant += [m for m in newest if m not in relevant][:remaining - len(relevant)]
                if relevant:
                    relevant.sort(key=lambda m: m.get("timestamp") or 0)
                    ext_text = "\n".join([f"- {m['text']}" for m in relevant])
                    preface.append(untrusted_context_message(
                        "saved memory: retrieved context",
                        (
                            "Memory context, oldest first. If two entries disagree, the later one is true. "
                            f"Do not reference unless the user asks about these topics.\n{ext_text}"
                        ),
                    ))
                    for m in relevant:
                        self._last_used_memories.append({"text": m["text"], "category": m.get("category", "fact"), "type": "recalled"})
                        if m.get("id"):
                            _used_records.append(m)

            # Bump usage counters for the memories that were actually injected.
            if _used_records and hasattr(self.memory_manager, "increment_uses"):
                try:
                    self.memory_manager.increment_uses([row["id"] for row in _used_records], records=_used_records)
                except Exception as _e:
                    logger.warning("Failed to increment memory uses: %s", _e)

            # (skills index injection moved out — see below; only fires in
            # agent mode so chat mode and incognito stay clean.)

        # RAG: search if enabled and rag_manager available, inject only above threshold
        if use_rag:
            try:
                rag_manager = getattr(self.personal_docs_manager, 'rag_manager', None)
                if rag_manager:
                    results = rag_manager.search(message, k=5, owner=owner)
                    # Filter by similarity threshold
                    relevant = [r for r in results if r.get("similarity", 0) >= self.RAG_SIMILARITY_THRESHOLD]
                    if relevant:
                        logger.info(f"RAG: {len(relevant)}/{len(results)} results above threshold {self.RAG_SIMILARITY_THRESHOLD}")
                        rag_sources = []
                        for r in relevant:
                            meta = r.get("metadata") or {}
                            src = {
                                "filename": meta.get("filename", meta.get("source", "unknown")),
                                "snippet": r["document"][:200],
                                "similarity": round(r.get("similarity", 0), 3),
                            }
                            # Provenance tags, surfaced as chips in the UI and
                            # woven into the injected context below so the model
                            # can attribute snippets. Only present for KBs that
                            # tag documents; absent keys render exactly as before.
                            # Normalized to text here so neither renderer ever
                            # sees a number or a flag (issue #5666 review).
                            for key in ("project", "org"):
                                tag = _provenance_tag(meta.get(key))
                                if tag:
                                    src[key] = tag
                            rag_sources.append(src)
                        rag_parts = []
                        for s, r in zip(rag_sources, relevant):
                            prov = ", ".join(
                                f"{k}: {s[k]}" for k in ("project", "org") if s.get(k)
                            )
                            header = f"{s['filename']} ({prov})" if prov else s["filename"]
                            rag_parts.append(f"[{header}]\n{r['document']}")
                        rag_content = "Relevant documents:\n\n" + "\n\n---\n\n".join(rag_parts)
                        if len(rag_content) > 10000:
                            rag_content = rag_content[:10000] + "\n[Truncated]"
                        preface.append(untrusted_context_message(
                            "retrieved documents",
                            rag_content,
                        ))
            except Exception as e:
                logger.warning(f"RAG retrieval failed: {e}")

        # Add web search if enabled
        web_sources = []
        if use_web:
            try:
                from src.llm_core import llm_call

                t_url, t_model, t_headers = session.endpoint_url, session.model, session.headers

                # Default fallback is the first non-empty line of the original user message
                fallback_query = next((line.strip() for line in message.split("\n") if line.strip()), "")
                search_query = fallback_query

                try:
                    generated_query = llm_call(
                        t_url,
                        t_model,
                        _search_query_messages(
                            message,
                            [] if incognito else getattr(session, "history", None) or [],
                        ),
                        headers=t_headers,
                        temperature=0.1,
                        max_tokens=50,
                        timeout=15,
                        thinking_mode="off",
                    )
                    # Models without a reasoning parser put thinking in the content.
                    generated_query = strip_think(generated_query, prose=False, prompt_echo=False).strip()

                    if generated_query:
                        # LLM successfully generated a non-empty query -> use the generated query
                        search_query = generated_query
                    else:
                        # LLM returned an empty or whitespace-only query -> fall back to original query
                        logger.warning("LLM generated an empty search query, using fallback.")
                except Exception as e:
                    # LLM failed (exception/error) -> fall back to original user query
                    logger.warning(f"Failed to generate search query via LLM, using fallback: {e}")

                search_query = " ".join(search_query.split())
                if len(search_query) > 150:
                    search_query = search_query[:150].strip()

                # Defensive cleanup of the final selected query (interim fix
                # for #4547): strip any residual fenced/inline markdown so that
                # neither the generated query nor the first-line fallback leaks
                # fences or backticks into the search call. No-op on clean
                # generated queries; collapses to "" when the query is all code.
                search_query = _clean_search_query(search_query, max_len=150)

                if search_query:
                    # Execute web search using the final selected query
                    web_context, web_sources = comprehensive_web_search(
                        search_query, time_filter=time_filter, return_sources=True
                    )
                    preface.append(untrusted_context_message("web search results", web_context))
            except Exception as e:
                logger.error(f"Web search failed: {e}")
                preface.append({"role": "system", "content": "Web search encountered an error and could not retrieve results."})

        # Process non-YouTube URLs in message (YouTube handled by preprocess_message)
        # Skip auto-fetch for long pastes (the user already pasted the content —
        # fetching every embedded link buries the actual question under
        # hundreds of KB of duplicate page HTML and confuses the model) or for
        # link-heavy pastes (>3 URLs typically means it's a boilerplate-laden
        # blog post, not a "summarize this URL" request).
        urls = extract_urls(message)
        non_yt_urls = [u for u in urls if not is_youtube_url(u)]
        skip_url_fetch = len(message) > 2000 or len(non_yt_urls) > 3
        if not skip_url_fetch:
            for url in non_yt_urls:
                try:
                    result = fetch_webpage_content(url)
                except Exception:
                    # The URL and exception can both contain signed-query
                    # credentials or response-controlled text. Keep the log
                    # diagnostic stable as well as the model-facing context.
                    logger.warning("Automatic URL fetch failed while building context")
                    result = {"success": False, "error": ""}
                if result.get('success'):
                    content = result.get('content', '')[:10000]
                    note = HIDDEN_TEXT_NOTE.format(place='page') + '\n\n' if result.get('hidden_text') else ''
                    preface.append(untrusted_context_message(
                        f"web page: {url}",
                        f"Content from {url}:\n\n{note}{content}",
                        provenance_origin="external",
                    ))
                    # Automatic exact-URL reads are real network evidence even
                    # though they happen before the agent loop.  Publish the
                    # source through the same provenance channel as web search
                    # so the UI and persisted message do not make a grounded
                    # answer look like an unsupported no-tool response.
                    if not any(source.get("url") == url for source in web_sources):
                        web_sources.append({
                            "url": url,
                            "title": str(result.get("title") or url),
                            "acquisition": "automatic_url_fetch",
                        })
                else:
                    # A failed automatic URL fetch is context too. Never pass
                    # exception text or response-controlled diagnostics back to
                    # the model: reduce the result to a small transport-owned
                    # status and explicitly state that the page was not read.
                    error = str(result.get("error") or "")
                    status = "the page was unavailable"
                    status_match = re.match(r"^HTTP\s+(\d{3})\b", error)
                    if status_match:
                        status = f"the server returned HTTP {status_match.group(1)}"
                    elif error.startswith("TooLarge:"):
                        status = "the response exceeded the fetch size limit"
                    elif error.startswith("Rate limit"):
                        status = "the request was rate limited"
                    preface.append(untrusted_context_message(
                        "web page fetch failure",
                        f"A linked page was not read: {status}.",
                    ))

        # Skills index — progressive disclosure. Only injected when the
        # model has the `manage_skills` tool available (agent_mode), and
        # never in incognito mode (the user has explicitly opted out of
        # context retention this turn). In plain chat mode the model can't
        # call the tool anyway, so the index would be noise.
        if agent_mode and not incognito and use_skills and self.skills_manager:
            try:
                idx = self.skills_manager.index_for(owner=owner)
            except Exception as e:
                logger.debug(f"Skills index unavailable: {e}")
                idx = []
            if idx:
                by_cat: Dict[str, list] = {}
                for s in idx:
                    by_cat.setdefault(s.get("category") or "general", []).append(s)
                lines = ["[Available skills — call manage_skills(action='view', name='...') to load one when relevant]"]
                for cat in sorted(by_cat):
                    lines.append(f"  {cat}:")
                    for s in sorted(by_cat[cat], key=lambda x: x["name"]):
                        desc = s.get("description") or ""
                        lines.append(f"    - {s['name']}: {desc}" if desc else f"    - {s['name']}")
                preface.append(untrusted_context_message(
                    "available skills index",
                    "\n".join(lines),
                    arm_tool_gate=False,
                ))

        return preface, rag_sources, web_sources
