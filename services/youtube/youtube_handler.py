"""
YouTube handling — transcript extraction, comment fetching (yt-dlp),
and context formatting for LLM injection. Used by chat_handler.py.
"""

import asyncio
import json
import logging
import shutil
import sys
import urllib.parse
from pathlib import Path
from typing import Dict, Any, List, Optional, Sequence

from src.model_context import estimate_text_tokens, estimate_tokens
from src.prompt_security import untrusted_context_message

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

# Fallback character limits used when the model's context window is unknown.
DEFAULT_TRANSCRIPT_MAX_CHARS = 8000
DEFAULT_COMMENTS_MAX_CHARS = 4000

# Fraction of remaining model context (after system prompt, history, user
# message, and answer reserve) allotted to all pasted YouTube context combined.
YOUTUBE_CONTEXT_SHARE = 0.50
# Maximum fraction of the YouTube content budget allotted to video comments.
YOUTUBE_COMMENTS_SHARE = 0.20
# Reserve at least trim_for_context's default 512-token floor for the answer,
# scaling up to 2048 tokens when room allows.
MIN_ANSWER_RESERVE_TOKENS = 512
MAX_ANSWER_RESERVE_TOKENS = 2048
MIN_COMMENTS_BUDGET_TOKENS = 80
MIN_TRANSCRIPT_SLOT_TOKENS = 60

YOUTUBE_INSTRUCTION_PROMPT = """When the user shares a YouTube video, respond with a structured breakdown:

1. **Summary** — Concise overview of the video's content and main thesis (2-4 sentences)
2. **Key Points** — Bullet list of the most important topics, arguments, or moments
3. **Notable Timestamps** — If timestamps are available from the transcript, highlight 3-5 interesting moments with their approximate timestamps (e.g. "03:45 — discusses X")
4. **Audience Reception** — If comments are available, summarize what viewers think: general sentiment, top reactions, any debate or controversy

Keep it conversational and concise. Do NOT web search for this video — use only the transcript and comments provided."""

# ---------------------------------------------------------------------------
# Init / helpers
# ---------------------------------------------------------------------------

# Will be set at startup by init_youtube()
YouTubeTranscriptApi = None
YOUTUBE_AVAILABLE = False


def _find_ytdlp() -> str:
    """Find the yt-dlp binary: venv bin first, then system PATH."""
    venv_bin = Path(sys.executable).parent / "yt-dlp"
    if venv_bin.exists():
        return str(venv_bin)
    found = shutil.which("yt-dlp")
    return found or "yt-dlp"


def init_youtube():
    """Import and cache the YouTube transcript API."""
    global YouTubeTranscriptApi, YOUTUBE_AVAILABLE
    try:
        from youtube_transcript_api import YouTubeTranscriptApi as _Api
        YouTubeTranscriptApi = _Api
        YOUTUBE_AVAILABLE = True
        logger.info("YouTube transcript API available")
    except ImportError as e:
        logger.warning(f"youtube-transcript-api not installed: {e}")
        YOUTUBE_AVAILABLE = False


def is_youtube_url(url: str) -> bool:
    if not isinstance(url, str):
        return False
    parsed = urllib.parse.urlparse(url.strip())
    if parsed.scheme.lower() not in ("http", "https"):
        return False
    host = (parsed.hostname or "").lower()
    return host in _YT_HOSTS or host in ("youtu.be", "www.youtu.be")


# youtube.com-shaped hosts. music.youtube.com serves the same /watch and
# /shorts paths, so links shared from YouTube Music must resolve too.
_YT_HOSTS = ("www.youtube.com", "youtube.com", "m.youtube.com", "music.youtube.com")
# Path prefixes whose first following segment is the video id. Covers the
# /embed/ player, Shorts (/shorts/), live streams (/live/), and the legacy
# /v/ embed — all of which `is_youtube_url` already treats as YouTube, so
# they must be extractable or the link is silently dropped (neither web-fetched
# nor transcript-fetched) by the chat pipeline.
_YT_PATH_PREFIXES = ("/embed/", "/shorts/", "/live/", "/v/")


