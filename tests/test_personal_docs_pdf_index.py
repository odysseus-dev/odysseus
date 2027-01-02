from pathlib import Path

from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from src import personal_docs


def test_personal_index_includes_pdf_uploads(tmp_path, monkeypatch):
    pdf_path = tmp_path / "notes.pdf"
    pdf_path.write_bytes(b"%PDF-1.4 fake test pdf")

    monkeypatch.setattr(
        personal_docs,
        "extract_pdf_text",
        lambda path: "readable pdf text" if Path(path) == pdf_path else "",
    )

    files = personal_docs.load_personal_index(str(tmp_path))

    assert [item["name"] for item in files] == ["notes.pdf"]
    assert files[0]["path"] == str(pdf_path)
    assert files[0]["chunks"] == ["readable pdf text"]


def test_personal_index_default_extensions_advertise_pdf_support():
    assert ".pdf" in personal_docs.config.DEFAULT_EXTENSIONS


def test_words_across_pdf_pages_are_searchable_separately(tmp_path):
    writer = PdfWriter()
    font = DictionaryObject({
        NameObject("/Type"): NameObject("/Font"),
        NameObject("/Subtype"): NameObject("/Type1"),
        NameObject("/BaseFont"): NameObject("/Helvetica"),
    })
    for word in ("orchard", "harvest"):
        page = writer.add_blank_page(width=300, height=300)
        page[NameObject("/Resources")] = DictionaryObject({
            NameObject("/Font"): DictionaryObject({NameObject("/F1"): font}),
        })
        stream = DecodedStreamObject()
        stream.set_data(f"BT /F1 12 Tf 20 200 Td ({word}) Tj ET".encode("ascii"))
        page.replace_contents(stream)
    writer.write(tmp_path / "notes.pdf")

    index = personal_docs.load_personal_index(str(tmp_path))
    assert personal_docs.retrieve_personal_keyword(index, "orchard")
    assert personal_docs.retrieve_personal_keyword(index, "harvest")


def test_blank_pdf_pages_produce_no_text(tmp_path):
    writer = PdfWriter()
    writer.add_blank_page(width=300, height=300)
    writer.add_blank_page(width=300, height=300)
    path = tmp_path / "blank.pdf"
    writer.write(path)
    assert personal_docs.extract_pdf_text(str(path)) == ""


def test_whitespace_only_pdf_pages_are_skipped(tmp_path):
    writer = PdfWriter()
    font = DictionaryObject({
        NameObject("/Type"): NameObject("/Font"),
        NameObject("/Subtype"): NameObject("/Type1"),
        NameObject("/BaseFont"): NameObject("/Helvetica"),
    })
    for text in ("orchard", "   ", "harvest"):
        page = writer.add_blank_page(width=300, height=300)
        page[NameObject("/Resources")] = DictionaryObject({
            NameObject("/Font"): DictionaryObject({NameObject("/F1"): font}),
        })
        stream = DecodedStreamObject()
        stream.set_data(f"BT /F1 12 Tf 20 200 Td ({text}) Tj ET".encode("ascii"))
        page.replace_contents(stream)
    path = tmp_path / "spaced.pdf"
    writer.write(path)
    assert personal_docs.extract_pdf_text(str(path)) == "orchard\n\nharvest"
