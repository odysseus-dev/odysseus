# services/youtube/__init__.py
"""YouTube service — transcript extraction."""

from .youtube_handler import (
    init_youtube,
    is_youtube_url,
    extract_youtube_id,
    extract_transcript_async,
    format_transcript_for_context,
    fetch_youtube_comments,
    format_comments_for_context,
    compute_youtube_token_budget,
    build_youtube_context_messages,
)

__all__ = [
    "init_youtube",
    "is_youtube_url",
    "extract_youtube_id",
    "extract_transcript_async",
    "format_transcript_for_context",
    "fetch_youtube_comments",
    "format_comments_for_context",
    "compute_youtube_token_budget",
    "build_youtube_context_messages",
]