def extract_youtube_id(url: str) -> Optional[str]:
    """Extract a YouTube video ID from the common URL shapes:
    watch?v=, youtu.be/<id>, /embed/<id>, /shorts/<id>, /live/<id>, /v/<id>,
    across youtube.com / m.youtube.com / music.youtube.com / youtu.be."""
    if not isinstance(url, str):
        return None
    parsed = urllib.parse.urlparse(url)
    host = (parsed.hostname or "").lower()
    if host in _YT_HOSTS:
        if parsed.path == "/watch":
            params = urllib.parse.parse_qs(parsed.query)
            if params.get("v"):
                return params["v"][0]
        else:
            for prefix in _YT_PATH_PREFIXES:
                if parsed.path.startswith(prefix):
                    vid = parsed.path[len(prefix):].split("/")[0]
                    if vid:
                        return vid
    elif host == "youtu.be":
        vid = parsed.path.lstrip("/").split("/")[0]
        if vid:
            return vid
    return None


def _pick_transcript(transcripts: Sequence[Any]) -> Any:
    """Pick the captions to read when a video has none under plain ``en``.

    Regional English (``en-GB``) comes first. After that the captions in the
    spoken language, which is the language YouTube transcribes automatically;
    captions a person wrote are listed before the automatic ones.
    """
    spoken = next((t.language_code for t in transcripts if t.is_generated), None)
    for matches in (
        lambda code: code.startswith("en-"),
        lambda code: code == spoken,
    ):
        for transcript in transcripts:
            if matches(transcript.language_code):
                return transcript
    return transcripts[0]


def _fetch_transcript(video_id: str) -> Any:
    """Fetch the English captions, or those in the video's own language."""
    from youtube_transcript_api import NoTranscriptFound

    api = YouTubeTranscriptApi()
    try:
        return api.fetch(video_id)
    except NoTranscriptFound:
        return _pick_transcript(list(api.list(video_id))).fetch()


async def extract_transcript_async(
    url: str, video_id: str, max_retries: int = 3, max_len: Optional[int] = None
) -> Dict[str, Any]:
    """
    Async YouTube transcript extraction with retries.

    Args:
        url: Full YouTube URL
        video_id: Extracted video ID
        max_retries: Number of attempts
        max_len: Optional explicit character cap for the plain-text transcript.
            When omitted, returns the full transcript so callers can size it
            against the active model's context window.

    Returns:
        Dict with success/error/transcript keys
    """
    if not YOUTUBE_AVAILABLE or YouTubeTranscriptApi is None:
        return {"success": False, "error": "YouTube transcript API not available", "transcript": None}

    for attempt in range(max_retries):
        try:
            transcript = _fetch_transcript(video_id)
            transcript_list = list(transcript)

            formatted = []
            for snippet in transcript_list:
                text = snippet.text.strip()
                if not text:
                    continue
                start = snippet.start
                formatted.append({
                    "text": text,
                    "start": start,
                    "duration": snippet.duration,
                    "timestamp": f"{int(start // 60):02d}:{int(start % 60):02d}",
                })

            full_text = " ".join(e["text"] for e in formatted)
            if max_len is not None and max_len > 0 and len(full_text) > max_len:
                full_text = full_text[:max_len] + "... [transcript truncated]"

            return {
                "success": True,
                "transcript": full_text,
                "video_id": video_id,
                "language": getattr(transcript, "language_code", "en"),
                "is_generated": getattr(transcript, "is_generated", False),
                "segments": formatted,
            }
        except Exception as e:
            logger.warning(f"Transcript attempt {attempt + 1} failed: {e}")
            if attempt < max_retries - 1:
                await asyncio.sleep(1 * (attempt + 1))

    return {"success": False, "error": f"Failed after {max_retries} attempts", "transcript": None}


