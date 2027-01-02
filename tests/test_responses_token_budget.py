from src.generation_budget import fit_output_token_budget
from src.model_context import estimate_tokens


def test_responses_text_blocks_match_plain_text_budget():
    text = "large prompt " * 1000
    for role, kind in (("user", "input_text"), ("assistant", "output_text")):
        plain = [{"role": role, "content": text}]
        blocks = [{"role": role, "content": [{"type": kind, "text": text}]}]
        assert estimate_tokens(blocks) == estimate_tokens(plain)
        assert fit_output_token_budget(2048, 4096, blocks) == 1


def test_mixed_content_counts_text_without_counting_image_data():
    blocks = [
        {"type": "input_text", "text": "Describe this image"},
        {"type": "input_image", "image_url": "data:image/png;base64," + "A" * 4000},
        {"type": "text", "text": "in detail"},
    ]
    assert estimate_tokens([{"content": blocks}]) == estimate_tokens(
        [{"content": [{"type": "text", "text": "Describe this image"}, blocks[2]]}]
    )
