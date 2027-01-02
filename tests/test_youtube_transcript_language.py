"""Videos without English captions are read in their own language."""
from types import SimpleNamespace

import pytest
from youtube_transcript_api import NoTranscriptFound

from services.youtube import youtube_handler
from services.youtube.youtube_handler import (
    extract_transcript_async,
    format_transcript_for_context,
)

VIDEO_ID = "langvid1234"
VIDEO_URL = f"https://youtu.be/{VIDEO_ID}"


class _Fetched(list):
    def __init__(self, language_code, is_generated):
        super().__init__([
            SimpleNamespace(text=f"captions in {language_code}", start=0.0, duration=2.0)
        ])
        self.language_code = language_code
        self.is_generated = is_generated


class _Track:
    def __init__(self, language_code, is_generated):
        self.language_code = language_code
        self.is_generated = is_generated

    def fetch(self):
        return _Fetched(self.language_code, self.is_generated)


def _use_tracks(monkeypatch, *tracks):
    class _Api:
        def list(self, video_id):
            assert video_id == VIDEO_ID
            return iter([_Track(*track) for track in tracks])

        def fetch(self, video_id, languages=("en",)):
            for track in self.list(video_id):
                if track.language_code in languages:
                    return track.fetch()
            raise NoTranscriptFound(video_id, languages, None)

    monkeypatch.setattr(youtube_handler, "YOUTUBE_AVAILABLE", True)
    monkeypatch.setattr(youtube_handler, "YouTubeTranscriptApi", _Api)


MANUAL, GENERATED = False, True


@pytest.mark.parametrize("tracks, language, is_generated", [
    ([("ko", GENERATED)], "ko", GENERATED),
    ([("de", MANUAL), ("en", MANUAL), ("de", GENERATED)], "en", MANUAL),
    ([("en", GENERATED)], "en", GENERATED),
    ([("ar", MANUAL), ("en-GB", MANUAL)], "en-GB", MANUAL),
    ([("ar", MANUAL), ("fr", MANUAL), ("fr", GENERATED)], "fr", MANUAL),
    ([("ar", MANUAL), ("fr", GENERATED)], "fr", GENERATED),
    ([("uk", MANUAL), ("pl", MANUAL)], "uk", MANUAL),
])
async def test_caption_track_that_is_read(monkeypatch, tracks, language, is_generated):
    _use_tracks(monkeypatch, *tracks)

    data = await extract_transcript_async(VIDEO_URL, VIDEO_ID, max_retries=1)

    assert data["success"], data.get("error")
    assert data["transcript"] == f"captions in {language}"
    assert (data["language"], data["is_generated"]) == (language, is_generated)


async def test_context_names_the_language_and_source(monkeypatch):
    _use_tracks(monkeypatch, ("ko", GENERATED))

    data = await extract_transcript_async(VIDEO_URL, VIDEO_ID, max_retries=1)
    context = format_transcript_for_context(data, VIDEO_URL)

    assert "Language: ko" in context
    assert "Source: Auto-generated" in context