def _fits_budget(
    text: str,
    max_chars: Optional[int],
    max_tokens: Optional[int],
) -> bool:
    if max_chars is not None and len(text) > max_chars:
        return False
    if max_tokens is not None and estimate_text_tokens(text) > max_tokens:
        return False
    return True


def _truncation_notice(
    shown_chars: int,
    total_chars: int,
    next_offset: int,
    video_id: str,
    url: str,
) -> str:
    target = f'video_id="{video_id}"' if video_id else f'url="{url}"'
    return (
        f"\n\n[Transcript truncated: showing {shown_chars} of {total_chars} characters. "
        f'Use youtube_tool with action="transcript", {target}, offset={next_offset} to read more.]'
    )


def _compact_omitted_stub(video_id: str, url: str) -> str:
    target = f'video_id="{video_id}"' if video_id else f'url="{url}"'
    id_line = f"Video ID: {video_id}\n" if video_id else ""
    return (
        "\n[YOUTUBE VIDEO TRANSCRIPT]\n"
        f"{id_line}"
        f'[Transcript omitted for context limits. Use youtube_tool with action="transcript", '
        f"{target}, offset=0 to read it.]\n"
        "[END TRANSCRIPT]\n"
    )


def _truncate_plain_slice(
    text: str,
    prefix: str,
    footer: str,
    notice_fn,
    max_chars: Optional[int],
    max_tokens: Optional[int],
) -> Optional[str]:
    """Binary-search the longest prefix of text whose wrapped output fits."""
    if not text:
        candidate = prefix + notice_fn(0) + footer
        return candidate if _fits_budget(candidate, max_chars, max_tokens) else None

    low, high = 0, len(text) - 1
    best = -1
    while low <= high:
        mid = (low + high) // 2
        candidate = prefix + text[:mid] + notice_fn(mid) + footer
        if _fits_budget(candidate, max_chars, max_tokens):
            best = mid
            low = mid + 1
        else:
            high = mid - 1

    if best < 0:
        return None

    # Snap back to a word boundary when practical so words are not split mid-token.
    if best > 0 and best < len(text) and not text[best].isspace():
        ws = text.rfind(" ", max(0, best - 80), best)
        if ws > 0:
            candidate = prefix + text[:ws] + notice_fn(ws) + footer
            if _fits_budget(candidate, max_chars, max_tokens):
                return candidate

    return prefix + text[:best] + notice_fn(best) + footer


