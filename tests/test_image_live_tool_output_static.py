from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def test_live_tool_output_uses_saved_history_image_normalizer():
    chat = (ROOT / "static/js/chat.js").read_text(encoding="utf-8")
    assert "import { generatedImageResult } from './generatedImageResult.js';" in chat

    start = chat.index("} else if (json.type === 'tool_output') {")
    end = chat.index("} else if (json.type === 'doc_stream_open') {", start)
    block = chat[start:end]
    assert "const liveImage = generatedImageResult(json);" in block
    assert "_appendGeneratedImageBubble(liveImage, streamSessionId);" in block


def test_canonical_turn_replacement_does_not_consume_generated_image_bubbles():
    turn = (ROOT / "static/js/turnRendering.js").read_text(encoding="utf-8")
    assert "if (node.matches('.generated-image-wrap, .searxng-search-preview')) continue;" in turn
