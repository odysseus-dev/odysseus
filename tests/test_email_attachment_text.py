
import pytest

from src.email_attachment_text import attachment_text
def test_text_and_truncation(tmp_path):
    path = tmp_path / 'invoice.csv'
    path.write_text('Item,Amount\nServices,12345\n', encoding='utf-8')
    assert '12345' in attachment_text(path)['content']
    result = attachment_text(path, max_chars=10)
    assert len(result['content']) == 10
    assert 'truncated' in result['content_note']


def test_real_pdf_text(tmp_path):
    fitz = pytest.importorskip('fitz')  # PyMuPDF is in requirements-optional.txt
    path = tmp_path / 'payslip.pdf'
    with fitz.open() as doc:
        page = doc.new_page()
        page.insert_text((72, 72), 'Gross pay: 150000\nNet pay: 120000')
        doc.save(path)
    result = attachment_text(path)
    assert result['content_status'] == 'read'
    assert '120000' in result['content']
    assert 'Page 1' in result['content']


def test_blank_pdf_reports_ocr(tmp_path):
    from pypdf import PdfWriter
    path = tmp_path / 'scan.pdf'
    writer = PdfWriter()
    writer.add_blank_page(width=100, height=100)
    writer.write(path)
    assert attachment_text(path)['content_status'] == 'needs_ocr'


def test_xlsx(tmp_path):
    Workbook = pytest.importorskip('openpyxl').Workbook  # requirements-optional.txt
    path = tmp_path / 'expenses.xlsx'
    book = Workbook()
    book.active.append(['Expenses', 12500])
    book.save(path)
    result = attachment_text(path)
    assert 'Expenses\t12500' in result['content']


def test_bad_pdf_reports_failure(tmp_path):
    path = tmp_path / 'bad.pdf'
    path.write_bytes(b'not a pdf')
    assert attachment_text(path)['content_status'] == 'failed'