def format_transcript_for_context(
    transcript_data: Dict[str, Any],
    url: str,
    title: str = "",
    channel: str = "",
    *,
    max_chars: Optional[int] = None,
    max_tokens: Optional[int] = None,
) -> str:
    """Format transcript data for inclusion in LLM context.

    Prefers the full timestamped transcript when it fits the budget, falls back
    to the full plain-text transcript if that fits, and otherwise truncates the
    plain-text transcript with a continuation notice pointing to youtube_tool.
    When neither max_chars nor max_tokens is specified, uses
    DEFAULT_TRANSCRIPT_MAX_CHARS (8,000).
    """
    if not transcript_data.get("success"):
        header = ""
        if title:
            header = f' "{title}"'
            if channel:
                header += f" by {channel}"
        return f"\n[YouTube Video{header}: Transcript unavailable ({transcript_data.get('error', 'Unknown error')}). Use the comments below if available, do NOT web search for this video.]"

    if max_chars is None and max_tokens is None:
        max_chars = DEFAULT_TRANSCRIPT_MAX_CHARS

    transcript = str(transcript_data.get("transcript") or "")
    video_id = str(transcript_data.get("video_id") or "")
    language = transcript_data.get("language", "unknown")
    is_generated = transcript_data.get("is_generated", False)
    raw_segments = transcript_data.get("segments") or []
    valid_segments = [seg for seg in raw_segments if isinstance(seg, dict)]

    header = "\n[YOUTUBE VIDEO TRANSCRIPT]\n"
    if title:
        header += f"Title: {title}\n"
    if channel:
        header += f"Channel: {channel}\n"
    header += f"Video ID: {video_id}\n"
    header += f"Language: {language}\n"
    header += f"Source: {'Auto-generated' if is_generated else 'Manual'}\n"
    header += f"URL: {url}\n\n"
    footer = "\n[END TRANSCRIPT]\n"

    ts_lines: List[str] = []
    if valid_segments:
        ts_lines = [
            f"[{seg.get('timestamp') or '??:??'}] {seg.get('text') or ''}"
            for seg in valid_segments
        ]
        timestamped_full = header + "Timestamped Transcript:\n" + "\n".join(ts_lines) + "\n" + footer
        if _fits_budget(timestamped_full, max_chars, max_tokens):
            return timestamped_full

    if valid_segments:
        seg_texts = [str(seg.get("text") or "").strip() for seg in valid_segments]
        plain_text = " ".join(t for t in seg_texts if t) or transcript
    else:
        seg_texts = []
        plain_text = transcript

    plain_prefix = header + "Transcript:\n"
    plain_full = plain_prefix + plain_text + footer
    if _fits_budget(plain_full, max_chars, max_tokens):
        return plain_full

    total_plain_chars = len(plain_text)

    # Prefer cutting at a segment boundary when segments are present so the
    # youtube_tool continuation offset lands cleanly on the next segment.
    if valid_segments and len(valid_segments) > 1:
        ts_offsets = [0]
        running_ts = 0
        for line in ts_lines:
            running_ts += len(line) + 1
            ts_offsets.append(running_ts)

        low, high = 1, len(valid_segments) - 1
        best_k = 0
        while low <= high:
            mid = (low + high) // 2
            shown = " ".join(t for t in seg_texts[:mid] if t)
            notice = _truncation_notice(len(shown), total_plain_chars, ts_offsets[mid], video_id, url)
            candidate = plain_prefix + shown + notice + footer
            if _fits_budget(candidate, max_chars, max_tokens):
                best_k = mid
                low = mid + 1
            else:
                high = mid - 1

        if best_k > 0:
            shown = " ".join(t for t in seg_texts[:best_k] if t)
            notice = _truncation_notice(len(shown), total_plain_chars, ts_offsets[best_k], video_id, url)
            return plain_prefix + shown + notice + footer

        # Even the first segment exceeded the budget; slice plain_text with offset=0.
        sliced = _truncate_plain_slice(
            plain_text,
            plain_prefix,
            footer,
            lambda n: _truncation_notice(n, total_plain_chars, 0, video_id, url),
            max_chars,
            max_tokens,
        )
        if sliced is not None:
            return sliced
    else:
        sliced = _truncate_plain_slice(
            plain_text,
            plain_prefix,
            footer,
            lambda n: _truncation_notice(n, total_plain_chars, n, video_id, url),
            max_chars,
            max_tokens,
        )
        if sliced is not None:
            return sliced

    stub = _compact_omitted_stub(video_id, url)
    if _fits_budget(stub, max_chars, max_tokens):
        return stub
    return stub


