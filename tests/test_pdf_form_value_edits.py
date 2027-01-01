"""Filling in a PDF form saves into the form; rewriting its text makes a copy."""
import pytest

from src.agent_tools.document_tools import _needs_pdf_text_copy
from src.pdf_form_doc import parse_markdown_to_values, render_form_as_markdown, repair_form_lines

UPLOAD = "0123456789abcdef0123456789abcdef.pdf"
FIELDS = [
    {"name": "Full name", "label": "Full name", "type": "text", "value": "", "page": 1},
    {"name": "Agree", "label": "Agree", "type": "checkbox", "value": False, "page": 1},
]


@pytest.fixture
def form():
    return render_form_as_markdown(FIELDS, UPLOAD, "Form", "Original text")


def test_filled_values_stay_in_the_form(form):
    filled = form.replace("**Full name:** _(empty)_", "**Full name:** Jane Doe").replace("[ ] **Agree**", "[x] **Agree**")

    assert parse_markdown_to_values(filled) == {"Full name": "Jane Doe", "Agree": True}
    assert not _needs_pdf_text_copy(form, filled)


@pytest.mark.parametrize("line, value", [("- **Full name:** Jane Doe", "Jane Doe"), ("- **Full name:**", "")])
def test_a_line_retyped_without_its_marker_stays_a_field(form, line, value):
    retyped = form.replace("- **Full name:** _(empty)_ <!-- field=Full%20name type=text -->", line)
    repaired = repair_form_lines(form, retyped)

    assert parse_markdown_to_values(repaired)["Full name"] == value
    assert not _needs_pdf_text_copy(form, repaired)


@pytest.mark.parametrize("find, replace", [
    ("**Full name:** ", "**Full name:** Jane Doe "),
    ("**Full name:** _(empty)", "**Full name:** Jane Doe"),
    ("**Full name:** _(empty", "**Full name:** Jane Doe"),
])
def test_a_placeholder_left_behind_a_value_is_dropped(form, find, replace):
    repaired = repair_form_lines(form, form.replace(find, replace))

    assert parse_markdown_to_values(repaired)["Full name"] == "Jane Doe"


def test_an_underscore_in_a_filled_field_is_kept(form):
    filled = form.replace("**Full name:** _(empty)_", "**Full name:** jane")

    assert repair_form_lines(form, form) == form
    assert parse_markdown_to_values(repair_form_lines(filled, filled.replace("jane", "jane_")))["Full name"] == "jane_"


@pytest.mark.parametrize("before, after", [
    ("Original text", "New text"),
    (" <!-- field=Agree type=checkbox -->", ""),
    ("field=Agree", "field=Other"),
    ("Original text", "Original text\nAnother line"),
])
def test_other_edits_still_make_a_copy(form, before, after):
    assert _needs_pdf_text_copy(form, form.replace(before, after))


def test_model_is_told_that_the_user_exports_the_filled_form(form):
    from src.clean_agent_preview import preview_tool_result_text

    def text(content):
        return preview_tool_result_text({"doc_id": "d", "content": content, "applied": 1}, "edit_document", {"edits": []})

    assert "Export PDF button" in text(form)
    assert "Export PDF button" not in text("Text")


def test_plain_pdf_and_ordinary_documents_are_unchanged():
    plain = f'<!-- pdf_source upload_id="{UPLOAD}" -->\n\nText'

    assert _needs_pdf_text_copy(plain, plain.replace("Text", "Other"))
    assert not _needs_pdf_text_copy("Text", "Other")


def test_labels_keep_every_word_but_not_the_next_column():
    fitz = pytest.importorskip("fitz")
    from src.pdf_forms import _infer_label

    page = fitz.open().new_page()
    page.insert_text((72, 100), "Notes")
    page.insert_text((160, 100), "Full legal name")
    page.insert_text((160, 86), "Section one")

    assert _infer_label(page, fitz.Rect(260, 84, 400, 106), page.get_text("words")) == "Full legal name"
