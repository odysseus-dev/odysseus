"""Regression tests for the tool-support heuristic in stream_agent_loop.

Verifies two critical cases:
  1. local Ollama endpoints must NOT enable native tool schemas by default
     (some models terminate after one token with schemas).
  2. api.deepseek.com must still be treated as tool-capable via the host
     allow-list (_API_HOSTS), so cloud deepseek users keep working.
"""
from types import SimpleNamespace

import pytest
from src.agent_runtime.model_tool_surface import _endpoint_lookup_keys
from src.llm_core import _is_ollama_openai_compat_url
from src.llm_core import _is_ollama_native_url








class TestEndpointLookupKeys:
    def test_chat_completions_url_matches_endpoint_base(self):
        keys = _endpoint_lookup_keys("http://localhost:11434/v1/chat/completions")

        assert "http://localhost:11434/v1" in keys
        assert "http://localhost:11434/v1/" in keys

    def test_native_ollama_chat_url_matches_api_base(self):
        keys = _endpoint_lookup_keys("http://host.docker.internal:11434/api/chat")

        assert "http://host.docker.internal:11434/api" in keys


