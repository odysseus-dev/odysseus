"""Images go to a llama.cpp model only when its server was started to accept them."""
import pytest

from src import chat_helpers

URL = "http://localhost:8080/v1"


class Reply:
    def __init__(self, status=200, payload=None, text=""):
        self.status_code, self.is_success = status, status < 400
        self._payload, self.text = payload, text

    def json(self):
        if self._payload is None:
            raise ValueError("no JSON")
        return self._payload


@pytest.fixture(autouse=True)
def server(monkeypatch):
    """A local endpoint whose answers the test chooses; records what it was asked."""
    class Server:
        props = Reply(404)
        image = Reply(200)
        asked = []

    state = Server()
    state.asked = []

    def get(url, headers=None, timeout=None, follow_redirects=False):
        state.asked.append((url, headers))
        return state.props if "/props" in url else Reply(404)

    def post(url, json=None, headers=None, timeout=None, follow_redirects=False):
        state.asked.append((url, headers))
        return state.image

    monkeypatch.setattr(chat_helpers.httpx, "get", get)
    monkeypatch.setattr(chat_helpers.httpx, "post", post)
    monkeypatch.delenv("ODYSSEUS_VISION_MODELS", raising=False)
    caches = (chat_helpers._lmstudio_models_cache, chat_helpers._llamacpp_vision_cache,
              chat_helpers._vision_probe_cache)
    for cache in caches:
        cache.clear()
    yield state
    for cache in caches:
        cache.clear()


def says(vision):
    return Reply(payload={"modalities": {"vision": vision, "audio": False}})


@pytest.mark.parametrize("model", ["Qwen2.5-VL-7B-Q4_K_M.gguf", "plain-model.gguf"])
@pytest.mark.parametrize("vision", [True, False])
def test_the_server_decides_not_the_name(server, model, vision):
    server.props = says(vision)
    assert chat_helpers.model_supports_vision(model, URL) is vision
    assert not any("chat/completions" in url for url, _headers in server.asked)


def test_qwen36_falls_back_to_name_when_probing_is_disabled(server, monkeypatch):
    monkeypatch.setenv("ODYSSEUS_VISION_PROBE", "0")
    assert chat_helpers.model_supports_vision("Qwen3.6-27B", URL) is True
    assert not any("chat/completions" in url for url, _headers in server.asked)


def test_qwen36_respects_a_local_image_rejection(server, monkeypatch):
    monkeypatch.setenv("ODYSSEUS_VISION_PROBE", "1")
    server.image = Reply(400)
    assert chat_helpers.model_supports_vision("Qwen3.6-27B", URL) is False


def test_explicit_vl_tag_still_skips_the_image_probe(server, monkeypatch):
    monkeypatch.setenv("ODYSSEUS_VISION_PROBE", "1")
    server.image = Reply(400)
    assert chat_helpers.model_supports_vision("Qwen3.6-VL-27B", URL) is True
    assert not any("chat/completions" in url for url, _headers in server.asked)


def test_remote_qwen36_needs_no_probe(server):
    assert chat_helpers.model_supports_vision("qwen36-27b-mlx", "https://model.example.test/v1")
    assert server.asked == []


def test_the_question_names_the_model_and_never_loads_it(server):
    server.props = says(True)
    chat_helpers.llamacpp_supports_vision(URL, "org/a model:Q4", headers={"Authorization": "Bearer k"})
    assert server.asked == [
        ("http://localhost:8080/props?model=org%2Fa+model%3AQ4&autoload=false", {"Authorization": "Bearer k"})]


@pytest.mark.parametrize("props", [
    Reply(404), Reply(), Reply(payload=[]), Reply(payload={}), Reply(payload={"modalities": []}),
    Reply(payload={"modalities": {"vision": "yes"}}), Reply(400, payload={"modalities": {"vision": False}}),
])
def test_without_an_answer_the_name_decides(server, props):
    server.props = props
    assert chat_helpers.model_supports_vision("Qwen2.5-VL-7B", URL) is True
    assert not any("chat/completions" in url for url, _headers in server.asked)


def test_the_answer_is_kept_for_a_minute(server, monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(chat_helpers.time, "time", lambda: now[0])
    server.props = says(False)
    assert chat_helpers.llamacpp_supports_vision(URL, "m") is False
    server.props = says(True)  # restarted with its vision file
    assert chat_helpers.llamacpp_supports_vision(URL, "m") is False
    now[0] += 61
    assert chat_helpers.llamacpp_supports_vision(URL, "m") is True


def test_the_override_wins_without_asking(server, monkeypatch):
    monkeypatch.setenv("ODYSSEUS_VISION_MODELS", "other, plain")
    server.props = says(False)
    assert chat_helpers.model_supports_vision("plain-model", URL) is True
    assert server.asked == []


def test_a_public_provider_is_never_asked(server):
    assert chat_helpers.model_supports_vision("gpt-4o", "https://api.openai.com/v1") is True
    assert chat_helpers.llamacpp_supports_vision("https://api.openai.com/v1", "gpt-4o") is None
    assert server.asked == []


@pytest.mark.parametrize("reply, verdict", [
    (Reply(500, text='{"error":{"message":"image input is not supported - hint: provide the mmproj"}}'), False),
    (Reply(500, text="out of memory"), None),
    (Reply(503, text="Loading model"), None),
])
def test_the_probe_understands_a_missing_vision_file(server, reply, verdict):
    server.image = reply
    assert chat_helpers.probe_endpoint_supports_vision(URL, "plain") is verdict


def test_an_undecided_probe_is_repeated_soon(server, monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(chat_helpers.time, "time", lambda: now[0])
    server.image = Reply(503, text="Loading model")
    assert chat_helpers.probe_endpoint_supports_vision(URL, "plain") is None
    server.image = Reply(200)
    now[0] += 61
    assert chat_helpers.probe_endpoint_supports_vision(URL, "plain") is True