def compute_youtube_token_budget(
    context_length: int,
    used_tokens: int,
    *,
    context_known: bool,
) -> Optional[int]:
    """Compute the shared token budget for all pasted YouTube context.

    Returns None when the model's context length is unknown so callers keep
    the fixed 8,000-character fallback.
    """
    if not context_known or context_length <= 0:
        return None

    free_before_reserve = max(0, int(context_length) - max(0, int(used_tokens)))
    base_reserve = min(
        MAX_ANSWER_RESERVE_TOKENS,
        max(MIN_ANSWER_RESERVE_TOKENS, int(context_length) // 8),
    )
    answer_reserve = min(
        base_reserve,
        max(MIN_ANSWER_RESERVE_TOKENS, free_before_reserve // 2),
    )
    remaining = max(0, free_before_reserve - answer_reserve)
    hard_remaining = max(0, free_before_reserve - MIN_ANSWER_RESERVE_TOKENS)
    return min(int(remaining * YOUTUBE_CONTEXT_SHARE), hard_remaining)


def _allocate_waterfill(demands: Sequence[int], total_budget: int) -> List[int]:
    """Fairly distribute total_budget across items, redistributing unused share."""
    n = len(demands)
    if n == 0:
        return []
    budget = max(0, int(total_budget))
    allocations = [0] * n
    remaining_indices = list(range(n))
    remaining_budget = budget

    while remaining_indices and remaining_budget > 0:
        share = remaining_budget // len(remaining_indices)
        if share == 0:
            for idx in remaining_indices:
                if remaining_budget <= 0:
                    break
                if demands[idx] > allocations[idx]:
                    allocations[idx] += 1
                    remaining_budget -= 1
            break

        progressed = False
        next_indices = []
        for idx in remaining_indices:
            need = max(0, int(demands[idx])) - allocations[idx]
            if need <= share:
                allocations[idx] += need
                remaining_budget -= need
                progressed = True
            else:
                next_indices.append(idx)

        if not progressed:
            extra = remaining_budget % len(next_indices)
            for pos, idx in enumerate(next_indices):
                give = share + (1 if pos < extra else 0)
                allocations[idx] += min(give, max(0, int(demands[idx])) - allocations[idx])
            break
        remaining_indices = next_indices

    return allocations


def _transcript_full_length(transcript_data: Dict[str, Any], url: str, title: str, channel: str) -> tuple[int, int]:
    """Return (full_chars, full_tokens) for one video's untruncated transcript block."""
    if not transcript_data.get("success"):
        err_text = format_transcript_for_context(transcript_data, url, title, channel)
        return len(err_text), estimate_text_tokens(err_text)

    # Measure untruncated timestamped (or plain) output to compute exact demand.
    unbounded = format_transcript_for_context(
        transcript_data, url, title, channel, max_chars=10**9, max_tokens=10**9
    )
    return len(unbounded), estimate_text_tokens(unbounded)


def build_youtube_context_messages(
    video_entries: Sequence[Dict[str, Any]],
    *,
    context_length: int = 0,
    context_known: bool = False,
    used_tokens: int = 0,
) -> List[str]:
    """Format pasted YouTube links (instruction, transcripts, comments) to fit context.

    When context_known is False, keeps the 8,000-character transcript limit and
    4,000-character comments limit (shared across multiple links). When
    context_known is True, sizes all items together against the remaining token
    budget, including untrusted_context_message wrapper overhead.
    """
    if not video_entries:
        return []

    total_yt_tokens = compute_youtube_token_budget(
        context_length, used_tokens, context_known=context_known
    )

    # Unknown context window: keep today's fixed character caps, shared across links.
    if total_yt_tokens is None:
        n = len(video_entries)
        if n == 1:
            t_char_budgets = [DEFAULT_TRANSCRIPT_MAX_CHARS]
            c_char_budgets = [DEFAULT_COMMENTS_MAX_CHARS]
        else:
            t_demands = [
                _transcript_full_length(
                    e["transcript_data"], e["url"], e.get("title", ""), e.get("channel", "")
                )[0]
                for e in video_entries
            ]
            t_char_budgets = _allocate_waterfill(t_demands, DEFAULT_TRANSCRIPT_MAX_CHARS)
            c_demands = [
                len(format_comments_for_context(e["comments_data"], e["url"], max_chars=DEFAULT_COMMENTS_MAX_CHARS))
                for e in video_entries
            ]
            c_char_budgets = _allocate_waterfill(c_demands, DEFAULT_COMMENTS_MAX_CHARS)

        out: List[str] = [YOUTUBE_INSTRUCTION_PROMPT]
        for entry, t_cap, c_cap in zip(video_entries, t_char_budgets, c_char_budgets):
            out.append(
                format_transcript_for_context(
                    entry["transcript_data"],
                    entry["url"],
                    entry.get("title", ""),
                    entry.get("channel", ""),
                    max_chars=t_cap,
                )
            )
            if c_cap > 0:
                comments_ctx = format_comments_for_context(
                    entry["comments_data"], entry["url"], max_chars=c_cap
                )
                if comments_ctx:
                    out.append(comments_ctx)
        return out

    # Known context window: budget strictly in tokens, accounting for wrappers.
    wrapper_tokens = estimate_tokens([untrusted_context_message("youtube transcript", "")])
    instruction_tokens = estimate_tokens(
        [untrusted_context_message("youtube transcript", YOUTUBE_INSTRUCTION_PROMPT)]
    )

    n = len(video_entries)
    min_all_transcripts = n * (wrapper_tokens + MIN_TRANSCRIPT_SLOT_TOKENS)
    if total_yt_tokens >= instruction_tokens + min_all_transcripts:
        include_instruction = True
        remaining = total_yt_tokens - instruction_tokens
    else:
        include_instruction = False
        remaining = total_yt_tokens

    # Reserve wrapper overhead (plus 1 token rounding margin per message for
    # estimate_text_tokens integer truncation) for every transcript upfront.
    content_tokens = max(0, remaining - n * (wrapper_tokens + 1))

    # Comments share up to YOUTUBE_COMMENTS_SHARE of the content pool (capped at
    # DEFAULT_COMMENTS_MAX_CHARS per video). Unused comment tokens stay for transcripts.
    comment_candidates: List[int] = []
    comment_demands: List[int] = []
    for idx, entry in enumerate(video_entries):
        full_comments = format_comments_for_context(
            entry["comments_data"], entry["url"], max_chars=DEFAULT_COMMENTS_MAX_CHARS
        )
        if full_comments:
            comment_candidates.append(idx)
            comment_demands.append(estimate_text_tokens(full_comments) + wrapper_tokens)

    formatted_comments: Dict[int, str] = {}
    if comment_candidates:
        comment_pool = int(content_tokens * YOUTUBE_COMMENTS_SHARE)
        c_allocs = _allocate_waterfill(comment_demands, comment_pool)
        for idx, alloc in zip(comment_candidates, c_allocs):
            body_budget = alloc - wrapper_tokens
            if body_budget < MIN_COMMENTS_BUDGET_TOKENS:
                continue
            entry = video_entries[idx]
            text = format_comments_for_context(
                entry["comments_data"],
                entry["url"],
                max_chars=DEFAULT_COMMENTS_MAX_CHARS,
                max_tokens=body_budget,
            )
            if text:
                actual_cost = estimate_tokens([untrusted_context_message("youtube transcript", text)])
                if actual_cost <= content_tokens:
                    formatted_comments[idx] = text
                    content_tokens -= actual_cost

    # Distribute all remaining content_tokens across transcripts via water-filling.
    t_demands = [
        _transcript_full_length(
            e["transcript_data"], e["url"], e.get("title", ""), e.get("channel", "")
        )[1]
        for e in video_entries
    ]
    t_allocs = _allocate_waterfill(t_demands, content_tokens)

    out = [YOUTUBE_INSTRUCTION_PROMPT] if include_instruction else []
    for idx, (entry, t_tok) in enumerate(zip(video_entries, t_allocs)):
        out.append(
            format_transcript_for_context(
                entry["transcript_data"],
                entry["url"],
                entry.get("title", ""),
                entry.get("channel", ""),
                max_tokens=t_tok,
            )
        )
        if idx in formatted_comments:
            out.append(formatted_comments[idx])
    return out


async def fetch_youtube_comments(
    video_id: str, max_comments: int = 25, timeout: int = 30
) -> Dict[str, Any]:
    """Fetch top comments for a YouTube video using yt-dlp.

    Returns dict with 'success', 'comments' list, 'error'.
    """
    try:
        cmd = [
            _find_ytdlp(),
            "--skip-download",
            "--write-comments",
            "--extractor-args", f"youtube:max_comments={max_comments},all,100,0",
            "--dump-json",
            "--js-runtimes", "node",
            "--remote-components", "ejs:github",
            f"https://www.youtube.com/watch?v={video_id}",
        ]

        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        # Bound the wait on the process actually finishing, not on spawning it.
        # create_subprocess_exec returns as soon as the child starts, so wrapping
        # it in wait_for never enforces the timeout — proc.communicate() is the
        # blocking step. Kill and reap the child if it overruns so it does not
        # linger after we return.
        try:
            stdout, stderr = await asyncio.wait_for(
                proc.communicate(), timeout=timeout
            )
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            raise

        if proc.returncode != 0:
            return {"success": False, "error": f"yt-dlp failed: {stderr.decode()[:200]}", "comments": []}

        data = json.loads(stdout.decode())
        title = data.get("title", "")
        channel = data.get("channel", "") or data.get("uploader", "")
        raw_comments = data.get("comments", [])

        comments = []
        for c in raw_comments[:max_comments]:
            text = (c.get("text") or "").strip()
            if not text:
                continue
            comments.append({
                "author": c.get("author", "Unknown"),
                "text": text,
                "likes": c.get("like_count", 0),
            })

        # Sort by likes descending — most popular comments first
        comments.sort(key=lambda x: x.get("likes", 0), reverse=True)

        return {"success": True, "comments": comments, "count": len(comments),
                "title": title, "channel": channel}

    except asyncio.TimeoutError:
        logger.warning(f"Comment fetch timed out for {video_id}")
        return {"success": False, "error": "Comment fetch timed out", "comments": []}
    except FileNotFoundError:
        logger.warning("yt-dlp not installed — cannot fetch comments")
        return {"success": False, "error": "yt-dlp not installed", "comments": []}
    except Exception as e:
        logger.warning(f"Failed to fetch comments for {video_id}: {e}")
        return {"success": False, "error": str(e), "comments": []}


def format_comments_for_context(
    comments_data: Dict[str, Any],
    url: str,
    *,
    max_chars: Optional[int] = None,
    max_tokens: Optional[int] = None,
) -> str:
    """Format YouTube comments for inclusion in LLM context."""
    if not comments_data.get("success") or not comments_data.get("comments"):
        return ""

    if max_chars is None:
        max_chars = DEFAULT_COMMENTS_MAX_CHARS

    comments = [c for c in comments_data["comments"] if isinstance(c, dict)]
    if not comments:
        return ""

    header = f"\n[YOUTUBE VIDEO COMMENTS — Top {len(comments)} by popularity]\nURL: {url}\n\n"
    footer = "[END COMMENTS]\n"
    trunc_footer = "\n[Comments truncated]\n[END COMMENTS]\n"

    if not _fits_budget(header + trunc_footer, max_chars, max_tokens):
        return ""

    ctx = header
    added = 0
    truncated = False
    for i, c in enumerate(comments, 1):
        likes = c.get("likes", 0)
        likes_str = f" [{likes} likes]" if likes else ""
        author = c.get("author") or "Unknown"
        comment_text = c.get("text") or ""
        entry = f"{i}. @{author}{likes_str}: {comment_text}\n\n"
        remaining_after = i < len(comments)
        needed_footer = trunc_footer if remaining_after else footer
        if _fits_budget(ctx + entry + needed_footer, max_chars, max_tokens):
            ctx += entry
            added += 1
        else:
            if added == 0:
                # Fit a truncated prefix of the top comment if space allows.
                prefix = f"{i}. @{author}{likes_str}: "
                text = str(comment_text)
                low, high, best = 0, len(text), -1
                while low <= high:
                    mid = (low + high) // 2
                    cand = ctx + prefix + text[:mid] + trunc_footer
                    if _fits_budget(cand, max_chars, max_tokens):
                        best = mid
                        low = mid + 1
                    else:
                        high = mid - 1
                if best > 20:
                    return ctx + prefix + text[:best] + trunc_footer
                return ""
            truncated = True
            break

    return ctx + (trunc_footer if truncated else footer)
